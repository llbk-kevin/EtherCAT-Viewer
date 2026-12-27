"""扩展 v1 的通道资料、逐卡可见范围和类型化只读数据。全程使用内存连接。"""
import asyncio
import json
import struct

import pytest

from test_bridge_integrity import Writer, bridge_with_cards, sample
from viewer.bridge import protocol as p
from viewer.bridge.config import validate_config
from viewer.bridge.runtime import Card, Session


async def packets(session, expected):
    reader = asyncio.StreamReader()
    while not session.queue.empty():
        _, packet, _ = session.queue.get_nowait()
        session.queued_bytes -= len(packet)
        reader.feed_data(packet)
    assert session.queued_bytes == 0
    reader.feed_eof()
    messages = []
    while not reader.at_eof():
        opcode, body = await p.read_extended(reader)
        assert opcode == expected, body[:200]
        if opcode == p.DATA:
            size = struct.unpack_from("<I", body)[0]
            meta = json.loads(body[4:4 + size])
            adc = body[4 + size:]
            assert len(adc) == meta["sample_count"] * meta["channel_count"] * 2
            messages.append((meta, adc))
        else:
            messages.append(json.loads(body))
    return messages


async def request(session, opcode, *, ok=True, **args):
    await session.extended_command(opcode, p.json_bytes(dict(id=7, **args)))
    reply, = await packets(session, opcode if ok else p.ERROR)
    assert reply["id"] == 7 and reply["ok"] is ok
    return reply["result"] if ok else reply["error"]


def profile(name="油压", gain=1, unit="kPa"):
    return dict(name=name, calibration=dict(enabled=True, gain=gain, offset=0),
                engineering=dict(enabled=True, unit=unit, voltage1=0, voltage2=10, value1=0, value2=20))


def feed(session, seq, current, voltage=.5, **fields):
    start = session.stream_started_ns + 1_000
    profiles = {"ai1": current, "ai2": profile("未订阅")}
    status = dict(session.bridge.source_status, channel_profiles=profiles)
    session.bridge.feed(status, [sample(seq, start + (seq - 1) * 10_000_000, voltage, **fields)])
    assert not session.failed


def test_on_change_reports_selected_profile_changes_and_refreshes_after_invalid_source():
    async def exercise():
        _, (session,) = bridge_with_cards("extended")
        session.card.config["sampling"] = "native"
        session.start_stream([0], 100, metadata="on_change")
        profiles = [profile(), profile(), profile(gain=2), profile(gain=2, unit="bar"),
                    profile("出口油压", 2, "bar")]
        for seq, current in enumerate(profiles, 1):
            feed(session, seq, current)
        feed(session, 6, profiles[-1], voltage=0, valid=[False, True])
        feed(session, 7, profiles[-1], voltage=1.25)
        feed(session, 8, profiles[-1])
        session.flush()
        frames = await packets(session, p.DATA)
        rows = {meta["source_seq"]: meta for meta, _ in frames}
        assert [meta["source_seq"] for meta, _ in frames] == [1, 2, 3, 4, 5, 7, 8]
        expected = {1: profiles[0], 3: profiles[2], 4: profiles[3], 5: profiles[4], 7: profiles[4]}
        for seq, meta in rows.items():
            assert type(meta["profile_revision"]) is int
            if seq in expected:
                assert meta["channel_profiles"] == {"ai1": expected[seq]}
            else:
                assert "channel_profiles" not in meta
                assert meta["profile_revision"] == rows[seq - 1]["profile_revision"]
        for seq in (3, 4, 5):
            assert rows[seq]["profile_revision"] != rows[seq - 1]["profile_revision"]
        assert rows[7]["source_gap_before"] == {"reason": "invalid", "after_cycle_seq": 5}
        assert frames[-2][1] == struct.pack("<h", 4096)

    asyncio.run(exercise())


def test_on_change_hold_repeats_profiles_after_a_gap_and_a_new_subscription():
    async def exercise():
        _, (session,) = bridge_with_cards("extended")
        options = dict(channels=[0], rate_hz=1_000, metadata="on_change")
        await request(session, p.START, **options)
        current = profile()
        for seq in (1, 2, 3):
            feed(session, seq, current)
        feed(session, 4, current, health="TOLERATING")
        feed(session, 5, current, health="RECOVERING")
        feed(session, 6, current, voltage=1.25)
        feed(session, 7, current)
        session.flush()
        frames = await packets(session, p.DATA)
        assert [meta["source_seq"] for meta, _ in frames] == [1, 2, 6]
        assert "channel_profiles" not in frames[1][0]
        resumed, adc = frames[-1]
        assert resumed["channel_profiles"] == {"ai1": current}
        assert type(resumed["profile_revision"]) is int
        assert resumed["source_gap_before"] == {"reason": "tolerating", "after_cycle_seq": 3}
        assert adc == struct.pack("<h", 4096) * 10

        await request(session, p.START, **options)
        feed(session, 8, current)
        feed(session, 9, current)
        session.flush()
        (first, _), = await packets(session, p.DATA)
        assert first["sequence"] == 1 and first["source_seq"] == 8 and first["source_gap_before"] is None
        assert first["channel_profiles"] == {"ai1": current}

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", [None, "every_frame", "on_change"], ids=["default", "every-frame", "on-change"])
def test_e110_hold_uses_the_profile_of_the_sample_being_repeated(mode):
    async def exercise():
        _, (session,) = bridge_with_cards("extended")
        options = {} if mode is None else {"metadata": mode}
        await request(session, p.START, channels=[0], rate_hz=1_000, **options)
        old, new = profile(), profile("新名称", 2, "bar")
        # 旧批次排队时管理侧已提交新公式，发送仍须以实际采样使用的公式为准。
        session.bridge.source_status["sample_profiles"] = {"ai1": old}
        feed(session, 1, profile(gain=2, unit="bar"), voltage=1.25)
        session.bridge.source_status["sample_profiles"] = {"ai1": new}
        feed(session, 2, new, voltage=-1.25)
        feed(session, 3, new)
        feed(session, 4, new)
        session.flush()
        frames = await packets(session, p.DATA)
        assert [meta["source_seq"] for meta, _ in frames] == [1, 2, 3]
        first, second, third = [meta for meta, _ in frames]
        assert first["channel_profiles"] == {"ai1": old} and first["engineering"] == [2.5]
        assert second["channel_profiles"] == {"ai1": new} and second["engineering"] == [-2.5]
        assert first["held_count"] == second["held_count"] == 9
        assert frames[0][1] == struct.pack("<h", 4096) * 10
        assert frames[1][1] == struct.pack("<h", -4096) * 10
        if mode == "on_change":
            assert all(type(meta["profile_revision"]) is int for meta, _ in frames)
            assert first["profile_revision"] != second["profile_revision"] == third["profile_revision"]
            assert "channel_profiles" not in third
        else:
            assert third["channel_profiles"] == {"ai1": new}

    asyncio.run(exercise())


@pytest.mark.parametrize("invalid", ["once", None, ["on_change"]])
def test_invalid_e110_metadata_does_not_replace_the_original_subscription(invalid):
    async def exercise():
        _, (session,) = bridge_with_cards("extended")
        await request(session, p.START, channels=[0], rate_hz=100, metadata="on_change")
        await request(session, p.TYPED_START, channels=["count"], rate_hz=25)
        feed(session, 1, profile(), voltage=1.25)
        previous = session.sampler
        assert await request(session, p.START, ok=False, channels=[1], rate_hz=500, range=1, metadata=invalid)
        assert session.sampler is previous and session.range == 2
        assert session.typed_channels == ["count"] and session.typed_rate == 25
        feed(session, 2, profile())
        session.flush()
        (meta, adc), = await packets(session, p.DATA)
        assert meta["channels"] == [0] and meta["source_seq"] == 1
        assert meta["full_scale"] == 10 and adc == struct.pack("<h", 4096)

    asyncio.run(exercise())


def two_card_session():
    bridge, (session,) = bridge_with_cards("extended")
    own = session.card.config
    own.update(ai=["ai1", None], ao=["ao0"], ao_writable=[False], typed=["count"], allow=["192.0.2.0/24"])
    other = dict(own, id="other-card", name="其他卡名称", port=7001, ai=["ai2"], ao=["ao3"],
                 typed=["temp"], allow=["198.51.100.0/24"])
    bridge.config["cards"].append(other)
    card = bridge.cards[other["id"]] = Card(other)
    peer = Session(bridge, card, None, Writer())
    peer.peer = "198.51.100.14:6010"
    card.sessions.add(peer)
    bridge.events.append(dict(message="其他卡名称 已连接 " + peer.peer))
    targets = [.25, .875, 1.375, -1.875]
    bridge.source_status["output_confirmation"] = dict(
        state="acknowledged", requested=targets, last_ack=targets, safety_requested=targets)
    bridge.source_status["safety_receipt"] = dict(requested=targets, state="acknowledged")
    return session


def assert_scoped(result):
    wire = json.dumps(result, ensure_ascii=False)
    for hidden in ("other-card", "其他卡名称", "198.51.100.", "192.0.2.0/24", '"allow"',
                   '"ai2"', '"ao1"', '"ao2"', '"ao3"', '"temp"', "1.375", "-1.875"):
        assert hidden not in wire, hidden
    assert result["bus_id"] == "line"


def test_caps_advertises_metadata_modes_and_filters_unmapped_channels():
    async def exercise():
        session = two_card_session()
        caps = await request(session, p.CAPS)
        assert_scoped(caps)
        assert {"every_frame", "on_change"} <= set(caps["metadata_modes"])
        assert caps["card"]["id"] == session.card.config["id"]
        assert {kind: [row["id"] for row in rows] for kind, rows in caps["channels"].items()} == {
            "ai": ["ai1"], "ao": ["ao0"], "typed": ["count"]}
        assert [row["id"] for row in caps["typed_channels"]] == ["count"]
        assert caps == session.capabilities()
        assert session.card.config["allow"] == ["192.0.2.0/24"]

    asyncio.run(exercise())


@pytest.mark.parametrize("push", [False, True], ids=["E130", "E131"])
def test_status_only_shows_the_callers_card_and_session(push):
    async def exercise():
        session = two_card_session()
        await request(session, p.TYPED_START, channels=["count"], rate_hz=25)
        if push:
            await request(session, p.SUBSCRIBE, enabled=True)
            sending = asyncio.create_task(session.send_status())
            try:
                event = await asyncio.wait_for(session.queue.get(), 2)
                session.queue.put_nowait(event)
                result, = await packets(session, p.EVENT)
            finally:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
        else:
            result = await request(session, p.STATUS)
        assert_scoped(result)
        assert result["active"] is True
        receipt = result["source"]["output_confirmation"]
        assert receipt["requested"] == receipt["last_ack"] == receipt["safety_requested"] == [.25]
        assert result["source"]["safety_receipt"]["requested"] == [.25]
        card, = result["cards"]
        assert card["id"] == session.card.config["id"]
        own, = card["sessions"]
        assert own["streaming"] and own["typed_channels"] == ["count"] and own["typed_rate_hz"] == 25
        # 过滤只作用于 TCP 视图，管理端仍能查看两张卡与允许网段。
        assert len(session.bridge.status()["cards"]) == 2
        assert session.bridge.config["cards"][1]["allow"] == ["198.51.100.0/24"]

    asyncio.run(exercise())


def test_typed_only_card_keeps_integer_counts_and_never_substitutes_zero_for_invalid_values():
    async def exercise():
        bridge, (session,) = bridge_with_cards("extended")
        bridge.channels.update(ai=[], ao=[])
        session.card.config.update(ai=[], ao=[], ao_writable=[])
        bridge.replace_config(validate_config(bridge.config, bridge.channels, "topology", ["127.0.0.1"], "line"))
        caps = await request(session, p.CAPS)
        assert caps["channels"]["ai"] == caps["channels"]["ao"] == []
        assert set(caps["supported"]) == {"info", "typed_read"}
        assert caps["metadata_modes"] == []
        assert {row["id"] for row in caps["typed_channels"]} == {"count", "temp"}
        await request(session, p.TYPED_START, channels=["temp", "count"])
        await request(session, p.START, ok=False)
        await request(session, p.OUTPUT, ok=False, channels=[1], volts=[.5])
        start = session.typed_started_ns + 1_000
        bad_temp = dict(id="temp", raw=32767, value=3276.7, valid=False, flags={"error": True})
        good_count = dict(id="count", raw=4294967295, value=4294967295, width=32, valid=True)
        bad_count = dict(good_count, valid=False, period_ns=1234, flags={"error": True})
        session.feed([sample(1, start, ai=[], valid=[], typed=[good_count, bad_temp]),
                      sample(2, start + 10_000_000, ai=[], valid=[], typed=[bad_count])])
        session.flush_typed()
        first, second = await packets(session, p.TYPED_DATA)
        temp, count = first["values"]
        assert temp["id"] == "temp" and temp["value"] is None and not temp["valid"]
        assert temp["raw"] == 32767 and temp["flags"]["error"] and temp["unit"] == "°C"
        assert count["id"] == "count" and count["valid"] and count["width"] == 32
        assert type(count["value"]) is int and count["value"] == 4294967295
        missing, invalid = second["values"]
        assert not missing["mapped"] and not missing["valid"] and missing["value"] is None
        assert invalid["mapped"] and not invalid["valid"] and invalid["value"] is None
        assert invalid["period_ns"] is None and invalid["flags"]["error"]

    asyncio.run(exercise())


@pytest.mark.parametrize("ai,ao,typed", [
    (["ai1"], [], ["temp"]),
    ([], ["ao0"], ["count"]),
    ([], [], ["temp"]),
    ([], [], ["count"]),
], ids=["no-output", "no-input", "temperature-only", "counter-only"])
def test_filtered_capabilities_keep_empty_voltage_lists_and_selected_typed_channel(ai, ao, typed):
    async def exercise():
        bridge, (session,) = bridge_with_cards("extended")
        session.card.config.update(ai=ai, ao=ao, ao_writable=[False] * len(ao), typed=typed)
        bridge.replace_config(validate_config(bridge.config, bridge.channels, "topology", ["127.0.0.1"], "line"))
        caps = await request(session, p.CAPS)
        for kind, expected in (("ai", ai), ("ao", ao), ("typed", typed)):
            assert [entry["id"] for entry in caps["channels"][kind]] == expected
        assert set(caps["supported"]) == {"info", "typed_read"} | ({"adc", "range"} if ai else set())
        assert {"dc", "table_wave"} <= set(caps["unsupported"])
        await request(session, p.TYPED_START)
        session.feed([sample(1, session.typed_started_ns + 1_000)])
        session.flush_typed()
        frame, = await packets(session, p.TYPED_DATA)
        assert [value["id"] for value in frame["values"]] == typed

    asyncio.run(exercise())


@pytest.mark.parametrize("outputs,flags,can_write", [
    ([None], [True], False),
    (["ao0", None], [False, True], False),
    (["ao0", "ao1"], [False, True], True),
])
def test_caps_advertises_only_configured_functions_without_granting_control(outputs, flags, can_write):
    async def exercise():
        bridge, (session,) = bridge_with_cards("extended")
        session.card.config.update(ao=outputs, ao_writable=flags, typed=[])
        bridge.replace_config(validate_config(bridge.config, bridge.channels, "topology", ["127.0.0.1"], "line"))
        caps = await request(session, p.CAPS)
        supported = set(caps["supported"])
        assert supported == {"adc", "range", "info"} | ({"dc", "table_wave"} if can_write else set())
        assert "typed_read" in caps["unsupported"]
        assert supported.isdisjoint(caps["unsupported"])
        assert not session.output_owner
        await request(session, p.OUTPUT, ok=False, channels=[len(outputs)], volts=[.5])

    asyncio.run(exercise())


def test_config_preflights_e100_size_including_repeated_readonly_mappings():
    bridge, (session,) = bridge_with_cards("extended")
    ident = "a" * 36
    bridge.channels["ao"] = [{"id": ident}]
    config = session.card.config
    config.update(ao=[ident] * 25_000, ao_writable=[False] * 25_000)
    with pytest.raises(ValueError, match="E100"):
        validate_config(bridge.config, bridge.channels, "topology", ["127.0.0.1"], "line")
