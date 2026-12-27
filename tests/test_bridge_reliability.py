"""仅用内存会话、模拟监听和原生命令回执验证逐卡隔离。"""
import asyncio
import json
import struct
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from test_bridge_integrity import bridge_with_cards, sample
from viewer.bridge import protocol as p
from viewer.bridge.config import preset
from viewer.bridge.runtime import Bridge
from viewer.calibration import validate_profile
from viewer.server import Service
from viewer.settings import bus_defaults, validate_bus


async def command(session, opcode, **args):
    await session.extended_command(opcode, p.json_bytes(dict(id=17, **args)))
    _, packet, kind = session.queue.get_nowait()
    assert kind == "reply" and session.queue.empty() and session.queued_bytes == len(packet)
    session.queued_bytes -= len(packet)
    reader = asyncio.StreamReader()
    reader.feed_data(packet)
    reader.feed_eof()
    actual, payload = await p.read_extended(reader)
    reply = json.loads(payload)
    assert actual == opcode and reply["ok"] and reply["id"] == 17, reply
    assert reader.at_eof()


async def authorize_and_claim(session, native):
    ident = session.card.config["id"]
    await session.bridge.authorize(ident)
    native.assert_awaited_with("bridge_authorize", {"card": ident})
    await command(session, p.CLAIM)
    token = native.await_args.args[1]["token"]
    native.assert_awaited_with("bridge_claim", dict(card=ident, token=token))
    assert token and session.card.controller is session and session.output_owner
    return token


@pytest.mark.parametrize("release", [True, False], ids=["new-lease", "same-lease"])
def test_extended_tables_and_clock_belong_to_the_current_lease(release):
    async def exercise():
        native = AsyncMock(return_value={})
        _, (session,) = bridge_with_cards("extended", request=native)
        card = session.card
        ident = card.config["id"]
        first, second = [.5, -.5], [0., 1., 0., -1.]
        token = await authorize_and_claim(session, native)
        await command(session, p.WAVE, channel=1, volts=first, rate_hz=10)
        native.assert_awaited_with("bridge_table", dict(
            card=ident, token=token, changes=[dict(index=0, table=first, rate=10)]))

        current_token = token
        if release:
            await command(session, p.RELEASE)
            native.assert_awaited_with("bridge_release", dict(card=ident, token=token, safe=True))
            assert not session.owner and not card.authorized and not card.ever_authorized
            released = list(session.summary()["wave_info"])
            current_token = await authorize_and_claim(session, native)
            reclaimed = list(session.summary()["wave_info"])
        await command(session, p.WAVE, channel=2, volts=second, rate_hz=20)
        changes = [dict(index=1, table=second, rate=20)]
        if not release:
            changes.insert(0, dict(index=0, table=first, rate=20))
        native.assert_awaited_with("bridge_table", dict(card=ident, token=current_token, changes=changes))
        if release:
            assert current_token != token
            assert not released and not reclaimed
        expected = [2] if release else [1, 2]
        assert [(v["channel"], v["rate_hz"]) for v in session.summary()["wave_info"]] == [
            (channel, 20) for channel in expected]
        await command(session, p.RATE, rate_hz=12)
        native.assert_awaited_with("bridge_rate", dict(card=ident, token=current_token, rate=12))
        assert [(v["channel"], v["rate_hz"]) for v in session.summary()["wave_info"]] == [
            (channel, 12) for channel in expected]

    asyncio.run(exercise())


def test_extended_release_forgets_dc_summary_before_reclaim():
    async def exercise():
        native = AsyncMock(return_value={})
        _, (session,) = bridge_with_cards("extended", request=native)
        await authorize_and_claim(session, native)
        await command(session, p.OUTPUT, channels=[1], volts=[.5])
        assert session.summary()["last_output"][0]["physical_v"] == .5
        await command(session, p.RELEASE)
        assert not session.summary()["last_output"]
        await authorize_and_claim(session, native)
        assert not session.summary()["last_output"]

    asyncio.run(exercise())


def test_repeated_claim_keeps_token_until_explicit_release():
    async def exercise():
        native = AsyncMock(return_value={})
        _, (session,) = bridge_with_cards("extended", request=native)
        token = await authorize_and_claim(session, native)
        await command(session, p.CLAIM)
        assert native.await_count == 2
        await command(session, p.RELEASE)
        native.assert_awaited_with("bridge_release", dict(card=session.card.config["id"], token=token, safe=True))
        assert await authorize_and_claim(session, native) != token

    asyncio.run(exercise())


@pytest.fixture
def listeners(monkeypatch):
    opened = []

    async def open_listener(_handler, host, port, **options):
        assert host == "127.0.0.1" and options["start_serving"] is False
        server = Mock(spec=asyncio.Server)
        opened.append(server)
        return server

    monkeypatch.setattr("viewer.bridge.runtime.local_addresses", lambda: ["127.0.0.1"])
    monkeypatch.setattr("viewer.bridge.runtime.asyncio.start_server", open_listener)
    return opened


def configured_bridge(request):
    bridge = Bridge(request, lambda: pytest.fail("不应停止整条总线"), "line")
    bridge.log = lambda _message: None
    channels = dict(ai=[dict(id="in")], ao=[dict(id=f"out{i}") for i in range(6)])
    bridge.config = preset(channels, "layout", "legacy", "line")
    for i, card in enumerate(bridge.config["cards"], 1):
        card["id"] = f"card{i}"
    status = dict(bus_id="line", connection="OP", ready=True, channels=channels, fingerprint="layout",
                  run_id="run", connection_epoch="epoch", control_mode="TCP")
    return bridge, status


def zero_receipt(status):
    cycle = dict(run_id="run", bus_id="line", connection_epoch="epoch", cycle_seq=10)
    confirmation = dict(state="acknowledged", attempt_cycle=cycle, last_ack_cycle=cycle,
                        requested=[0] * 6, last_ack=[0] * 6)
    return dict(status, output_confirmation=confirmation, output_owners=["locked"] * 6)


def test_failed_incremental_registration_undoes_new_cards_and_allows_retry(listeners):
    async def exercise():
        registered = set()
        reject = True

        async def native(action, args):
            if action == "bridge_setup":
                assert not registered and args["cards"] == [dict(id="card1", outputs=[0, 1])]
                registered.add("card1")
            elif action == "bridge_authorize":
                assert args["card"] == "card1"
            elif action == "bridge_add":
                ident = args["definition"]["id"]
                if ident in registered:
                    raise ValueError("虚拟卡 ID 重复")
                if reject and ident == "card3":
                    assert "card2" in registered
                    raise ValueError("拒绝登记第三张卡")
                registered.add(ident)
            elif action in ("bridge_disable", "bridge_remove"):
                assert args["card"] == "card2"
                registered.remove("card2")
                return zero_receipt(status)
            else:
                pytest.fail(f"意外的原生命令 {action}")
            return {}

        bridge, status = configured_bridge(native)
        await bridge.start(status, "card1")
        await bridge.authorize("card1")
        original = bridge.cards["card1"]
        with pytest.raises(ValueError, match="拒绝登记第三张卡"):
            await bridge.start(status)
        after_failure = registered.copy()
        assert bridge.active and bridge.cards == {"card1": original} and original.authorized
        assert bridge.servers == [listeners[0]] and bridge.server_cards == {"card1": listeners[0]}
        assert len(listeners) == 3
        for server in listeners[1:]:
            server.close.assert_called_once()
            server.wait_closed.assert_awaited_once()

        reject = False
        await bridge.start(status)
        assert after_failure == {"card1"}
        assert registered == set(bridge.cards) == set(bridge.server_cards) == {"card1", "card2", "card3"}
        assert bridge.cards["card1"] is original and original.authorized
        assert len(listeners) == 5
        for server in (listeners[0], *listeners[3:]):
            server.start_serving.assert_awaited_once()
            server.close.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["listener-error", "task-cancelled", "rollback-unknown"])
def test_partial_listener_start_rolls_back_both_new_cards_and_keeps_owner(listeners, failure):
    async def exercise():
        cancelled = failure == "task-cancelled"
        entered = asyncio.Event()
        native = AsyncMock(return_value={})
        bridge, status = configured_bridge(native)
        await bridge.start(status, "card1")
        await bridge.authorize("card1")
        original = bridge.cards["card1"]

        async def interrupt():
            entered.set()
            await asyncio.Future()

        async def register(action, args):
            if action == "bridge_add" and args["definition"]["id"] == "card3":
                listeners[2].start_serving.side_effect = interrupt if cancelled else OSError("启动监听失败")
            if action == "bridge_remove" and args["card"] == "card2" and failure == "rollback-unknown":
                raise HTTPException(504, {"outcome": "unknown"})
            return zero_receipt(status)

        native.reset_mock()
        native.side_effect = register
        task = asyncio.create_task(bridge.start(status))
        if cancelled:
            await asyncio.wait_for(entered.wait(), 2)
            assert bridge.cards == {"card1": original}
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancelled else OSError):
            await task
        assert bridge.active and bridge.cards == {"card1": original} and original.authorized
        assert bridge.servers == [listeners[0]] and bridge.server_cards == {"card1": listeners[0]}
        listeners[0].close.assert_not_called()
        for server in listeners[1:]:
            server.start_serving.assert_awaited_once()
            server.close.assert_called_once()
            server.wait_closed.assert_awaited_once()
        actions = [call.args for call in native.await_args_list]
        assert actions[:2] == [
            ("bridge_add", {"definition": dict(id="card2", outputs=[2, 3])}),
            ("bridge_add", {"definition": dict(id="card3", outputs=[4, 5])})]
        assert sorted(actions[2:], key=lambda entry: entry[1]["card"]) == [
            ("bridge_remove", {"card": "card2"}), ("bridge_remove", {"card": "card3"})]
        if failure != "listener-error":
            assert "card2" in bridge.status()["unconfirmed_cards"]
            with pytest.raises(ValueError, match="登记结果未知"):
                await bridge.start(status, "card2")
            assert native.await_count == 4 and len(listeners) == 3
        else:
            assert not bridge.status()["unconfirmed_cards"]
            native.side_effect = None
            await bridge.start(status)
            assert set(bridge.cards) == {"card1", "card2", "card3"}
        assert bridge.cards["card1"] is original and original.authorized
        listeners[0].close.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize("existing", [False, True], ids=["setup", "incremental"])
def test_unknown_registration_cannot_be_replayed_until_stop_is_confirmed(listeners, existing):
    async def exercise():
        native = AsyncMock(return_value={})
        bridge, status = configured_bridge(native)
        if existing:
            await bridge.start(status, "card1")
            await bridge.authorize("card1")
        old_cards = bridge.cards.copy()
        native.reset_mock()
        native.side_effect = HTTPException(504, {"outcome": "unknown"})
        with pytest.raises(HTTPException) as failure:
            await bridge.start(status, "card2")
        assert failure.value.status_code == 504 and bridge.cards == old_cards
        assert bridge.status()["unconfirmed_cards"] == ["card2"]
        if existing:
            assert bridge.active and old_cards["card1"].authorized
            listeners[0].close.assert_not_called()
        listeners[-1].close.assert_called_once()
        listeners[-1].wait_closed.assert_awaited_once()
        listeners[-1].start_serving.assert_not_awaited()
        for selected in ("card2", None):
            with pytest.raises(ValueError, match="登记结果未知"):
                await bridge.start(status, selected)
        assert native.await_count == 1 and len(listeners) == 1 + existing
        with pytest.raises(HTTPException):
            await bridge.stop()
        native.assert_awaited_with("bridge_stop", {})
        with pytest.raises(ValueError, match="停止"):
            await bridge.start(status, "card2")
        assert native.await_count == 2 and bridge.status()["unconfirmed_cards"] == ["card2"]
        native.side_effect = None
        native.return_value = zero_receipt(status)
        await bridge.stop()
        assert not bridge.status()["unconfirmed_cards"] and not bridge.active
        await bridge.start(status, "card2")
        assert set(bridge.cards) == {"card2"} and bridge.active
        native.assert_awaited_with("bridge_setup", dict(cards=[dict(id="card2", outputs=[2, 3])]))

    asyncio.run(exercise())


@pytest.mark.parametrize("enabled,selected", [(False, None), (True, "card1")],
                         ids=["disabled", "unselected"])
def test_stale_host_only_blocks_the_card_being_started(listeners, enabled, selected):
    async def exercise():
        native = AsyncMock(return_value={})
        bridge, status = configured_bridge(native)
        _, other, unused = bridge.config["cards"]
        other.update(enabled=enabled, host="192.0.2.35")
        unused["enabled"] = False
        await bridge.start(status, selected)
        native.assert_awaited_once_with("bridge_setup", dict(cards=[dict(id="card1", outputs=[0, 1])]))
        assert set(bridge.cards) == {"card1"} and len(listeners) == 1
        listeners[0].start_serving.assert_awaited_once()
        assert bridge.config["cards"][1]["host"] == "192.0.2.35"
        if enabled:
            with pytest.raises(ValueError, match="IPv4|监听地址"):
                await bridge.start(status, "card2")
            assert native.await_count == 1 and len(listeners) == 1
            listeners[0].close.assert_not_called()

    asyncio.run(exercise())


def input_profiles():
    pressure = validate_profile(dict(
        name="出口压力", calibration=dict(enabled=True, gain=2, offset=.1),
        engineering=dict(enabled=True, unit="kPa", voltage2=10, value2=20),
        measurements=[dict(type="two_point", x1=0, y1=.1, x2=1, y2=2.1)]))
    return MappingProxyType(dict(ai1=MappingProxyType(dict(name="未订阅的通道")),
                                 ai2=MappingProxyType(pressure)))


@pytest.mark.parametrize("sampling", ["native", "hold"])
@pytest.mark.parametrize("channel", [0, 1], ids=["mapped", "unmapped"])
def test_extended_data_only_describes_subscribed_mapped_inputs(sampling, channel):
    async def exercise():
        bridge, (session,) = bridge_with_cards("extended")
        profiles = input_profiles()
        bridge.source_status["channel_profiles"] = profiles
        # 虚拟 AI0 指向第二路实机输入，第三个虚拟通道也已映射但没有订阅。
        session.card.config.update(ai=["ai2", None, "ai1"], sampling=sampling)
        await command(session, p.START, channels=[channel], rate_hz=100, blocks=1)
        start = session.stream_started_ns + 1_000
        session.feed([sample(1, start, 1.25), sample(2, start + 10_000_000, .5)])
        _, packet, kind = session.queue.get_nowait()
        assert kind == "data" and session.queue.empty()
        assert session.queued_bytes == len(packet)
        assert packet[:5] == bytes.fromhex("AA 55 FF F0 E1")
        assert struct.unpack_from("<I", packet, 5)[0] == len(packet) - 11
        assert packet[9] == 1 and packet[-2:] == b"\x55\xaa"
        size = struct.unpack_from("<I", packet, 10)[0]
        meta = json.loads(packet[14:14 + size])
        assert meta["channels"] == [channel] and meta["channel_count"] == meta["sample_count"] == 1
        assert meta["mapped"] == meta["valid"] == [channel == 0]
        assert meta["engineering"] == ([-2.5] if channel == 0 else [None])
        assert packet[14 + size:-2] == struct.pack("<h", -4096 if channel == 0 else 0)
        public = {key: profiles["ai2"][key] for key in ("name", "calibration", "engineering")}
        assert meta["channel_profiles"] == ({"ai2": public} if channel == 0 else {})
        assert b"measurements" not in packet and profiles["ai2"]["measurements"]

    asyncio.run(exercise())


def test_legacy_single_channel_adc_remains_byte_exact_with_input_profiles():
    async def exercise():
        bridge, (session, _) = bridge_with_cards()
        bridge.source_status["channel_profiles"] = input_profiles()
        await session.legacy_command(0xA115, struct.pack("<BI", 2, 1))
        start = session.stream_started_ns + 1_000
        # 2 kS/s 保持采集，36 个 10 ms 区间恰好形成一帧 720 点。
        session.feed([sample(i + 1, start + i * 10_000_000, 1.25) for i in range(37)])
        _, packet, kind = session.queue.get_nowait()
        assert kind == "data" and session.queue.empty()
        assert session.queued_bytes == len(packet) == 1460
        assert packet == b"\xaa\xaa" + bytes(10) + struct.pack("<I", 1) + b"\x00\xf0" * 720 + bytes(4)

    asyncio.run(exercise())


def period_service(sampling="native", period=10):
    bridge, (session,) = bridge_with_cards("extended")
    session.card.config["sampling"] = sampling
    bridge.source_status["period_ms"] = period
    data = bus_defaults(bridge.bus_id)
    data["hardware"]["period_ms"] = period
    data["topology"].update(channels=bridge.channels, fingerprint=bridge.config["fingerprint"])
    data["bridge"] = bridge.config
    # 运行真正的参数规划、预检和提交逻辑，持久化与原生进程均用内存替身。
    service = Service.__new__(Service)
    service.bridge = bridge
    service.settings = SimpleNamespace(data=validate_bus(data), save=Mock(side_effect=lambda cfg, rev: cfg))
    service.status = dict(bridge.source_status)
    service.operation = None
    service.config_lock = asyncio.Lock()
    service.generation = service.emergency_seq = 1
    service.bridge_request = AsyncMock(return_value={})
    service.journal = Mock()
    return service, session


async def apply_period(service, period):
    current = service.settings.data["hardware"]["period_ms"]
    edits = [dict(path=["hardware", "period_ms"], base=current, value=period)]
    return await service.apply_settings(edits, service.settings_plan(edits)["changes"])


@pytest.mark.parametrize("streams", ["native", "typed", "both", "both-dc"])
def test_period_preflight_rejects_live_100_hz_without_stopping_existing_streams(streams):
    async def exercise():
        service, session = period_service()
        if streams == "both-dc":
            service.status["hardware_details"] = [dict(sync_mode=2)]
        if streams != "typed":
            session.start_stream([0], 100)
        if streams != "native":
            session.start_typed_stream(["count"], 100)
        sampler, typed = session.sampler, session.typed_rate
        with pytest.raises(ValueError, match="20 Hz"):
            await apply_period(service, 50)
        service.bridge_request.assert_not_awaited()
        service.settings.save.assert_not_called()
        assert session.sampler is sampler and session.typed_rate == typed
        assert service.bridge.active and service.bridge.status()["source"]["period_ms"] == 10
        assert service.bridge.pending_period is None
        assert not service.operation or service.operation["state"] != "running"

    asyncio.run(exercise())


def test_period_change_does_not_limit_logical_hold_rate():
    async def exercise():
        service, session = period_service("hold")
        session.start_stream([0], 2_000)
        sampler = session.sampler
        result = await apply_period(service, 50)
        assert result["config"]["hardware"]["period_ms"] == 50 and result["mode"] == "live"
        service.bridge_request.assert_awaited_once()
        assert service.bridge_request.await_args.args[0] == "runtime_config"
        service.settings.save.assert_called_once()
        assert service.bridge.pending_period is None and service.bridge.status()["source"]["period_ms"] == 50
        assert session.sampler is sampler and sampler.rate == 2_000

    asyncio.run(exercise())


@pytest.mark.parametrize("current,target", [(10, 50), (50, 10)])
def test_pending_period_caps_new_native_and_typed_at_slower_rate(current, target):
    async def exercise():
        service, session = period_service(period=current)
        submitted, complete = asyncio.Event(), asyncio.Event()

        async def pending(action, args):
            assert action == "runtime_config" and args["config"]["hardware"]["period_ms"] == target
            submitted.set()
            await complete.wait()
            return {}

        service.bridge_request.side_effect = pending
        task = asyncio.create_task(apply_period(service, target))
        try:
            await asyncio.wait_for(submitted.wait(), 2)
            service.settings.save.assert_not_called()
            session.start_stream([0], 20)
            session.start_typed_stream(["count"])
            sampler = session.sampler
            with pytest.raises(ValueError, match="20 Hz"):
                session.start_stream([1], 21)
            with pytest.raises(ValueError, match="20 Hz"):
                session.start_typed_stream(["temp"], 21)
            assert session.sampler is sampler and session.typed_channels == ["count"] and session.typed_rate == 20
        finally:
            complete.set()
            await task
        assert service.bridge.pending_period is None and service.bridge.status()["source"]["period_ms"] == target
        session.start_stream([0], 1000 / target)
        session.start_typed_stream(["count"])
        assert session.typed_rate == 1000 / target

    asyncio.run(exercise())


def test_failed_period_save_releases_pending_limit_only_after_worker_rollback():
    async def exercise():
        service, session = period_service()
        service.settings.save.side_effect = OSError("模拟配置写入失败")
        applied = []

        async def runtime(action, args):
            # 首次提交和回退时都可能接到新订阅，回退获得回执后才可恢复 100 Hz。
            session.start_typed_stream(["count"])
            with pytest.raises(ValueError, match="20 Hz"):
                session.start_stream([0], 100)
            applied.append((action, args["config"]["hardware"]["period_ms"], session.typed_rate))
            return {}

        service.bridge_request.side_effect = runtime
        with pytest.raises(ValueError, match="模拟配置写入失败"):
            await apply_period(service, 50)
        assert applied == [("runtime_config", 50, 20), ("runtime_config", 10, 20)]
        assert service.bridge.pending_period is None
        assert service.bridge.status()["source"]["period_ms"] == 10
        session.start_stream([0], 100)
        session.start_typed_stream(["count"], 100)
        assert session.sampler.rate == session.typed_rate == 100

    asyncio.run(exercise())
