"""以原生通信进程运行全通道锁定的零输出诊断，默认 10 ms。"""
import argparse
from array import array
from collections import Counter, deque
import hashlib
import json
import math
from pathlib import Path
import platform
from queue import Empty
import statistics
import subprocess
from datetime import datetime, timezone
from functools import partial
import time
from uuid import uuid4

from . import __version__
from .adapters import adapter_guid, check_adapter
from .native.paths import native_binaries
from .native.service_runtime import NativeRuntime
from .paths import data_root
from .settings import BusSettings, Settings, validate_bus


PERIOD_MS = 10
POLL_SECONDS = .005
MAX_SECONDS = 8 * 3600


def prepare_configuration(store, bus_id, guid, *, period_ms=PERIOD_MS, receive_timeout_us=None, adapter=None):
    if type(period_ms) is not int or not 1 <= period_ms <= 50:
        raise ValueError("周期必须为 1–50 ms 整数")
    if receive_timeout_us is not None and (type(receive_timeout_us) is not int or not 100 <= receive_timeout_us <= 20000):
        raise ValueError("收包超时须为 100–20000 μs 整数")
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
    if adapter is not None:
        adapter.update((key, row.get(key)) for key in ("guid", "description", "speed", "driver_version"))
    config["hardware"]["interface"] = row["interface"]
    overrides = {}
    for key, new in (("period_ms", period_ms), ("receive_timeout_us", receive_timeout_us)):
        old = config["hardware"][key]
        if new is not None and old != new:
            overrides[f"hardware/{key}"] = [old, new]
            config["hardware"][key] = new
    if config["faults"]["auto_reconnect"]:
        overrides["faults/auto_reconnect"] = [True, False]
        config["faults"]["auto_reconnect"] = False
    return validate_bus(config), overrides


def environment(adapter):
    """在主站启动前固定版本、网卡和实际二进制，避免在周期路径上查询 Git 或读取文件。"""
    build = native_binaries()
    result = dict(adapter=adapter, python=platform.python_version(), os=platform.platform(),
                  version=__version__, source_head=None, tracked_changes=None)
    for key, path in (("executable_sha256", build.executable), ("atomic_sha256", build.atomic_dll)):
        with path.open("rb") as file:
            result[key] = hashlib.file_digest(file, "sha256").hexdigest()
    def git(*args):
        return subprocess.run(["git", "--no-optional-locks", *args], cwd=Path(__file__).resolve().parents[1],
                              check=True, capture_output=True, timeout=5).stdout.strip()
    try:
        result["source_head"] = git("rev-parse", "HEAD").decode("ascii")
        result["tracked_changes"] = bool(git("status", "--porcelain", "--untracked-files=no"))
    except (OSError, UnicodeError, subprocess.SubprocessError):
        pass  # 源码压缩包等环境可能没有 Git 元数据。
    return result


def distribution(values):
    if not values:
        return {"count": 0}
    ordered = sorted(values)
    def rank(q):
        return ordered[math.ceil(q * len(ordered)) - 1]
    return dict(count=len(ordered), min=ordered[0], median=statistics.median(ordered),
                p50=rank(.5), p95=rank(.95), p99=rank(.99), p99_9=rank(.999), max=ordered[-1])


class LongSeries:
    """长测使用有界直方图。分位数向上取整到微秒，超出 100 ms 后按毫秒分桶。"""
    def __init__(self):
        self.bins = Counter()
        self.count = 0
        self.low = self.high = None

    def __len__(self):
        return self.count

    def append(self, ms):
        # 超过一分钟的间隔归入一个桶，保留真实最大值。避免稀疏大值耗尽内存。
        bucket = math.ceil(ms * 1000) if ms <= 100 else min(60001, math.ceil(ms)) * 1000
        self.bins[bucket] += 1
        self.count += 1
        self.low = ms if self.low is None else min(self.low, ms)
        self.high = ms if self.high is None else max(self.high, ms)

    def summary(self):
        if not self.count:
            return {"count": 0}
        pairs = sorted(self.bins.items())

        def rank(position):
            for upper, size in pairs:
                position -= size
                if position <= 0:
                    return self.high if upper > 60_000_000 else min(self.high, upper / 1000)

        n = self.count
        return dict(count=n, min=self.low, max=self.high,
                    median=(rank((n+1)//2)+rank((n+2)//2))/2, p50=rank(math.ceil(n*.5)),
                    p95=rank(math.ceil(n*.95)), p99=rank(math.ceil(n*.99)), p99_9=rank(math.ceil(n*.999)))


def launch_probe(args, *, trace, spin_tail_us, **kwargs):
    if trace is not None:
        args = [*args, "--timing-trace", str(trace), "--trace-capacity", "131072", "--soem-trace", "1"]
    if spin_tail_us:
        args = [*args, "--spin-tail-us", str(spin_tail_us)]
    return subprocess.Popen(args, **kwargs)


class Observation:
    def __init__(self, run_id, config, duration, overrides):
        self.run_id, self.bus_id = run_id, config["id"]
        self.ao_count = len(config["topology"]["channels"]["ao"])
        self.epoch = None
        self.last_seq = 0
        self.last_sample_ns = 0
        period = config["hardware"]["period_ms"]
        self.capacity = math.ceil((duration + 10) * 1000 / period)
        self.long = self.capacity > 2_000_000
        self.intervals, self.roundtrips = (LongSeries(), LongSeries()) if self.long else (array("d"), array("d"))
        self.start_send = self.last_send = None
        self.recent = deque(maxlen=4)
        self.windows = {}
        self.keep_until = self.longest = 0
        self.last_considered = 0
        self.peak = {}
        self.peak_until = 0
        self.wkc = Counter()
        self.outcomes = Counter()
        self.report = dict(run_id=run_id, bus_id=self.bus_id, interface=config["hardware"]["interface"],
                           target_period_ms=period, duration_s=duration, runtime_overrides=overrides,
                           kind="zero_soak", full_business=False, schema=1, sync=config["hardware"]["sync"],
                           started_utc=datetime.now(timezone.utc).isoformat(),
                           receive_timeout_us=config["hardware"]["receive_timeout_us"],
                           timeout_exceeds_period=config["hardware"]["receive_timeout_us"] > period * 1000,
                           percentile="nearest_rank", quantized_long_run=self.long,
                           omitted_context_rows=0, missing_intervals=0,
                           cycles=0, tail_cycles=0, wkc_errors=0, sequence_gaps=0, sequence_errors=0,
                           invalid_timestamps=0, missing_roundtrips=0, unknown_output_receipts=0, nonzero_outputs=0,
                           statistics_overflow=0, missed_slots=0, source_drops=0, source_queue_drops=0,
                           native_ring_drops=0, rollover_discarded_samples=0, passed=False)

    def status(self, state):
        for key in ("source_drops", "source_queue_drops", "native_ring_drops", "rollover_discarded_samples",
                    "lost_events", "status_enqueue_drops", "telemetry_sample_drops", "tail_drain_incomplete"):
            self.report[key] = max(self.report.get(key, 0), state.get(key, 0))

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
            self.wkc[str(row["wkc"])] += 1
            bad = not expected or expected != r.get("expected_wkc", expected) or row["wkc"] != expected
            if bad:
                r["wkc_errors"] += 1
            stamp = row.get("host_send_ns")
            if type(stamp) is not int or stamp <= 0:
                r["invalid_timestamps"] += 1
            else:
                if self.last_send is not None and stamp <= self.last_send:
                    r["invalid_timestamps"] += 1
                if self.start_send is None:
                    self.start_send = stamp
                self.last_send = stamp
            if row["interval_ms"] is None and seq > 1:
                r["missing_intervals"] += 1
            compact = {k:row.get(k) for k in ("cycle_seq", "scheduled_seq", "missed_slots", "wkc", "expected_wkc",
                                               "planned_ns", "host_send_ns", "host_return_ns", "health", "cycle_outcome")}
            for k in ("interval_ms", "roundtrip_ms"):
                compact[k] = row[k] if row[k] is not None and math.isfinite(row[k]) else None
            self.recent.append(compact)
            if bad or row["cycle_outcome"] != "ok":
                self.keep_until = seq + 3
                for item in self.recent:
                    self._retain(item)
            elif seq <= self.keep_until:
                self._retain(compact)
            if (compact["interval_ms"] or 0) > self.longest:
                self.longest, self.peak_until = row["interval_ms"], seq + 3
                self.peak = {v["cycle_seq"]:v for v in self.recent}
            elif seq <= self.peak_until:
                self.peak[seq] = compact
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
            if (len(requested) != self.ao_count or len(row["ao"]) != self.ao_count or any(v != 0 for v in requested) or
                    any(v != 0 for v in (receipt.get("safety_requested") or ())) or
                    any(v is not None and v != 0 for v in row["ao"])):
                r["nonzero_outputs"] += 1
            if self.ao_count and (receipt["state"] != "acknowledged" or None in row["ao"]):
                r["unknown_output_receipts"] += 1

    def _retain(self, row):
        seq = row["cycle_seq"]
        if seq > self.last_considered:
            self.last_considered = seq
            if len(self.windows) < 4096:
                self.windows[seq] = row
            else:
                self.report["omitted_context_rows"] += 1

    def finish(self, runtime, log, completed):
        r = self.report
        span = self.last_send - self.start_send if self.start_send is not None else 0
        selected = self.windows | self.peak
        r.update(connection_epoch=self.epoch, last_cycle_seq=self.last_seq, wkc=dict(self.wkc),
                 observed_hz=(r["cycles"]-1) * 1e9 / span if span > 0 else None,
                 samples=[selected[key] for key in sorted(selected)],
                 interval_ms=self.intervals.summary() if self.long else distribution(self.intervals),
                 roundtrip_ms=self.roundtrips.summary() if self.long else distribution(self.roundtrips),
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
        if any(r[k] for k in ("sequence_gaps", "sequence_errors", "invalid_timestamps")):
            r["observed_hz"] = None
        r["passed"] = bool(
            completed and r["cycles"] > r["tail_cycles"] and not runtime.is_alive() and runtime.exitcode == 0
            and not runtime.fatal_error and r["zero_ack"] and record.get("reason") == "requested"
            and set(self.outcomes) == {"ok"} and not any(r[k] for k in (
                "wkc_errors", "sequence_gaps", "sequence_errors", "invalid_timestamps", "source_drops",
                "missing_intervals", "missing_roundtrips", "unknown_output_receipts", "nonzero_outputs",
                "statistics_overflow", "source_queue_drops", "native_ring_drops", "rollover_discarded_samples",
                "tail_drain_incomplete")))
        # 这是锁零预检。即使数值满足图表目标，也不代替独立的完整业务验收。
        stats = r["interval_ms"]
        r["within_1ms_limits"] = (bool(r["passed"] and stats.get("count") and stats["p99"] <= 1.2
                                      and stats["p99_9"] <= 2 and stats["max"] <= 5)
                                  if r["target_period_ms"] == 1 else None)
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


def run_soak(config, duration, folder, overrides, *, runtime_factory=NativeRuntime, trace=False, spin_tail_us=0,
             environment_info=None):
    if type(duration) is not int or not 1 <= duration <= MAX_SECONDS:
        raise ValueError(f"--seconds 必须为 1–{MAX_SECONDS} 的整数")
    if type(spin_tail_us) is not int or not 0 <= spin_tail_us <= 900:
        raise ValueError("忙等尾窗必须是 0–900 µs 的整数")
    if type(trace) is not bool or (trace and duration * 1000 > config["hardware"]["period_ms"] * 120000):
        raise ValueError("ECVT 最多计划 120000 个周期，请缩短试次或关闭追踪")
    run_id = uuid4().hex
    folder = Path(folder).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    log = folder / "zero-soak" / run_id / "backend-shutdown.jsonl"
    observation = Observation(run_id, config, duration, overrides)
    log.parent.mkdir(parents=True, exist_ok=False)
    trace_path = log.with_name("timing.ecvt") if trace else None
    observation.report.update(environment=environment_info, trace_requested=trace, spin_tail_us=spin_tail_us,
                              report_path=str(log.with_name("report.json")))
    options = {}
    if trace or spin_tail_us:
        options["process_factory"] = partial(launch_probe, trace=trace_path, spin_tail_us=spin_tail_us)
    runtime = runtime_factory(run_id, config, shutdown_log=log, **options)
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
        if trace_path and not trace_path.is_file():
            report.update(trace_error="未找到本次 ECVT，不能用于逐阶段分析", passed=False)
        data = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
        # 保留独立试次。根目录的兼容文件只用于快速打开最新结果。
        result = log.with_name("report.json")
        staged = result.with_suffix(".tmp")
        staged.write_text(data, encoding="utf-8")
        staged.replace(result)
        temporary = folder / f".zero-soak-{run_id}.tmp"
        try:
            temporary.write_text(data, encoding="utf-8")
            temporary.replace(folder / "zero-soak.json")
        finally:
            temporary.unlink(missing_ok=True)
    return report


def main():
    parser = argparse.ArgumentParser(description="EtherCAT 原生通信进程零输出长测")
    parser.add_argument("--adapter-guid", required=True, help="所选物理有线网卡的 InterfaceGuid")
    parser.add_argument("--bus-id", required=True, help="已确认拓扑的总线 ID")
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--period-ms", type=int, default=PERIOD_MS, help="1–50 ms，仅本次使用")
    parser.add_argument("--receive-timeout-us", type=int, help="100–20000 μs，默认沿用已保存值")
    parser.add_argument("--trace", action="store_true", help="记录 ECVT v2，计划周期数最多 120000")
    parser.add_argument("--spin-tail-us", type=int, default=0, help="0–900，使用忙等会增加 CPU 占用")
    args = parser.parse_args()
    if not 1 <= args.seconds <= MAX_SECONDS:
        parser.error(f"--seconds 必须为 1–{MAX_SECONDS} 的整数")
    try:
        adapter = {}
        config, overrides = prepare_configuration(Settings(), args.bus_id, args.adapter_guid, adapter=adapter,
                                                  period_ms=args.period_ms, receive_timeout_us=args.receive_timeout_us)
        if config["hardware"]["receive_timeout_us"] > args.period_ms * 1000:
            print("注意：收包等待上限大于一个目标周期，超时可能造成调度漏期。", flush=True)
        report = run_soak(config, args.seconds, data_root() / "logs", overrides,
                          trace=args.trace, spin_tail_us=args.spin_tail_us, environment_info=environment(adapter))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(str(exc))
    print(json.dumps({k: v for k, v in report.items() if k not in ("mapping", "samples")}, ensure_ascii=False), flush=True)
    if not report["passed"] or report["within_1ms_limits"] is False:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
