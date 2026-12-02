"""以原生通信进程运行 10 ms、全通道锁定的零输出诊断。"""
import argparse
from array import array
from collections import Counter
import json
import math
from pathlib import Path
from queue import Empty
import statistics
import time
from uuid import uuid4

from .adapters import adapter_guid, check_adapter
from .native.service_runtime import NativeRuntime
from .paths import data_root
from .settings import BusSettings, Settings, validate_bus


PERIOD_MS = 10
POLL_SECONDS = .005
MAX_SECONDS = 3600


def prepare_configuration(store, bus_id, guid):
    if store.error:
        raise ValueError(store.error)
    config = BusSettings(store, bus_id).data  # Independent, revisioned copy of this bus only.
    topology = config["topology"]
    if (not topology["confirmed"] or not topology["fingerprint"] or not topology["modules"] or
            topology["issues"] or topology.get("identity_review_required") or topology.get("bus_id") != bus_id):
        raise ValueError("请先在仪表盘核对并确认本总线的拓扑")
    selected = fr"\Device\NPF_{{{adapter_guid(guid)}}}"
    if selected.upper() != config["hardware"]["interface"].upper():
        raise ValueError("所选网卡与已确认总线保存的网卡不一致")
    for channel, rule in config["faults"]["policies"]["bus"].items():
        if rule["action"] == "value" and rule["voltage"] != 0:
            raise ValueError(f"通道 {channel} 的总线故障策略会输出非零电压，请先调整为零输出策略")
    row = check_adapter(selected)
    config["hardware"]["interface"] = row["interface"]
    overrides = {}
    if config["hardware"]["period_ms"] != PERIOD_MS:
        overrides["hardware/period_ms"] = [config["hardware"]["period_ms"], PERIOD_MS]
        config["hardware"]["period_ms"] = PERIOD_MS
    if config["faults"]["auto_reconnect"]:
        overrides["faults/auto_reconnect"] = [True, False]
        config["faults"]["auto_reconnect"] = False
    return validate_bus(config), overrides


def distribution(values):
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    def rank(q):
        return ordered[math.ceil(q * len(ordered)) - 1]
    return dict(count=len(ordered), min=ordered[0], median=statistics.median(ordered),
                p50=rank(.5), p95=rank(.95), p99=rank(.99), p99_9=rank(.999), max=ordered[-1])


class Observation:
    def __init__(self, run_id, config, duration, overrides):
        self.run_id, self.bus_id = run_id, config["id"]
        self.ao_count = len(config["topology"]["channels"]["ao"])
        self.epoch = None
        self.last_seq = 0
        self.last_sample_ns = 0
        self.intervals, self.roundtrips = array("d"), array("d")
        # Two packed timing series; a damaged source cannot grow them indefinitely.
        self.capacity = (duration + 10) * (1000 // PERIOD_MS)
        self.outcomes = Counter()
        self.report = dict(run_id=run_id, bus_id=self.bus_id, interface=config["hardware"]["interface"],
                           target_period_ms=PERIOD_MS, duration_s=duration, runtime_overrides=overrides,
                           cycles=0, tail_cycles=0, wkc_errors=0, sequence_gaps=0, sequence_errors=0,
                           invalid_timestamps=0, missing_roundtrips=0, unknown_output_receipts=0, nonzero_outputs=0,
                           statistics_overflow=0, missed_slots=0, source_drops=0, source_queue_drops=0,
                           native_ring_drops=0, rollover_discarded_samples=0, passed=False)

    def status(self, state):
        for key in ("source_drops", "source_queue_drops", "native_ring_drops", "rollover_discarded_samples"):
            self.report[key] = max(self.report[key], state.get(key, 0))

    def packet(self, packet, tail):
        self.status(packet["status"])
        for row in packet["samples"]:
            if (row["run_id"], row["bus_id"]) != (self.run_id, self.bus_id):
                raise ValueError("源采样不属于本次长测")
            if self.epoch is None:
                self.epoch = row["connection_epoch"]
            if self.epoch != row["connection_epoch"]:
                raise ValueError("零输出长测期间连接代次发生变化")
            r = self.report
            seq = row["cycle_seq"]
            if seq <= self.last_seq:
                r["sequence_errors"] += 1
            else:
                r["sequence_gaps"] += seq - self.last_seq - 1
                self.last_seq = seq
            r["cycles"] += 1
            r["tail_cycles"] += int(tail)
            self.last_sample_ns = time.perf_counter_ns()
            r["missed_slots"] = max(r["missed_slots"], row["missed_slots"])
            self.outcomes[row["cycle_outcome"]] += 1
            expected = row["expected_wkc"]
            if not expected or row["wkc"] != expected:
                r["wkc_errors"] += 1
            for key, series in (("interval_ms", self.intervals), ("roundtrip_ms", self.roundtrips)):
                value = row[key]
                if value is None:
                    if key == "roundtrip_ms":
                        r["missing_roundtrips"] += 1
                elif not math.isfinite(value) or value < 0:
                    r["invalid_timestamps"] += 1
                elif len(series) >= self.capacity:
                    r["statistics_overflow"] += 1
                else:
                    series.append(value)
            receipt = row["output_confirmation"]
            requested = receipt["requested"]
            if (len(requested) != self.ao_count or any(v != 0 for v in requested) or
                    any(v != 0 for v in (receipt.get("safety_requested") or ())) or
                    any(v is not None and v != 0 for v in row["ao"])):
                r["nonzero_outputs"] += 1
            if self.ao_count and receipt["state"] != "acknowledged":
                r["unknown_output_receipts"] += 1

    def finish(self, runtime, log, completed):
        r = self.report
        r.update(connection_epoch=self.epoch, last_cycle_seq=self.last_seq,
                 interval_ms=distribution(self.intervals), roundtrip_ms=distribution(self.roundtrips),
                 cycle_outcomes=dict(self.outcomes), exitcode=runtime.exitcode, shutdown_log=str(log),
                 runtime_error=runtime.fatal_error, shutdown_event=runtime.shutdown_record)
        # A per-run native JSONL file survives a lost final pipe message.
        record = None
        if log.is_file() and log.stat().st_size <= 1024 * 1024:
            try:
                records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
                record = next((item for item in reversed(records) if isinstance(item, dict) and
                               (item.get("run_id"), item.get("bus_id"), item.get("connection_epoch")) ==
                               (self.run_id, self.bus_id, self.epoch)), None)
            except (OSError, UnicodeError, ValueError) as exc:
                r["shutdown_log_error"] = str(exc)
        r["shutdown_record"] = record
        r["zero_ack"] = bool(record and record.get("was_online") and record.get("zero_acknowledged") is True)
        if record:
            self.status(record)
            final_seq = record.get("cycle_seq")
            if type(final_seq) is int and final_seq >= self.last_seq:
                r["sequence_gaps"] += final_seq - self.last_seq
            else:
                r["sequence_errors"] += 1
        r["passed"] = bool(
            completed and r["cycles"] > r["tail_cycles"] and not runtime.is_alive() and runtime.exitcode == 0
            and not runtime.fatal_error and r["zero_ack"] and record.get("reason") == "requested"
            and set(self.outcomes) == {"ok"} and not any(r[k] for k in (
                "wkc_errors", "sequence_gaps", "sequence_errors", "invalid_timestamps", "source_drops",
                "missing_roundtrips", "unknown_output_receipts", "nonzero_outputs", "statistics_overflow")))
        return r


def consume(runtime, observation, *, tail=False):
    # Each queue has a fixed capacity. Drain source first; slower telemetry is
    # a second representation of these samples and is never counted twice.
    for q in (runtime.source, runtime.telemetry, runtime.events):
        for _ in range(q.maxsize):
            try:
                packet = q.get_nowait()
            except Empty:
                break
            if q is runtime.source:
                observation.packet(packet, tail)
            elif q is runtime.telemetry:
                observation.status(packet["status"])
    if not tail:
        if observation.report["nonzero_outputs"]:
            raise RuntimeError("采样出现非零输出或 AO 目录不一致，已停止零输出长测")
        if runtime.fatal_error or not runtime.is_alive():
            raise RuntimeError(runtime.fatal_error or "原生通信进程提前退出")
        runtime.heartbeat(1, time.perf_counter_ns())


def command(runtime, observation, number, action, args):
    deadline = time.perf_counter_ns() + 30_000_000_000
    ident = f"soak-{number}"
    runtime.submit(dict(id=ident, command_id=number, run_id=runtime.run_id, bus_id=runtime.bus_id,
                        connection_epoch=runtime.current_scope[2], write_generation=1, emergency_seq=0,
                        deadline_ns=deadline, action=action, args=args))
    while time.perf_counter_ns() < deadline:
        consume(runtime, observation)
        try:
            answer = runtime.results.get(timeout=POLL_SECONDS)
        except Empty:
            continue
        if answer.get("id") != ident or answer.get("run_id") != runtime.run_id or answer.get("command_id") != number:
            raise RuntimeError("收到未知长测命令的回执")
        if not answer["ok"]:
            raise RuntimeError(answer.get("error") or f"原生 {action} 命令未获确认")
        return answer["result"]
    raise TimeoutError(f"原生 {action} 命令回执超时")


def run_soak(config, duration, folder, overrides, *, runtime_factory=NativeRuntime):
    if type(duration) is not int or not 1 <= duration <= MAX_SECONDS:
        raise ValueError(f"--seconds 必须为 1–{MAX_SECONDS} 的整数")
    run_id = uuid4().hex
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "zero-soak" / run_id / "backend-shutdown.jsonl"
    observation = Observation(run_id, config, duration, overrides)
    runtime = runtime_factory(run_id, config, shutdown_log=log)
    completed = False
    try:
        runtime.heartbeat(1, time.perf_counter_ns())
        runtime.start()
        command(runtime, observation, 1, "configure", {"config": config})
        status = command(runtime, observation, 2, "connect", {"interface": config["hardware"]["interface"]})
        if status["connection"] != "OP":
            raise RuntimeError(status.get("reason") or "已确认拓扑与实际扫描不一致，未进入 OP")
        if status["output_owners"] != ["locked"] * observation.ao_count:
            raise RuntimeError("原生连接未确认全部 AO 已锁定")
        observation.report.update(devices=status["devices"], mapping=status.get("mapping"), expected_wkc=status["expected_wkc"],
                                  watchdog_ms=status.get("watchdog_ms"))
        start = time.perf_counter_ns()
        deadline = start + duration * 1_000_000_000
        while time.perf_counter_ns() < deadline:
            consume(runtime, observation)
            now = time.perf_counter_ns()
            if now - max(start, observation.last_sample_ns) > 2_000_000_000:
                raise RuntimeError("原生源队列连续两秒没有采样")
            time.sleep(min(POLL_SECONDS, max(0, deadline-now)/1e9))
        consume(runtime, observation)
        observation.report["elapsed_s"] = (time.perf_counter_ns()-start)/1e9
        completed = True
    except (Exception, KeyboardInterrupt) as exc:
        observation.report["error"] = str(exc) or type(exc).__name__
    finally:
        runtime.stop()
        until = time.monotonic()+5
        try:
            while runtime.is_alive() and time.monotonic() < until:
                consume(runtime, observation, tail=True)
                runtime.join(POLL_SECONDS)
            if runtime.is_alive():
                completed = False
                observation.report["stop_error"] = "正常退出超时，已请求终止，零值回执以退出日志为准"
                runtime.terminate()
            runtime.join(1)
            consume(runtime, observation, tail=True)
        except (Exception, KeyboardInterrupt) as exc:
            completed = False
            observation.report["stop_error"] = str(exc) or type(exc).__name__
            runtime.join(5)
        report = observation.finish(runtime, log, completed)
        temporary = folder / f".zero-soak-{run_id}.tmp"
        try:
            temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(folder / "zero-soak.json")
        finally:
            temporary.unlink(missing_ok=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="EtherCAT 原生通信进程零输出长测")
    parser.add_argument("--adapter-guid", required=True, help="所选物理有线网卡的 InterfaceGuid")
    parser.add_argument("--bus-id", required=True, help="已确认拓扑的总线 ID")
    parser.add_argument("--seconds", type=int, default=180)
    args = parser.parse_args()
    if not 1 <= args.seconds <= MAX_SECONDS:
        parser.error(f"--seconds 必须为 1–{MAX_SECONDS} 的整数")
    try:
        config, overrides = prepare_configuration(Settings(), args.bus_id, args.adapter_guid)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    report = run_soak(config, args.seconds, data_root() / "logs", overrides)
    print(json.dumps({k: v for k, v in report.items() if k != "mapping"}, ensure_ascii=False), flush=True)
    if not report["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
