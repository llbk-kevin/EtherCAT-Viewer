"""真实扩展分帧、跨总线拒绝与类型化数据精度。"""
import asyncio
import copy
import json
import socket
import time

import pytest

from viewer.bridge import protocol as p
from viewer.bridge.config import preset, validate_config
from viewer.bridge.runtime import Bridge, Card, Session


def catalog():
    return dict(ai=[dict(id="a/voltage", label="A 组 AI1")],
                ao=[dict(id="b/output", label="B 组 AO1")],
                typed=[dict(id="b/count", kind="counter", unit="count", module_id="encoder", station_id="b"),
                       dict(id="b/temp", kind="temperature", unit="°C", module_id="rtd", station_id="b")])


def configuration():
    data = preset(catalog(), "topology", "extended", "bus-a")
    data["cards"][0]["typed"] = ["b/count", "b/temp"]
    return data


class Writer:
    def get_extra_info(self, key):
        return ("127.0.0.1", 1234) if key == "peername" else None


def test_slow_readonly_extended_session_leaves_same_card_peer_receiving_new_source_cycles():
    """Exercise both production senders and the close callback without network or hardware."""
    class TestWriter(Writer):
        def __init__(self, blocked):
            self.blocked = blocked
            self.writes = []
            self.closed = asyncio.Event()
            self.flushed = asyncio.Event()

        def write(self, payload):
            self.writes.append(payload)

        async def drain(self):
            if self.blocked:
                await asyncio.Event().wait()
            self.flushed.set()

        def close(self):
            self.closed.set()

        async def wait_closed(self):
            await self.closed.wait()

    async def exercise():
        initial = session()
        card, bridge = initial.card, initial.bridge
        card.config.update(backlog_ms=100, ao_writable=[False]*len(card.config["ao"]))
        bridge.active = True
        bridge.cards[card.config["id"]] = card
        slow, fast = [Session(bridge,card,None,TestWriter(blocked)) for blocked in (True,False)]
        tasks = []
        for client in (slow,fast):
            card.sessions.add(client)
            client.start_typed_stream(["b/count"],None)
            client.send_task = asyncio.create_task(client.sender())
            client.send_task.add_done_callback(client.sender_done)
            tasks.append(client.send_task)
        try:
            stamp = time.perf_counter_ns()
            for seq in (1,2,3):
                row = sample(seq,stamp+seq*10_000_000)
                for client in (slow,fast):
                    client.feed_typed([row])
                    client.flush_typed()
            await asyncio.wait_for(slow.writer.closed.wait(),1)
            assert card.sessions=={fast} and not card.authorized and not slow.owner and not fast.owner
            fast.writer.flushed.clear()
            fast.feed_typed([sample(4,stamp+40_000_000)])
            fast.flush_typed()
            await asyncio.wait_for(fast.writer.flushed.wait(),1)
            reader = asyncio.StreamReader()
            reader.feed_data(b"".join(fast.writer.writes))
            reader.feed_eof()
            sequences = []
            while not reader.at_eof():
                opcode,payload = await p.read_extended(reader)
                assert opcode==p.TYPED_DATA
                sequences.append(json.loads(payload)["cycle_seq"])
            assert sequences==[1,2,3,4]
        finally:
            await fast.close("测试结束")
            await asyncio.gather(*tasks,return_exceptions=True)
            await asyncio.gather(*bridge.close_tasks,return_exceptions=True)
    asyncio.run(exercise())


def session():
    async def request(*args):
        raise AssertionError("只读采集不能发送硬件命令")
    bridge = Bridge(request, lambda: None, "bus-a")
    bridge.channels = catalog()
    bridge.source_status = dict(period_ms=10)
    card = Card(configuration()["cards"][0])
    return Session(bridge, card, None, Writer())


def sample(seq, stamp, temperature_valid=False):
    return dict(bus_id="bus-a", session=2, seq=seq, time_ns=stamp,
                host_send_ns=stamp, host_return_ns=stamp+1000,
                typed=[dict(id="b/count", value=4294967295, valid=True, raw=4294967295, flags={}, period_ns=1000000, width=32),
                       dict(id="b/temp", value=3276.7, valid=temperature_valid,
                            raw=32767, flags=dict(error=not temperature_valid))])


def decode(data):
    async def read():
        reader = asyncio.StreamReader()
        reader.feed_data(data)
        reader.feed_eof()
        frames = []
        while not reader.at_eof():
            opcode, payload = await p.read_extended(reader)
            frames.append((opcode, json.loads(payload)))
        return frames
    return asyncio.run(read())


def drain_data(connection):
    data = bytearray()
    while not connection.queue.empty():
        _, frame, _ = connection.queue.get_nowait()
        data.extend(frame)
        connection.queued_bytes -= len(frame)
    return decode(bytes(data))


def test_typed_mapping_requires_one_bus_and_compatible_profile():
    data = configuration()
    assert validate_config(data, catalog(), "topology", ["127.0.0.1"], "bus-a") == data
    for change in (lambda c:c.pop("bus_id"), lambda c:c.update(bus_id="bus-b"),
                   lambda c:c.update(typed=["other/count"]), lambda c:c.update(typed=["b/count"]*2)):
        candidate = copy.deepcopy(data)
        change(candidate["cards"][0])
        with pytest.raises(ValueError):
            validate_config(candidate, catalog(), "topology", ["127.0.0.1"], "bus-a")
    legacy = preset(catalog(), "topology", "legacy", "bus-a")
    legacy["cards"][0]["typed"] = ["b/temp"]
    with pytest.raises(ValueError, match="电压"):
        validate_config(legacy, catalog(), "topology", ["127.0.0.1"], "bus-a")


def test_remove_all_cards_can_restore_empty_unbound_configuration():
    empty = dict(version=1,fingerprint="",cards=[])
    assert validate_config(empty,catalog(),"topology",["127.0.0.1"],"bus-a") == empty
    assert validate_config(empty,dict(ai=[],ao=[],typed=[]),"",[],"bus-a") == empty


def test_wrong_bus_feed_does_not_replace_existing_source():
    connection = session()
    bridge = connection.bridge
    original = dict(bridge.source_status)
    with pytest.raises(ValueError, match="总线不匹配"):
        bridge.feed(dict(bus_id="bus-b"),[dict(sample(1,time.perf_counter_ns()),bus_id="bus-b")])
    assert bridge.source_status == original


def test_readonly_typed_subscription_preserves_counter_and_invalid_temperature():
    connection = session()
    connection.start_typed_stream(["b/count", "b/temp"], 100)
    stamp = time.perf_counter_ns()
    connection.feed([sample(1, stamp), sample(2, stamp+10_000_000)])
    connection.flush_typed()
    frames = drain_data(connection)
    assert len(frames) == 2 and all(opcode == p.TYPED_DATA for opcode, _ in frames)
    data = frames[0][1]
    assert data["bus_id"] == "bus-a" and data["host_send_ns"] == stamp
    assert data["values"][0]["value"] == 4294967295
    assert type(data["values"][0]["value"]) is int
    assert data["values"][0]["module_id"] == "encoder"
    assert data["values"][0]["period_ns"] == 1000000
    assert data["values"][0]["width"] == 32
    assert data["values"][1]["value"] is None and not data["values"][1]["valid"]
    assert data["values"][1]["flags"]["error"]
    assert not connection.owner


def test_typed_stream_rate_scope_and_gaps():
    connection = session()
    for channels, rate in ((["unknown"], 10), (["b/count"]*2, 10), (["b/count"], 101),
                           (["b/count"], float("nan")), (["b/count"], True)):
        with pytest.raises(ValueError):
            connection.start_typed_stream(channels, rate)
    connection.start_typed_stream(["b/count"], 25)
    stamp = time.perf_counter_ns()
    connection.feed([sample(i+1, stamp+i*10_000_000) for i in range(8)])
    connection.flush_typed()
    assert len(drain_data(connection)) == 2
    with pytest.raises(ValueError, match="序号"):
        connection.feed([sample(10, stamp+90_000_000)])


def test_stop_discards_typed_frames_but_keeps_query_replies():
    connection = session()
    connection.start_typed_stream(["b/count"], 100)
    connection.feed([sample(1, time.perf_counter_ns())])
    connection.flush_typed()
    connection.enqueue(p.extended_json(p.CAPS, {"ok":True}))
    connection.stop_typed_stream()
    assert drain_data(connection) == [(p.CAPS, {"ok":True})]
    assert connection.queued_bytes == 0
    assert not connection.typed_channels


def test_typed_commands_use_public_framing_and_remain_readonly():
    connection = session()
    async def commands():
        await connection.extended_command(p.TYPED_START, p.json_bytes(dict(id=1,channels=["b/count"])))
        await connection.extended_command(p.TYPED_STOP, p.json_bytes(dict(id=2)))
        await connection.extended_command(p.OUTPUT, p.json_bytes(dict(id=3,channels=[1],volts=[.5])))
    asyncio.run(commands())
    replies = drain_data(connection)
    assert [opcode for opcode,_ in replies] == [p.TYPED_START,p.TYPED_STOP,p.ERROR]
    assert replies[0][1]["ok"] and replies[1][1]["ok"]
    assert "只读" in replies[2][1]["error"]


def test_tolerating_discards_pending_samples_and_recovers_without_filling():
    connection = session()
    connection.start_typed_stream(["b/count", "b/temp"],100)
    stamp = time.perf_counter_ns()
    connection.feed([sample(1,stamp)])
    connection.feed([dict(sample(2,stamp+10_000_000),health="TOLERATING")])
    connection.feed([sample(5,stamp+40_000_000,True)])
    connection.flush_typed()
    frames = drain_data(connection)
    assert len(frames) == 1 and frames[0][1]["source_sequence"] == 5
    assert frames[0][1]["values"][1]["value"] == 3276.7
    assert frames[0][1]["held"] is False


def test_two_bus_listeners_keep_typed_data_and_failure_separate(monkeypatch):
    monkeypatch.setattr("viewer.bridge.runtime.local_addresses",lambda:["127.0.0.1"])
    monkeypatch.setattr(Bridge,"log",lambda *_args:None)
    async def exercise():
        buses, clients = [], []
        try:
            for bus_id in ("bus-a","bus-b"):
                async def request(*_args):
                    return {}
                bridge = Bridge(request,lambda:None,bus_id)
                config = configuration()
                card = config["cards"][0]
                card.update(bus_id=bus_id,ao_writable=[False])
                with socket.socket() as temporary:
                    temporary.bind(("127.0.0.1",0))
                    card["port"] = temporary.getsockname()[1]
                bridge.config = config
                status = dict(bus_id=bus_id,channels=catalog(),fingerprint="topology",
                              connection="OP",ready=True,control_mode="TCP",period_ms=10)
                await bridge.start(status)
                buses.append((bridge,status))
                reader,writer = await asyncio.open_connection("127.0.0.1",card["port"])
                clients.append((reader,writer))
                opcode,body = await asyncio.wait_for(p.read_extended(reader),1)
                assert opcode == p.CAPS and json.loads(body)["capabilities"]["bus_id"] == bus_id
                writer.write(p.extended_json(p.TYPED_START,dict(channels=["b/count","b/temp"])))
                await writer.drain()
                assert (await asyncio.wait_for(p.read_extended(reader),1))[0] == p.TYPED_START
            stamp = time.perf_counter_ns()
            for index,(bridge,status) in enumerate(buses):
                data = sample(1,stamp)
                data["bus_id"] = bridge.bus_id
                data["typed"][0]["value"] = 123+index
                bridge.feed(status,[data])
                for card in bridge.cards.values():
                    for connection in card.sessions:
                        connection.flush_typed()
            for index,(reader,_) in enumerate(clients):
                opcode,body = await asyncio.wait_for(p.read_extended(reader),1)
                data = json.loads(body)
                assert opcode == p.TYPED_DATA and data["bus_id"] == buses[index][0].bus_id
                assert data["values"][0]["value"] == 123+index
            await buses[0][0].stop("测试单总线故障")
            assert await asyncio.wait_for(clients[0][0].read(1),1) == b""
            reader,writer = clients[1]
            writer.write(p.extended_json(p.STATUS,dict(id="still-online")))
            await writer.drain()
            opcode,body = await asyncio.wait_for(p.read_extended(reader),1)
            assert opcode == p.STATUS and json.loads(body)["result"]["active"]
        finally:
            for _,writer in clients:
                writer.close()
                await writer.wait_closed()
            for bridge,_ in buses:
                await bridge.stop(shutdown=True)
    asyncio.run(exercise())
