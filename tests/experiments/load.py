"""在已确认的一条总线上运行独立的锁零联合负载。只能从明确指定 --live 的 CLI 启动。"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json
import shutil
import time
from uuid import uuid4

from viewer.bridge.config import preset
from viewer.buses import BusManager
from viewer.paths import data_root, frontend_root
from viewer.server import Service
from viewer.settings import defaults, stored_bus, validate, Settings
from viewer.soak import environment, prepare_configuration
from .clients import RATE, BATCH_MS, Reader
from .page import Monitor, create_page, page_server
from .recording import summarize


def workload(config, ports):
    """只复制目标总线。丢弃原监听、其他总线、登录启动和一切写映射。"""
    bus = deepcopy(config)
    topology = bus["topology"]
    channels = topology["channels"]
    if not channels["ai"]:
        raise ValueError("两路 TCP 采集需要至少一个已确认的电压输入")
    if (not topology["confirmed"] or topology["issues"] or topology.get("identity_review_required")
            or topology.get("bus_id") != bus["id"] or not topology["modules"]):
        raise ValueError("拓扑未核对，不能进行联合负载实验")
    if any(r["action"] == "value" and r["voltage"] != 0
           for rules in bus["faults"]["policies"].values() for r in rules.values()):
        raise ValueError("联合负载禁止总线、网页或 TCP 失联策略指定非零电压")
    bus["faults"]["auto_reconnect"] = False
    bus["startup"]["auto_connect"] = True
    fingerprint = topology["fingerprint"]
    cards = []
    for profile, port in zip(("legacy", "extended"), ports, strict=True):
        card = preset(channels, fingerprint, profile, bus["id"])["cards"][0]
        outputs = 2 if profile == "legacy" else 0
        card.update(name="实验 " + profile, port=port, host="127.0.0.1", allow=["127.0.0.1/32"],
                    ao=[None]*outputs, ao_writable=[False]*outputs, start_on_boot=True,
                    authorize_on_boot=False, auto_reauthorize=False, sampling="hold", send_ms=BATCH_MS,
                    saved_divider=130_000_000 // RATE)
        if profile == "extended":
            card["ai"] = card["ai"][:8]
        cards.append(card)
    bus["bridge"] = dict(version=1, fingerprint=fingerprint, cards=cards)
    doc = defaults()
    doc["startup"]["open_browser"] = False
    doc["buses"] = [stored_bus(bus)]
    return validate(doc)


def check_limits(seconds, warmup, max_mib):
    for value, low, high, name in ((seconds, 1, 28800, "测量秒数"), (warmup, 0, 300, "预热秒数"),
                                   (max_mib, 16, 65536, "CSV 停止阈值 MiB")):
        if type(value) is not int or not low <= value <= high:
            raise ValueError(f"{name}须为 {low}–{high} 的整数")


def check_space(folder, csv_path, max_mib):
    if shutil.disk_usage(folder).free < 512 * 1024**2:
        raise ValueError("可用空间不足 512 MiB，停止录制")
    if csv_path and csv_path.exists() and csv_path.stat().st_size >= max_mib * 1024**2:
        raise ValueError("已达到 CSV 停止阈值")


def check_service(service, scope=None):
    status = service.status
    if not service.worker.is_alive() or service.service_error or service.worker.fatal_error:
        raise RuntimeError(service.service_error or service.worker.fatal_error or "工作进程已退出")
    operation = service.operation or {}
    if operation.get("state") in ("failed", "cancelled", "review"):
        raise RuntimeError(operation.get("message") or "总线未进入运行状态")
    if service.journal.error or service.record_error:
        raise RuntimeError(service.journal.error or service.record_error)
    if scope is None:
        return
    if (service.worker.current_scope != scope or status.get("connection") != "OP" or
            not service.bridge.active or service.bridge.suspended or len(service.bridge.cards) != 2):
        raise RuntimeError("运行代次、总线连接或实验监听发生变化")
    count = len(status["channels"]["ao"])
    if status.get("armed") or status.get("output_owners") != ["locked"]*count or status.get("targets") != [0]*count:
        raise RuntimeError("未能确认全部输出锁定且目标为零")


async def wait_for(predicate, check, seconds, reason):
    until = time.monotonic()+seconds
    while True:
        check()
        if predicate():
            return
        if time.monotonic() >= until:
            raise TimeoutError(reason)
        await asyncio.sleep(.05)


async def measure(manager, monitor, seconds, warmup, max_mib, report):
    service = manager.runtime()
    await wait_for(lambda: service.status.get("ready") and len(service.bridge.cards) == 2,
                   lambda: check_service(service), 45, "未等到 OP 或两个只读监听，检查端口和连接日志")
    scope = service.worker.current_scope
    check_service(service, scope)
    cards = service.settings.data["bridge"]["cards"]
    if (set(service.bridge.cards) != {c["id"] for c in cards}
            or any(any(c["ao_writable"]) or any(c["ao"]) for c in cards)):
        raise RuntimeError("运行中的虚拟卡与只读实验配置不匹配")
    readers = [Reader(card, scope) for card in cards]
    report.update(run_id=scope[0], bus_id=scope[1], connection_epoch=scope[2],
                  devices=service.status["devices"], expected_wkc=service.status["expected_wkc"],
                  outputs=len(service.status["channels"]["ao"]))
    tasks = []
    start = end = None
    streams = None

    def check():
        monitor.check()
        check_service(service, scope)
        for task in tasks:
            if task.done():
                task.result()
                raise RuntimeError("采集客户端提前结束")
        if len(manager.clients) > 1 or any(len(card.sessions) > 1 for card in service.bridge.cards.values()):
            raise RuntimeError("只允许一个实时页面参加本次测量")
        if monitor.measuring and not manager.clients:
            raise RuntimeError("网页 WebSocket 已断开")

    try:
        await wait_for(lambda: manager.clients and monitor.drawing(), check, 90, "等待可见的实时曲线页超时")
        monitor.measuring = True
        tasks = [asyncio.create_task(reader.run()) for reader in readers]
        await wait_for(lambda: all(r.frames for r in readers), check, 8, "TCP 采集未提供有效首帧")
        until = time.monotonic()+warmup
        await wait_for(lambda: time.monotonic() >= until, check, warmup+2, "预热超时")
        service.record_start()
        path = service.recording
        report.update(csv=path.name, recording_id=service.recording_id)
        for reader in readers:
            reader.reset()
        initial_pulses = monitor.count
        start = time.perf_counter_ns()
        planned_end = start + seconds*10**9
        next_check = 0
        while True:
            check()
            if service.recording_status() != "recording":
                raise RuntimeError("CSV 录制提前结束")
            if any(not card.sessions for card in service.bridge.cards.values()):
                raise RuntimeError("TCP 实验客户端已离开")
            now = time.perf_counter_ns()
            if now >= next_check:
                await asyncio.to_thread(check_space, manager.data_dir, path, max_mib)
                now = time.perf_counter_ns()
                next_check = now + 10**9
            if now >= planned_end:
                end = now
                streams = {r.card['profile']: r.report((end-start)/1e9) for r in readers}
                break
            await asyncio.sleep(min(.1, (planned_end-now)/1e9))
        # 录制来自遥测批次。等水位越过结束时刻再封存，统计只使用 [start, end)。
        await wait_for(lambda: service.recent and (service.recent[-1].get("host_send_ns") or 0) >= end,
                       check, 3, "遥测没有覆盖测量尾部")
        points = await asyncio.to_thread(service.history.query, limit=200)
        if not points["rows"]:
            raise RuntimeError("诊断历史没有周期样本")
        report.update(diagnostics_points=len(points["rows"]), viewer_drops=sum(manager.viewer_drops.values()),
                      journal_drops=manager.journal.dropped,
                      source_drops=service.status.get("source_drops"),
                      telemetry_drops=service.status.get("telemetry_sample_drops"))
    finally:
        # 终止网络客户端和录制。耗时的 CSV 分析在原生进程已退出后进行。
        monitor.measuring = False
        service.record_stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if start is not None:
            stop = end or time.perf_counter_ns()
            elapsed = (stop-start)/1e9
            report.update(elapsed_s=elapsed, window=[start, stop], page_pulses=monitor.count-initial_pulses, plots=monitor.peak_plots,
                          streams=streams or {r.card["profile"]: r.report(elapsed) for r in readers})



def verdict(report):
    streams = report.get("streams", {})
    complete = bool(
        not report.get("error") and report.get("source_complete") and report.get("diagnostics_points")
        and report.get("page_pulses") and report.get("elapsed_s", 0) >= report["duration_s"]
        and set(streams) == {"legacy", "extended"} and all(s["frames"] for s in streams.values()))
    valid = bool(complete and report.get("zero_ack") and report.get("normal_exit")
                 and all(report.get(k) == 0 for k in (
                     "source_drops", "telemetry_drops", "journal_drops", "sequence_gaps", "wkc_errors",
                     "nonzero_outputs", "unknown_output_receipts"))
                 and set(report["cycle_outcomes"]) == {"ok"}
                 and not any(s["frame_gaps"] for s in streams.values())
                 and not streams["extended"]["invalid_frames"])
    limits = None
    if report["target_period_ms"] == 1 and report["duration_s"] >= 1800 and len(report.get("devices", [])) == 8:
        stats = report.get("interval_ms", {})
        limits = bool(valid and stats.get("count") and stats["p99"] <= 1.2
                      and stats["p99_9"] <= 2 and stats["max"] <= 5)
    report.update(workload_complete=complete, passed=valid and limits is not False, within_1ms_limits=limits)


def finish(folder, worker, report):
    receipt = worker.shutdown_record or {}
    expected = tuple(report.get(k) for k in ("run_id", "bus_id", "connection_epoch"))
    matched = all(expected) and expected == tuple(receipt.get(k) for k in ("run_id", "bus_id", "connection_epoch"))
    report.update(exitcode=worker.exitcode, shutdown_reason=receipt.get("reason"),
                  zero_ack=bool(matched and receipt.get("was_online") and receipt.get("zero_acknowledged") is True),
                  normal_exit=bool(matched and receipt.get("reason") == "requested" and worker.exitcode == 0
                                   and not worker.fatal_error and worker.tail_drain_state == "complete"))
    if report.get("csv") and report.get("window"):
        summary = summarize(folder / "recordings" / report["csv"], scope=expected, window=report["window"],
                            recording_id=report["recording_id"], period_ms=report["target_period_ms"],
                            outputs=report["outputs"])
        if summary["expected_wkc"] != report["expected_wkc"]:
            raise ValueError("CSV 预期 WKC 与启动时不一致")
        report.update(summary)


async def run(args):
    check_limits(args.seconds, args.warmup, args.max_mib)
    index = (frontend_root() / "index.html").read_text(encoding="utf-8")
    if "<head>" not in index or "<body>" not in index:
        raise ValueError("请先构建当前 Vue 前端")
    adapter = {}
    config, overrides = prepare_configuration(Settings(), args.bus_id, args.adapter_guid, adapter=adapter,
                                              period_ms=args.period_ms, receive_timeout_us=args.receive_timeout_us)
    doc = workload(config, (args.legacy_port, args.extended_port))
    hardware = config["hardware"]
    report = dict(schema=1, kind="business_load", full_business=True, duration_s=args.seconds, warmup_s=args.warmup,
                  workload=dict(legacy_hz=RATE, extended_hz=RATE, sampling="hold", send_ms=BATCH_MS,
                                mapped_ai=min(8, len(config["topology"]["channels"]["ai"])), metadata="on_change"),
                  target_period_ms=args.period_ms, receive_timeout_us=hardware["receive_timeout_us"],
                  timeout_exceeds_period=hardware["receive_timeout_us"] > args.period_ms * 1000,
                  sync=hardware["sync"], spin_tail_us=0, trace_requested=False,
                  environment=environment(adapter), runtime_overrides=overrides,
                  started_utc=datetime.now(timezone.utc).isoformat(), zero_ack=False, passed=False)
    folder = data_root() / "logs/experiments" / ("load-" + uuid4().hex)
    folder.mkdir(parents=True)
    check_space(folder, None, args.max_mib)
    target = folder / "report.json"
    print("本次测量结果保存在", target, flush=True)
    # 本地保存独立的试次配置。显式指定配置文件，不改 LOCALAPPDATA 或用户的正式配置。
    settings = Settings(path=folder / "settings.json")
    confirmed = settings.save(doc, settings.data["revision"])
    if confirmed["buses"] != doc["buses"]:
        raise ValueError("隔离测量配置不一致")
    manager = None
    monitor = Monitor()
    try:
        manager = BusManager(Service, settings=settings, data_dir=folder)
        try:
            manager.start()
            async with page_server(create_page(manager, monitor, index)) as url:
                print(f"请在 90 秒内打开 {url} 并保持一个曲线页可见。Ctrl+C 可随时结束。", flush=True)
                await measure(manager, monitor, args.seconds, args.warmup, args.max_mib, report)
        finally:
            await manager.close()
    except (Exception, asyncio.CancelledError) as exc:
        report["error"] = str(exc) or type(exc).__name__
    finally:
        if manager is not None:
            try:
                finish(folder, manager.runtime().worker, report)
            except Exception as exc:
                report["error"] = (report.get("error", "") + " " + (str(exc) or type(exc).__name__)).strip()
        verdict(report)
        target.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2), encoding="utf-8")
    return report
