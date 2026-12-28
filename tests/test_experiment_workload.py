"""联合负载的离线验收。仅替换原生进程和绘图探针，走真实管理服务、HTTP/WS、两个 TCP 客户端与 CSV。"""
import asyncio
from copy import deepcopy
import http.client
import json
from queue import Queue
import socket
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from websockets.asyncio.client import connect

from browser.fixture_server import Bus, model_config
from experiments import load, page, recording
from experiments.__main__ import main
from viewer import server
from viewer.settings import Settings


def ports():
    with socket.socket() as a, socket.socket() as b:
        for sock in (a, b):
            sock.bind(("127.0.0.1", 0))
        return a.getsockname()[1], b.getsockname()[1]


class ModelService(server.Service):
    def start_worker(self):
        config = self.settings.data
        self.model = Bus(config, online=True)
        bus, top = self.model, config["topology"]
        self.status.update(bus.scope(), connection="OP", health="NORMAL", control_mode="TCP", ready=True,
                           channels=top["channels"], devices=top["devices"], fingerprint=top["fingerprint"],
                           output_owners=bus.owners, targets=bus.targets, armed=False, expected_wkc=10, wkc=10,
                           period_ms=config["hardware"]["period_ms"], source_drops=0, telemetry_sample_drops=0)
        self.run_id = bus.run
        self.worker = SimpleNamespace(current_scope=(bus.run, bus.id, bus.epoch), is_alive=lambda: not self.stopping,
                                      join=lambda _:None, stop=self.cleanup, heartbeat=lambda *a:None, exitcode=None,
                                      fatal_error="", shutdown_record=None, tail_drain_state="pending")
        self.source, self.events, self.results, self.telemetry = (Queue(32) for _ in range(4))

    def cleanup(self):
        self.worker.exitcode = 0
        self.worker.shutdown_record = dict(self.model.scope(), reason="requested", was_online=True,
                                           zero_acknowledged=True)
        self.worker.tail_drain_state = "complete"

    async def bridge_request(self, action, args, *a, **kw):
        if action == "bridge_setup":
            assert all(not card["outputs"] for card in args["cards"])
        else:
            assert action == "web_presence"
        return {}

    async def supervise(self):
        await self.bridge.start(self.status)
        stamp = time.perf_counter_ns()-500_000
        while True:
            self.task_health.progress("supervise")
            # Windows 的 asyncio 在频繁 I/O 下可能提前唤醒。按固定的模型时钟生成批次，
            # 避免每次唤醒都伪造一个新周期。生产工具只读取真实的主站发送时间。
            now = time.perf_counter_ns()
            rows = []
            while stamp+200_000 <= now:
                if len(rows) == 100:
                    raise RuntimeError("测试模型超过一秒没有取得调度")
                self.model.tick()
                n = self.model.seq
                rows.append(dict(self.model.latest, mode="MODEL", period_ms=10, cycle_seq=n, scheduled_seq=n,
                                 time_ns=stamp, planned_ns=stamp-100, host_send_ns=stamp, host_return_ns=stamp+200_000,
                                 cycle_outcome="ok", interval_ms=10, roundtrip_ms=.2, missed_slots=0))
                stamp += 10_000_000
            if rows:
                self.status.update(cycle_seq=n, scheduled_seq=n, ao=rows[-1]["ao"])
                for queue in (self.source, self.telemetry):
                    queue.put_nowait(dict(status=self.status.copy(), samples=[r.copy() for r in rows], published_ns=now))
            await asyncio.sleep(.02)


def post(url, path, data=""):
    target = urlsplit(url)
    conn = http.client.HTTPConnection(target.hostname, target.port, timeout=2)
    try:
        conn.request("POST", path, body=data, headers={"Origin": f"http://{target.netloc}",
                                                      "Content-Type": "application/json"})
        reply = conn.getresponse()
        return reply.status, reply.read()
    finally:
        conn.close()


async def client(url):
    origin = url.split("/#")[0]
    async with connect(origin.replace("http:", "ws:") + "/ws", origin=origin, proxy=None, close_timeout=1) as conn:
        await conn.recv()
        denied = await asyncio.to_thread(post, url, "/api/commands", '{"action":"arm","id":"cmd","sequence":1,"args":{}}')
        assert denied[0] == 403 and "仅提供观察" in denied[1].decode()
        while True:
            await conn.recv()
            result = await asyncio.to_thread(post, url, "/_experiment/pulse?active=1&plots=16")
            assert result[0] == 200
            await asyncio.sleep(.05)


async def run_offline(tmp_path, monkeypatch, *, browser=client, seconds=1):
    from viewer.bridge import runtime
    monkeypatch.setattr(runtime, "local_addresses", lambda:["127.0.0.1"])
    config = model_config("line")
    topology = config["topology"]
    assert len(topology["modules"]) == 8
    doc = load.workload(config, ports())
    store = Settings(path=tmp_path/"settings.json")
    store.save(doc, 0)
    manager = load.BusManager(ModelService, settings=store, data_dir=tmp_path)
    report = dict(duration_s=seconds, target_period_ms=10)
    monitor = page.Monitor()
    try:
        manager.start()
        index = (load.frontend_root() / "index.html").read_text(encoding="utf-8") if browser != client else "<head></head><body></body>"
        app = page.create_page(manager, monitor, index)
        async with page.page_server(app) as url:
            async with asyncio.TaskGroup() as tasks:
                tab = tasks.create_task(browser(url))
                async with asyncio.timeout(seconds + (20 if browser == client else 95)):
                    await load.measure(manager, monitor, seconds, 0, 64, report)
                tab.cancel()
    finally:
        await manager.close()
    assert manager.runtime().recording_status() == "complete"
    load.finish(tmp_path, manager.runtime().worker, report)
    load.verdict(report)
    return report


def test_offline_business_combines_real_protocols_and_writer(tmp_path, monkeypatch):
    result = asyncio.run(run_offline(tmp_path, monkeypatch))
    assert result["passed"] and result["workload_complete"] and result["within_1ms_limits"] is None, result
    assert result["zero_ack"] and result["wkc_errors"] == result["sequence_gaps"] == 0
    assert 100 <= result["cycles"] <= 200 and result["page_pulses"] and result["diagnostics_points"]
    assert result["interval_ms"]["max"] == 10 and result["observed_hz"] == 100
    legacy, extended = result["streams"]["legacy"], result["streams"]["extended"]
    assert legacy["bytes"] == 1460 * legacy["frames"] > 0
    assert extended["held_points"] + extended["frames"] == extended["samples"]
    assert extended["send_to_client_ms"]["count"] == extended["frames"]
    target = tmp_path/"recordings"/result["csv"]
    with pytest.raises(ValueError, match="身份"):
        recording.summarize(target, recording_id="previous-recording")
    assert recording.summarize(target)["cycles"] >= result["cycles"]
    meta = target.with_suffix(".json")
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["samples"] += 1
    meta.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="行数"):
        recording.summarize(target)


def test_live_requires_explicit_flag_and_isolated_readonly_mapping():
    with pytest.raises(SystemExit):
        main(["package"])
    with pytest.raises(SystemExit):
        main(["load", "--adapter-guid", "guid", "--bus-id", "line"])
    config = model_config("line")
    original = deepcopy(config)
    doc = load.workload(config, (15600, 15700))
    assert original == config
    bus, = doc["buses"]
    assert bus["startup"]["auto_connect"] and not bus["faults"]["auto_reconnect"]
    for c in bus["bridge"]["cards"]:
        assert not any(c["ao"]) and not any(c["ao_writable"]) and not c["authorize_on_boot"]
        assert c["host"] == "127.0.0.1" and c["allow"] == ["127.0.0.1/32"]
    with pytest.raises(ValueError, match="端口"):
        load.workload(config, (12345, 12345))
    config["faults"]["policies"]["tcp"][config["topology"]["channels"]["ao"][0]["id"]] = dict(action="value", voltage=1)
    with pytest.raises(ValueError, match="非零"):
        load.workload(config, (15600, 15700))


def test_visible_page_and_current_scope_are_required(monkeypatch):
    meter = page.Monitor()
    assert not meter.drawing()
    meter.measuring = True
    meter.update(True, 8)
    assert meter.drawing() and meter.peak_plots == 8
    meter.last_draw -= 4
    with pytest.raises(RuntimeError, match="绘图"):
        meter.check()
    meter.update(False, 0)
    meter.update(True, 8)
    with pytest.raises(RuntimeError, match="隐藏"):
        meter.check()
    service = SimpleNamespace(worker=SimpleNamespace(current_scope=("r","b","e"), is_alive=lambda:True, fatal_error=""),
                              service_error="", record_error="", operation={}, status={}, journal=SimpleNamespace(error=""))
    with pytest.raises(RuntimeError, match="代次"):
        load.check_service(service, ("r","b","old"))


def test_limit_gate_never_promotes_short_runs_or_source_gaps():
    base = dict(target_period_ms=1, devices=list(range(8)), duration_s=1800, elapsed_s=1800,
                source_complete=True, diagnostics_points=10, page_pulses=3600, source_drops=0,
                telemetry_drops=0, journal_drops=0, sequence_gaps=0, wkc_errors=0, nonzero_outputs=0,
                unknown_output_receipts=0, cycle_outcomes={"ok":1800000}, zero_ack=True, normal_exit=True,
                streams=dict(legacy=dict(frames=100, frame_gaps=0), extended=dict(frames=200, frame_gaps=0, invalid_frames=0)),
                interval_ms=dict(count=1799999, p99=1.2, p99_9=2, max=5))
    for changes, expected in (({}, True), (dict(duration_s=1799), None), (dict(devices=[{}]), None),
                              (dict(zero_ack=False), False), (dict(source_drops=1), False),
                              (dict(interval_ms=dict(base["interval_ms"], max=5.001)), False),
                              (dict(wkc_errors=1), False), (dict(page_pulses=0), False)):
        report = base | changes
        load.verdict(report)
        assert report["within_1ms_limits"] is expected


def test_local_lifecycle_rejects_wrong_build_or_checksum_without_launch(tmp_path):
    from experiments.package import digest, local_build
    folder = tmp_path / "dist"
    folder.mkdir()
    exe = folder/"EtherCAT-Viewer-v1-windows-x64.exe"
    exe.write_bytes(b"inert")
    sha = digest(exe)
    manifest = dict(asset=dict(name=exe.name, size_bytes=exe.stat().st_size, sha256=sha),
                    native=dict(app_version="1"), application=dict(git_head="head"))
    exe.with_suffix(".exe.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    exe.with_suffix(".exe.sha256").write_text(sha+"  "+exe.name+"\n", encoding="utf-8")
    assert local_build(tmp_path.resolve(), "1", "head") == (exe, sha)
    with pytest.raises(RuntimeError, match="提交"):
        local_build(tmp_path.resolve(), "1", "other")
    exe.write_bytes(b"changed")
    with pytest.raises(RuntimeError, match="校验值"):
        local_build(tmp_path.resolve(), "1", "head")
