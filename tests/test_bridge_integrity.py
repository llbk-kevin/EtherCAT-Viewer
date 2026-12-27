import asyncio
import json
from queue import Queue
import socket
import struct
import time
from types import SimpleNamespace

import pytest

from viewer.bridge import protocol
from viewer.bridge.config import preset, validate_config
from viewer.bridge.runtime import Bridge, Card, Session


class Writer:
    def __init__(self):
        self.closed = False

    def get_extra_info(self, name):
        return ("127.0.0.1", 6009) if name == "peername" else None

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


def catalog():
    return dict(ai=[dict(id="ai1"), dict(id="ai2")],
                ao=[dict(id=f"ao{i}") for i in range(4)],
                typed=[dict(id="count", unit="count", kind="counter"),
                       dict(id="temp", unit="°C", kind="temperature")])


async def unexpected_request(*args):
    raise AssertionError(args)


def bridge_with_cards(profile="legacy", request=unexpected_request, guard=None):
    bridge = Bridge(request, lambda: pytest.fail("unexpected bus stop"), "line", authorization_guard=guard)
    bridge.log = lambda _message: None
    bridge.channels = catalog()
    bridge.config = preset(bridge.channels, "topology", profile, "line")
    bridge.active = True
    bridge.source_status = dict(bus_id="line", connection="OP", control_mode="TCP",
                                run_id="run", connection_epoch="epoch", ready=True, period_ms=10)
    sessions = []
    for config in bridge.config["cards"]:
        config.update(send_ms=1000, typed=["count", "temp"] if profile == "extended" else [])
        card = Card(config)
        session = Session(bridge, card, None, Writer())
        bridge.cards[config["id"]] = card
        card.sessions.add(session)
        sessions.append(session)
    return bridge, sessions


def sample(seq, stamp, voltage=.5, **fields):
    return dict(dict(run_id="run", bus_id="line", connection_epoch="epoch",
                     seq=seq, cycle_seq=seq, session=1, time_ns=stamp, host_send_ns=stamp,
                     host_return_ns=stamp + 1000,
                     ai=[voltage, -voltage], valid=[True, True], engineering=[voltage * 2, -voltage * 2],
                     output_confirmation={"state": "acknowledged", "safety_state": "not_requested"},
                     typed=[dict(id="count", value=2**53 + 1, valid=True, raw=2**53 + 1),
                            dict(id="temp", value=None, valid=False)]), **fields)


@pytest.mark.parametrize("changed_field,new_value",[("connection_epoch","next-epoch"),("session",2)])
def test_bridge_waits_for_new_source_scope_and_does_not_fill_from_old_ai(changed_field,new_value):
    actions = []

    async def request(action,args):
        actions.append(action)

    bridge, (session, _) = bridge_with_cards(request=request)
    session.card.authorized = session.card.ever_authorized = True
    old = dict(bridge.source_status,session=1,status_revision=10,wkc=3,expected_wkc=3,cycle_seq=2)
    new = dict(old,status_revision=11,wkc=None,cycle_seq=0,**{changed_field:new_value})
    session.start_stream([0],100_000)
    start = session.stream_started_ns + 1000
    previous_rows = [sample(1,start,9),sample(2,start + 10_000_000,9)]
    bridge.feed(old,previous_rows)
    assert bridge.status()["source"]["live"] and bridge.native_hz == 100
    assert session.block and session.pending_data

    bridge.feed(new,[])
    status = bridge.status()
    assert not status["source"]["live"] and status["source"]["age_ms"] is None
    assert not bridge.latest_sample and not bridge.last_source_ns and not bridge.samples and bridge.native_hz is None
    assert bridge.suspended and not session.card.authorized and not session.card.ever_authorized
    assert session.sampler is None and not session.block and not session.pending_data and not actions

    bridge.feed(old,previous_rows)
    bridge.feed(dict(old,connection_epoch="unseen-epoch",status_revision=9),[])
    bridge.feed(new,previous_rows)
    assert bridge.source_status is new and not bridge.status()["source"]["live"]
    assert not bridge.latest_sample and session.queue.empty()

    first = sample(1,start + 20_000_000,**{changed_field:new_value})
    new = dict(new,wkc=3,cycle_seq=1)
    bridge.feed(new,[first])
    assert bridge.status()["source"]["live"] and bridge.latest_sample is first and len(bridge.samples) == 1
    assert bridge.suspended and not session.card.authorized and not actions

    asyncio.run(bridge.resume(new))
    assert actions == ["bridge_setup"] and not session.card.authorized
    session.start_stream([0],100_000)
    start = max(first["time_ns"],session.stream_started_ns) + 1000
    bridge.feed(new,[sample(2,start,**{changed_field:new_value})])
    assert not session.block and not session.pending_data
    bridge.feed(dict(new,cycle_seq=3),[sample(3,start + 10_000_000,**{changed_field:new_value})])
    assert bytes(session.block) == protocol.legacy_adc(1,struct.pack("<720h",*([1638]*720)))


def test_source_gap_policy_defaults_for_existing_legacy_cards_and_accepts_strict():
    data = preset(catalog(), "topology", "legacy", "line")
    card = data["cards"][0]
    del card["source_gap_policy"]
    assert validate_config(data, catalog(), "topology", ["127.0.0.1"])["cards"][0]["source_gap_policy"] == "pause"
    card["source_gap_policy"] = "strict"
    assert validate_config(data, catalog(), "topology", ["127.0.0.1"])["cards"][0]["source_gap_policy"] == "strict"
    card["source_gap_policy"] = None
    with pytest.raises(ValueError, match="源缺口策略"):
        validate_config(data, catalog(), "topology", ["127.0.0.1"])


@pytest.mark.parametrize("profile", ["extended", "legacy"])
def test_source_profile_cache_preserves_adc_frames_and_refreshes_live(tmp_path, monkeypatch, profile):
    from viewer.server import Service
    from viewer.settings import BusSettings, Settings, bus_defaults, stored_bus

    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path/"settings.json")
    store = Settings()
    document = store.data
    candidate = bus_defaults("line")
    candidate["topology"]["channels"] = catalog()
    candidate["channels"]["ai1"] = dict(name="入口压力",calibration=dict(enabled=True,gain=2),
                                         engineering=dict(enabled=True,unit="kPa"),
                                         measurements=[dict(type="two_point",x1=0,y1=0,x2=1,y2=2)])
    document["buses"] = [stored_bus(candidate)]
    store.save(document,document["revision"])

    bridge, (session, *_) = bridge_with_cards(profile)
    service = Service.__new__(Service)
    service.settings = BusSettings(store,"line")
    service.worker = SimpleNamespace(current_scope=("run","line","epoch"))
    service.source, service.bridge = Queue(), bridge
    state = bridge.source_status.copy()
    session.start_stream([0],100_000 if profile == "legacy" else 1_000)
    start = session.stream_started_ns + 1_000

    def feed(*rows):
        service.source.put(dict(status=state.copy(),samples=list(rows)))
        assert service.consume_source() and not session.failed
        session.flush()
        return session.queue.get_nowait()[1]

    first = feed(sample(1,start),sample(2,start + 10_000_000))
    assert bridge.source_status["channel_profiles"] is service.settings.channel_profiles
    if profile == "legacy":
        assert first == protocol.legacy_adc(1,struct.pack("<720h",*([1638]*720)))
        return

    async def verify_extended(frame, plain_profiles):
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        reader.feed_eof()
        opcode, payload = await protocol.read_extended(reader)
        assert opcode == protocol.DATA
        header_len = struct.unpack_from("<I",payload)[0]
        meta = json.loads(payload[4:4 + header_len])
        expected = {"ai1": {key: plain_profiles["ai1"][key] for key in ("name","calibration","engineering")}}
        assert meta["channel_profiles"] == expected and meta["engineering"] == [1.0]
        assert frame == protocol.data_frame(dict(meta,channel_profiles=expected),payload[4 + header_len:])

    original = service.settings.data["channels"]
    asyncio.run(verify_extended(first,original))
    changed = service.settings.data
    changed["channels"]["ai1"]["calibration"]["gain"] = 3
    changed["channels"]["ai1"]["engineering"]["unit"] = "bar"
    service.settings.save(changed,changed["revision"])
    second = feed(sample(3,start + 20_000_000))
    # 保持段的源是上一帧，必须沿用取得该样本时的换算关系。
    asyncio.run(verify_extended(second,original))
    asyncio.run(verify_extended(feed(sample(4,start+30_000_000)),service.settings.data["channels"]))


@pytest.mark.parametrize("interruption", ["missing_batch", "invalid", "recovering", "duplicate", "scheduled"])
def test_legacy_pause_preserves_complete_frames_without_joining_partial_samples(interruption):
    _, (session, _) = bridge_with_cards()
    session.start_stream([0], 100_000)
    start = session.stream_started_ns + 1000
    session.feed([sample(1, start, scheduled_seq=1), sample(2, start + 10_000_000, scheduled_seq=2)])
    first = protocol.legacy_adc(1, struct.pack("<720h", *([1638] * 720)))
    assert bytes(session.block) == first and len(session.pending_data) == 560
    if interruption == "invalid":
        session.feed([sample(3, start + 20_000_000, 9.0, valid=[False, True])])
    if interruption == "recovering":
        session.feed([sample(3, start + 20_000_000, 9.0, health="RECOVERING")])
    if interruption == "duplicate":
        session.feed([sample(2, start + 10_000_000, 9.0)])
    resumed_seq = 3 if interruption == "scheduled" else 4
    session.feed([sample(resumed_seq, start + 30_000_000, 1.0, scheduled_seq=4),
                  sample(resumed_seq + 1, start + 40_000_000, 1.0, scheduled_seq=5)])
    second = protocol.legacy_adc(2, struct.pack("<720h", *([3277] * 720)))
    assert bytes(session.block) == first + second
    assert session.sampler.generated == 2000 and session.source_gaps == 1 and not session.paused
    if interruption == "scheduled":
        assert session.last_source_gap == {"reason": "scheduled", "after_cycle_seq": 2}


@pytest.mark.parametrize("interruption", ["missing_batch", "invalid"])
def test_strict_legacy_gap_closes_only_its_control_connection(interruption):
    async def exercise():
        calls = []

        async def request(action, args):
            calls.append((action, args))
            if action == "bridge_release":
                return {"policy_registered": True, "policy_confirmed": False}

        bridge, (strict, compatible) = bridge_with_cards(request=request)
        strict.card.config["source_gap_policy"] = "strict"
        for session, channel in ((strict, 0), (compatible, 1)):
            session.card.authorized = True
            await session.claim()
            session.start_stream([channel], 100_000)
        start = max(session.stream_started_ns for session in (strict, compatible)) + 1000
        status = bridge.source_status
        bridge.feed(status, [sample(1, start), sample(2, start + 10_000_000)])
        if interruption == "invalid":
            bridge.feed(status, [sample(3, start + 20_000_000, valid=[False, True])])
        bridge.feed(status, [sample(4, start + 30_000_000), sample(5, start + 40_000_000)])
        await asyncio.gather(*bridge.close_tasks)
        assert strict.writer.closed and not strict.owner and not strict.card.authorized
        assert "物理输出回执未知" in strict.card.last_error
        assert not compatible.writer.closed and compatible.owner and compatible.card.authorized
        assert compatible.sampler.generated >= 2000
        assert calls[-1] == ("bridge_release", {"card": strict.card.config["id"], "token": strict.token})
        assert sum(action == "bridge_release" for action, _ in calls) == 1

    asyncio.run(exercise())


def test_extended_held_and_typed_frames_report_the_actual_source_after_recovery():
    async def exercise():
        _, (session,) = bridge_with_cards(profile="extended")
        session.start_stream([0], 1000)
        session.start_typed_stream(["count", "temp"], 100)
        start = max(session.stream_started_ns, session.typed_started_ns) + 1000
        session.feed([sample(10, start), sample(11, start + 10_000_000, health="TOLERATING"),
                      sample(12, start + 20_000_000, health="RECOVERING")])
        assert session.paused and not session.block and not session.typed_block
        confirmation = {"state": "acknowledged", "safety_state": "acknowledged"}
        source = sample(13, start + 30_000_000, 1.0, output_confirmation=confirmation)
        session.feed([source, sample(14, start + 40_000_000, 3.0)])
        reader = asyncio.StreamReader()
        reader.feed_data(session.block + session.typed_block)
        reader.feed_eof()
        op, payload = await protocol.read_extended(reader)
        assert op == protocol.DATA
        header_size = struct.unpack_from("<I", payload)[0]
        meta = json.loads(payload[4:4 + header_size])
        assert meta["held_count"] == 9 and meta["engineering"] == [2.0]
        assert meta["sample_count"] == 10 and struct.unpack_from("<h", payload, 4 + header_size)[0] == 3277
        op, payload = await protocol.read_extended(reader)
        assert op == protocol.TYPED_DATA
        typed = json.loads(payload)
        assert type(typed["values"][0]["value"]) is int and typed["values"][0]["value"] == 2**53 + 1
        assert typed["values"][1]["value"] is None and not typed["values"][1]["valid"]
        for data in (meta, typed):
            assert {key: data[key] for key in ("run_id", "bus_id", "connection_epoch", "cycle_seq")} == {
                "run_id": "run", "bus_id": "line", "connection_epoch": "epoch", "cycle_seq": 13}
            assert data["output_confirmation"] == confirmation
            assert data["source_gap_before"] == {"reason": "tolerating", "after_cycle_seq": 10}

    asyncio.run(exercise())


def test_bus_generation_revokes_old_authorization_but_tcp_disconnect_can_reauthorize():
    async def exercise():
        actions = []

        async def request(action, _args):
            actions.append(action)

        bridge, (old, _) = bridge_with_cards(request=request)
        card_id = old.card.config["id"]
        await bridge.authorize(card_id)
        await old.claim()
        await old.close("普通 TCP 断开")
        replacement = Session(bridge, old.card, None, Writer())
        old.card.sessions.add(replacement)
        await replacement.claim()
        assert actions[-2:] == ["bridge_authorize", "bridge_claim"]

        status = dict(bridge.source_status, connection_epoch="new-epoch")
        bridge.feed(status, [])
        assert bridge.suspended and not old.card.ever_authorized
        await asyncio.gather(*bridge.close_tasks)
        assert replacement.writer.closed
        actions.clear()
        await bridge.resume(status)
        assert actions == ["bridge_setup"] and not old.card.authorized and not old.card.ever_authorized

    asyncio.run(exercise())


def test_queued_strict_close_does_not_send_an_old_release_after_bus_suspends():
    async def exercise():
        actions = []

        async def request(action, _args):
            actions.append(action)

        bridge, (session, _) = bridge_with_cards(request=request)
        session.card.config["source_gap_policy"] = "strict"
        session.card.authorized = True
        await session.claim()
        session.start_stream([0], 100_000)
        session.feed([sample(1, session.stream_started_ns + 1, valid=[False, True])])
        assert session.failed
        bridge.suspend()
        await asyncio.gather(*bridge.close_tasks)
        assert session.writer.closed and actions == ["bridge_claim"]

    asyncio.run(exercise())


def test_persistence_guard_refuses_new_authorization_and_claim_without_interrupting_owner():
    async def exercise():
        actions = []
        healthy = True

        async def request(action, _args):
            actions.append(action)

        bridge, (owner, waiting) = bridge_with_cards(request=request, guard=lambda: healthy)
        await bridge.authorize(owner.card.config["id"])
        await owner.claim()
        await bridge.authorize(waiting.card.config["id"])
        healthy = False
        with pytest.raises(ValueError, match="日志持久化"):
            await waiting.claim()
        with pytest.raises(ValueError, match="日志持久化"):
            await bridge.authorize(waiting.card.config["id"])
        assert actions == ["bridge_authorize", "bridge_claim", "bridge_authorize"]
        await owner.dc([1], [.5])
        await owner.close("正常 TCP 断开")
        assert actions[-2:] == ["bridge_output", "bridge_release"]
        healthy = True
        await waiting.claim()
        assert waiting.owner and actions[-1] == "bridge_claim"

    asyncio.run(exercise())


def test_legacy_readonly_capture_remains_available_with_failed_log_guard(monkeypatch):
    monkeypatch.setattr("viewer.bridge.runtime.local_addresses", lambda: ["127.0.0.1"])

    async def exercise():
        calls = []

        async def request(action, args):
            calls.append((action, args))

        bridge = Bridge(request, lambda: pytest.fail("unexpected bus stop"), "line",
                        authorization_guard=lambda: False)
        bridge.log = lambda _message: None
        channels = catalog()
        bridge.config = preset(channels, "topology", "legacy", "line")
        readonly, writable = bridge.config["cards"]
        readonly.update(ao_writable=[False, False], auto_reauthorize=False, send_ms=5)
        with socket.socket() as first, socket.socket() as second:
            for card, temporary in ((readonly, first), (writable, second)):
                temporary.bind(("127.0.0.1", 0))
                card["port"] = temporary.getsockname()[1]
        status = dict(bus_id="line", connection="OP", control_mode="TCP", run_id="run",
                      connection_epoch="epoch", ready=True, period_ms=10, channels=channels,
                      fingerprint="topology")

        writers = []

        async def connect(config):
            reader, writer = await asyncio.open_connection("127.0.0.1", config["port"])
            writers.append(writer)
            return reader, writer

        echo = protocol.legacy_command(0xA3D1, b"\x7f")
        expected_echo = protocol.legacy_command(0xFAF5, b"\x80")
        await bridge.start(status)
        try:
            denied, _ = await connect(writable)
            assert await asyncio.wait_for(denied.read(1), 1) == b""
            with pytest.raises(ValueError, match="日志持久化"):
                await bridge.authorize(writable["id"])
            reader, writer = await connect(readonly)
            writer.write(protocol.legacy_command(0xA111, struct.pack("<I", 1)) + echo)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(len(expected_echo)), 1) == expected_echo
            start = time.perf_counter_ns()
            bridge.feed(status, [sample(i + 1, start + i * 10_000_000) for i in range(6)])
            frame = await asyncio.wait_for(reader.readexactly(1460), 1)
            assert frame[:2] == b"\xaa\xaa" and struct.unpack_from("<I", frame, 12)[0] == 1
            card = bridge.cards[readonly["id"]]
            assert card.controller.owner and not card.controller.output_owner and not card.authorized

            writer.write(protocol.legacy_command(0xA659, struct.pack("<BHB", 1, 4095, 1)) + echo)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(len(expected_echo)), 1) == expected_echo
            writer.close()
            await writer.wait_closed()
            async with asyncio.timeout(1):
                while card.controller:
                    await asyncio.sleep(.005)
            reader, writer = await connect(readonly)
            writer.write(echo)
            await writer.drain()
            assert await asyncio.wait_for(reader.readexactly(len(expected_echo)), 1) == expected_echo
            assert calls == [("bridge_setup", {"cards": [
                {"id": readonly["id"], "outputs": []}, {"id": writable["id"], "outputs": [2, 3]}]})]
        finally:
            await bridge.stop(shutdown=True)
            for writer in writers:
                writer.close()
                await writer.wait_closed()

    asyncio.run(exercise())


def test_explicit_extended_release_reports_registered_policy_without_a_physical_receipt():
    async def exercise():
        receipt = dict(policy_registered=True, policy_confirmed=False, output_confirmation=dict(state="unknown"))

        async def request(action, args):
            if action == "bridge_release":
                assert args["safe"]
                return receipt

        bridge, (session,) = bridge_with_cards(profile="extended", request=request)
        await bridge.authorize(session.card.config["id"])
        await session.claim()
        await session.extended_command(protocol.RELEASE, b"{}")
        _, packet, _ = session.queue.get_nowait()
        reader = asyncio.StreamReader()
        reader.feed_data(packet)
        opcode, payload = await protocol.read_extended(reader)
        assert opcode == protocol.RELEASE and json.loads(payload)["result"] == receipt
        assert not session.owner and not session.card.ever_authorized

    asyncio.run(exercise())
