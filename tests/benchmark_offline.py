"""管理与显示层的确定性基准。只读选定检出版本，使用内存主站和临时日志。"""
import argparse
import asyncio
from contextlib import contextmanager
import gc
import inspect
import json
import math
from pathlib import Path
from queue import Queue
import statistics
import struct
import sys
import tempfile
import time
import tracemalloc
from types import SimpleNamespace


def metric(values):
    ordered = sorted(values)
    return {"n": len(values), "p50": round(statistics.median(values), 4),
            "p95": round(ordered[math.ceil(.95 * len(ordered)) - 1], 4), "max": round(ordered[-1], 4)}


def comparable_length(size, metadata):
    """按历史 14 位主机时钟比较 JSON 字节。真实 wire 长度和计时不作更改。"""
    stamps = [metadata[k] for k in ("logical_start_ns", "host_send_ns", "host_return_ns")]
    if any(type(v) is not int or v < 0 for v in stamps):
        raise ValueError("缺少可比较的主机时间戳")
    return size + sum(14-len(str(value)) for value in stamps)


def profile(channel, count):
    from viewer.calibration import validate_profile

    # 与网页保存的两点测量结构相同。两个待比较版本均应接受它。
    return validate_profile(dict(
        name=channel, calibration=dict(enabled=True, gain=1.002, offset=.001),
        engineering=dict(enabled=True, unit="kPa", voltage1=0, voltage2=10, value1=0, value2=100),
        measurements=[dict(date=f"2026-01-01T00:00:00.{i:03d}Z", type="two_point",
                           x1=0, y1=.001, x2=1, y2=1.003, gain=1.002, offset=.001)
                      for i in range(count)]))


def offline_history(repetitions):
    from viewer.diagnostics import History

    history = History()
    history.offset = 0
    end = 1_800_000
    # 四个不同的锚点，包含一次丢帧和一次时间缺口。
    anchors = [179501, 179576, 179803, 179941]
    for seq in anchors:
        history.pin(("run", "line", "epoch", seq), "first")
    for start in range(1, 180001, 100):
        history.add(dict(run_id="run", bus_id="line", connection_epoch="epoch", session=1, cycle_seq=i,
                         host_send_ns=i*10_000_000, time_ns=i*10_000_000, scheduled_seq=i, missed_slots=0,
                         period_ms=10, interval_ms=16.5 if i == 179576 else 10 + (i % 7 - 3) * .01,
                         roundtrip_ms=.05 + (i % 11) * .005, expected_wkc=10, wkc=-1 if i == 179501 else 10)
                    for i in range(start, start+100) if i != 179720)
    results = []
    for seconds in (30, 300, 1800):
        elapsed = []
        for _ in range(repetitions + 1):
            start = time.perf_counter_ns()
            view = history.query(end-seconds*1000, end, 4000)
            elapsed.append((time.perf_counter_ns()-start) / 1e6)
            rows = view["rows"]
            selected = {r[10]: r for r in rows}
            assert all(i in selected for i in anchors)
            assert selected[179501][4] == -1 and selected[179576][1] == 16.5
            assert None in selected and selected[None][1] is None
            assert rows[0][10] == max(1,180000-seconds*100) and rows[-1][10] == 180000
        rolling = []
        for i in range(repetitions):
            # 移动显示范围，确保重复查询的结果不会代替动态窗口的结果。
            edge = end - 250 * (repetitions - i)
            started = time.perf_counter_ns()
            shifted = history.query(edge-seconds*1000, edge, 4000)["rows"]
            rolling.append((time.perf_counter_ns()-started) / 1e6)
            assert shifted[-1][10] == edge // 10
            assert shifted[0][10] == max(1, edge//10-seconds*100)
            ids = {r[10] for r in shifted}
            assert all((seq in ids) == (seq*10 <= edge) for seq in anchors)
        results.append(dict(seconds=seconds, first_ms=round(elapsed[0], 4), repeat_ms=metric(elapsed[1:]),
                            moving_ms=metric(rolling),
                            points=len(rows), pinned=anchors, breaks=sum(r[10] is None for r in rows)))
    return results


async def protocol_case(count, mode, n):
    from test_bridge_integrity import bridge_with_cards, sample
    from viewer.bridge import protocol

    bridge, (session,) = bridge_with_cards("extended")
    real = [f"ai{i+1}" for i in range(8)]
    bridge.channels["ai"] = [dict(id=k) for k in real]
    session.card.config.update(ai=real, sampling="native", send_ms=50)
    bridge.source_status["channel_profiles"] = {channel: profile(channel,count) for channel in real}
    kwargs = {} if mode == "every_frame" else {"metadata": mode}
    if mode == "on_change" and "metadata" not in inspect.signature(session.start_stream).parameters:
        return None
    session.start_stream([0], 100, **kwargs)
    sizes, encoding, decoding, backlog = [], [], [], []
    comparable = []
    for i in range(1, n+1):
        row = sample(i, session.stream_started_ns + 1000 + (i-1)*10_000_000)
        start = time.perf_counter_ns()
        bridge.feed(bridge.source_status, [row])
        session.flush()
        encoding.append((time.perf_counter_ns()-start) / 1000)
        assert not session.failed and session.queue.qsize() == 1
        backlog.append(session.queued_bytes)
        _, packet, _ = session.queue.get_nowait()
        session.queued_bytes -= len(packet)
        assert session.queued_bytes == 0
        sizes.append(len(packet))
        start = time.perf_counter_ns()
        reader = asyncio.StreamReader()
        reader.feed_data(packet)
        reader.feed_eof()
        op, data = await protocol.read_extended(reader)
        length, = struct.unpack_from("<I", data)
        meta = json.loads(data[4:4+length])
        code, = struct.unpack("<h", data[4+length:])
        decoding.append((time.perf_counter_ns()-start) / 1000)
        comparable.append(comparable_length(len(packet), meta))
        assert op == protocol.DATA and meta["source_seq"] == i and meta["sample_count"] == 1 and code == 1638
        if i == 1 or mode == "every_frame":
            assert meta["channel_profiles"]["ai1"]["engineering"]["unit"] == "kPa"
    return dict(history_per_ai=count, metadata=mode, first_bytes=sizes[0], frame_bytes=metric(sizes[1:]),
                first_bytes_14_digits=comparable[0], frame_bytes_14_digits=metric(comparable[1:]),
                peak_queued_bytes=max(backlog), encode_us=metric(encoding), decode_us=metric(decoding))


@contextmanager
def page_manager(buses, pages):
    from viewer.buses import BusManager
    from viewer.diagnostics import Journal
    from viewer.requests import RequestLedger
    from viewer.server import Service
    from viewer.settings import bus_defaults, defaults, stored_bus

    class Model(Service):
        def start_worker(self):
            self.worker = SimpleNamespace(is_alive=lambda: True, current_scope=("run", self.settings.data["id"], "epoch"))
            self.telemetry, self.results, self.events = Queue(), Queue(), Queue()
            self.console.update = lambda *_: None

    document = defaults()
    document["buses"] = []
    for i in range(buses):
        bus = bus_defaults("line" + str(i))
        for kind in ("ai", "ao"):
            for n in range(8):
                ident = f"{kind}{n+1}"
                bus["topology"]["channels"][kind].append(dict(id=ident, kind=kind, unit="V"))
                bus["channels"][ident] = profile(ident, 10)
        document["buses"].append(stored_bus(bus))
    with tempfile.TemporaryDirectory() as folder:
        manager = BusManager.__new__(BusManager)
        manager.runtimes, manager.runtime_type = {}, Model
        manager.controller = "0"
        manager.clients = {str(i): asyncio.Queue(maxsize=12) for i in range(pages)}
        manager.viewer_drops = dict.fromkeys(manager.clients, 0)
        manager.settings = SimpleNamespace(error="", _snapshot=lambda: (document, None))
        manager.http_requests = RequestLedger()
        manager.journal = Journal(Path(folder))
        try:
            for i in range(2000):
                manager.journal.events.append(dict(id=i+1, severity="info", category="control", time="00:00",
                    time_ms=1_700_000_000_000+i, message="示例事件", bus_id=f"line{i % buses}"))
            for bus in document["buses"]:
                service = manager.add_runtime(bus["id"])
                service.status.update(run_id="run", bus_id=bus["id"], connection_epoch="epoch", session=1,
                                      output_owners=["locked"]*8, topology=bus["topology"],
                                      channels=bus["topology"]["channels"], connection="OP", wkc=10, expected_wkc=10)
            yield manager
        finally:
            manager.journal.close()


async def page_case(buses, pages, n):
    from viewer.server import page_message

    loop = asyncio.get_running_loop()
    with page_manager(buses, pages) as manager:
        pump, encode, lag, receipt, size = [], [], [], [], []
        runtimes = list(manager.runtimes.values())
        async def once(seq):
            for runtime in runtimes:
                runtime.last_full_broadcast = runtime.last_broadcast = 0
                runtime.last_update = time.monotonic()
                tag = runtime.status["bus_id"]
                now = time.perf_counter_ns()
                sample = dict(run_id="run", bus_id=tag, connection_epoch="epoch", session=1,
                              seq=seq, cycle_seq=seq, time_ns=now, host_send_ns=now, host_return_ns=now+1000,
                              wkc=10, expected_wkc=10, period_ms=10, interval_ms=10, roundtrip_ms=.001,
                              valid=[True]*8, ai=[.5]*8, flags=[{} for _ in range(8)], ao=[0]*8,
                              ao_valid=True, typed=[])
                runtime.telemetry.put_nowait(dict(status=dict(runtime.status,cycle_seq=seq), samples=[sample]))
            # 测量回执已进入管理服务队列至异步等待者重新执行，排除硬件执行时间。
            ack, heartbeat = loop.create_future(), loop.create_future()
            runtimes[-1].pending[seq] = ack
            runtimes[-1].results.put_nowait(dict(id=seq, ok=True))
            start = time.perf_counter_ns()
            ack.add_done_callback(lambda _: receipt.append((time.perf_counter_ns()-start)/1e6))
            loop.call_soon(lambda: heartbeat.set_result((time.perf_counter_ns()-start)/1e6))
            for runtime in runtimes:
                runtime.consume_worker_updates()
            split = time.perf_counter_ns()
            pump.append((split-start)/1e6)
            total = 0
            for token, channel in manager.clients.items():
                assert channel.qsize() == buses
                for _ in range(buses):
                    item = channel.get_nowait()
                    assert item["status"]["controller"] == (token == manager.controller) and not item["incremental"]
                    assert len(item["samples"]) == 1
                    msg, omitted = page_message("data", item["status"], reversed(item["samples"]), 1)
                    assert not omitted
                    total += len(msg.encode("utf-8"))
            size.append(total)
            encode.append((time.perf_counter_ns()-split)/1e6)
            lag.append(await heartbeat)
            assert (await ack)["ok"]
        await once(1)
        for i in range(2, n+2):
            await once(i)
        gc.collect()
        tracemalloc.start()
        try:
            await once(n+2)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert len(receipt) == n+2 and not any(manager.viewer_drops.values())
        return dict(buses=buses, pages=pages, assemble_ms=metric(pump[1:-1]), encode_ms=metric(encode[1:-1]),
                    event_loop_ms=metric(lag[1:-1]), ack_dispatch_ms=metric(receipt[1:-1]),
                    bytes_all_pages=metric(size[1:-1]), traced_peak_bytes=peak,
                    omitted_samples=sum(manager.viewer_drops.values()))


async def main(args):
    checkout = args.checkout.resolve()
    sys.path[:0] = [str(checkout), str(checkout / "tests")]
    import viewer
    assert Path(viewer.__file__).resolve().is_relative_to(checkout)
    result = dict(version=viewer.__version__, python=sys.version.split()[0], repetitions=args.rounds)
    result["protocol"] = [row for count in (0,10,100) for mode in ("every_frame","on_change")
                          if (row := await protocol_case(count, mode, max(32, args.rounds*4)))]
    result["pages"] = [await page_case(count, pages, args.rounds) for count in (1,2,4) for pages in (1,4)]
    result["history"] = offline_history(args.rounds)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rounds", type=int, default=9, choices=range(3, 101))
    asyncio.run(main(parser.parse_args()))
