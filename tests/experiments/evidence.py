"""将一次已结束的锁零探针变成可审阅证据。只处理本地文件，不访问现场。"""
import hashlib
import json
from pathlib import Path
from uuid import UUID

from .trace import analyze


def sha256(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read_record(file):
    file = Path(file)
    if file.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("单份 JSON 摘要不得超过 32 MiB")
    record = json.loads(file.read_text(encoding="utf-8-sig"))
    _require(isinstance(record, dict), "实验报告须为 JSON 对象")
    return record


def _fields(row, *names):
    return {name: row[name] for name in names}


def windows(centres, total):
    return sorted({i for c in centres for i in range(max(1, c - 3), min(total, c + 3) + 1)})


def extract(folder, inventory=None):
    """读取历史 N1 的逐周期 JSONL 和 ECVT。拒绝混用、缺行或不完整的试次。"""
    folder = Path(folder)
    traces = list(folder.glob("*.ecvt"))
    _require(len(traces) == 1, "每个目录应有一个 ECVT 文件")
    inputs = {key: folder / file for key, file in (
        ("report", "report.json"), ("samples", "samples.jsonl"), ("build", "build.manifest.json"),
        ("shutdown", "backend-shutdown.jsonl"), ("trace", traces[0].name))}
    report = read_record(inputs["report"])
    build = read_record(inputs["build"])
    adapter = _fields(report["adapter"], "name", "description", "speed", "guid")
    if inventory is not None:
        inputs["inventory"] = Path(inventory)
        inv = read_record(inputs["inventory"])
        props = inv["raw_class_values"]
        _require(UUID(inv["guid"]) == UUID(adapter["guid"]) == UUID(props["NetCfgInstanceId"]["value"]),
                 "驱动清单与试次所用网卡 GUID 不一致")
        adapter.update(driver_version=props["DriverVersion"]["value"],
                       driver_section=props["InfSection"]["value"], device=props["MatchingDeviceId"]["value"],
                       inventory_utc=inv["captured_utc"])
    _require(report["stage"] == "zero-native-preflight" and report["full_business"] is False,
             "只接受专用的锁零探针记录")
    hardware = report["config"]["hardware"]
    count = len(report["reconciled_topology"]["channels"]["ao"])
    expected = report["status_before_disconnect"]["expected_wkc"]
    with inputs["shutdown"].open(encoding="utf-8") as stream:
        records = (json.loads(line) for line in stream if line.strip())
        shutdown, = (record for record in records if record.get("event") == "native_cleanup")
    # 完整核对原始周期，导出时仅保留固定的时间和状态字段。
    rows = []
    anomalies = []
    with inputs["samples"].open("rb") as samples:
        def check_cycle(epoch, seq, send, receive, wkc):
            line = samples.readline(1024 * 1024)
            _require(line and len(line) < 1024 * 1024, "缺少源记录或单行过长")
            row = json.loads(line.decode("utf-8"))
            _require(seq == len(rows) + 1 and epoch == shutdown["connection_epoch"] and
                     row["identity"] == _fields(shutdown, "run_id", "bus_id", "connection_epoch") | {"cycle_seq": seq},
                     f"第 {seq} 周期身份不匹配")
            _require((send, receive, wkc, expected) ==
                     (row["send_ns"], row["receive_ns"], row["wkc"], row["expected_wkc"]),
                     f"第 {seq} 周期的时间或 WKC 不匹配")
            _require(len(row["ao"]) == count and all(a["requested"] == 0 for a in row["ao"]),
                     f"第 {seq} 周期含非零 AO 目标或通道缺失")
            _require(row["interval_ns"] == (send - rows[-1]["send_ns"] if rows else 0),
                     f"第 {seq} 周期间隔与发送时刻不符")
            if expected != wkc:
                anomalies.append(seq)
            rows.append(dict(cycle_seq=seq, **_fields(
                row, "scheduled_seq", "missed_slots", "planned_ns", "send_ns", "receive_ns",
                "interval_ns", "wkc", "expected_wkc", "health", "error", "output", "last_ack_seq",
                "parsing_ns", "management_ns", "command_ns")))
        trace = analyze(traces[0], expected, check_cycle=check_cycle)
        _require(not samples.read(1), "源记录比 ECVT 多")
    _require(len(rows) == report["sample_count"] == shutdown["cycle_seq"] and len(rows) >= 2,
             "源样本数量与报告不一致")
    _require(trace["bad_wkc"] == report["wkc_anomalies"] and trace["run_id"] == shutdown["run_id"]
             and trace["bus_id"] == shutdown["bus_id"] and not any(
                 trace[k] for k in ("sequence_breaks", "dropped_steps", "invalid_timings", "unknown_wkc")),
             "探针报告或 ECVT 不完整")
    origin = rows[0]["send_ns"]
    span = rows[-1]["send_ns"] - origin
    centres = anomalies + [trace["longest_interval"]["cycle_seq"]]
    selected = []
    for i in windows(centres, len(rows)):
        row = rows[i - 1]
        for key in ("planned_ns", "send_ns", "receive_ns"):
            row[key] -= origin
        selected.append(row)
    return dict(schema=1, kind="locked_probe", full_business=False, started=report["start"],
                source_head=build["source_head"], source_changed=bool(build["source_changed_while_building"]),
                hashes={key: sha256(value) for key, value in inputs.items()},
                probe_sha256=report["probe_sha256"], executable_sha256=report["executable_sha256"],
                hardware=_fields(hardware, "sync", "period_ms", "receive_timeout_us"),
                adapter=adapter,
                priority=report["owner_priority"]["actual"], ao_count=count,
                devices=[_fields(row, "name", "product", "revision", "position") for row in report["discovery"]],
                source_drops=report["source_drops"], missed_slots=rows[-1]["missed_slots"],
                exit=_fields(shutdown, "reason", "zero_acknowledged", "lost_events", "status_enqueue_drops"),
                span_ns=span, observed_hz=(len(rows)-1) * 1e9 / span, trace=trace,
                anomaly_cycles=anomalies, origin_send_ns=origin, samples=selected)


def verify_probe(probe):
    """验证片段与全量摘要的一致性。百分位数只能由全量原件复算。"""
    _require(probe["schema"] == 1 and probe["kind"] == "locked_probe" and probe["full_business"] is False,
             "无效的探针证据类型")
    trace = probe["trace"]
    n = trace["pdo_count"]
    _require(2 <= n <= 131072 and trace["metrics"]["interval_ms"]["count"] == n - 1 and
             probe["hashes"]["trace"] == trace["sha256"] and probe["span_ns"] > 0 and
             abs(probe["observed_hz"] - (n-1)*1e9/probe["span_ns"]) < 1e-6, "时基或摘要失配")
    longest = trace["longest_interval"]["cycle_seq"]
    _require(trace["expected_wkc"] > 0 and 1 < longest <= n and
             all(type(i) is int and 1 <= i <= n for i in probe["anomaly_cycles"]),
             "预期 WKC 或异常序号不合法")
    required = windows(probe["anomaly_cycles"] + [longest], n)
    samples = probe["samples"]
    _require([r["cycle_seq"] for r in samples] == required, "异常片段缺行或乱序")
    bad = [r["cycle_seq"] for r in samples if r["wkc"] != trace["expected_wkc"]]
    _require(bad == probe["anomaly_cycles"] and len(bad) == trace["bad_wkc"] and
             sum(trace["wkc"].values()) == n and n - trace["wkc"].get(str(trace["expected_wkc"]), 0) == len(bad),
             "异常统计失配")
    previous = None
    for row in samples:
        _require(row["expected_wkc"] == trace["expected_wkc"] and row["receive_ns"] >= row["send_ns"],
                 "错误的 WKC 期望值或收发时间")
        if previous and row["cycle_seq"] == previous["cycle_seq"] + 1:
            _require(row["interval_ns"] == row["send_ns"] - previous["send_ns"], "相邻片段间隔失配")
        if row["cycle_seq"] == longest:
            _require(row["interval_ns"] / 1e6 == trace["longest_interval"]["ms"] ==
                     trace["metrics"]["interval_ms"]["max"], "最长间隔不一致")
        previous = row
    return dict(cycles=n, anomalies=len(bad), retained=len(samples), longest=longest)


def extract_current(path):
    """从新试次产生待审摘录，省略绝对路径、完整配置、运行日志和任意异常文本。"""
    path = Path(path)
    report = read_record(path)
    _require(report["schema"] == 1 and report["kind"] in ("zero_soak", "business_load"),
             "只支持本项目的零输出或联合负载报告")
    required = ("schema", "kind", "full_business", "target_period_ms", "receive_timeout_us", "started_utc",
                "duration_s", "run_id", "bus_id", "connection_epoch", "cycles", "observed_hz", "expected_wkc",
                "wkc", "wkc_errors", "sequence_gaps", "source_drops", "missed_slots", "interval_ms",
                "roundtrip_ms", "nonzero_outputs", "unknown_output_receipts", "zero_ack", "passed")
    selected = _fields(report, *required)
    selected["report_sha256"] = sha256(path)
    environment = report["environment"]
    selected["environment"] = _fields(environment, "os", "python", "version", "source_head", "tracked_changes",
                                       "executable_sha256", "atomic_sha256")
    selected["environment"]["adapter"] = _fields(environment["adapter"], "guid", "description", "speed", "driver_version")
    selected["devices"] = [{k: d.get(k) for k in ("name", "product", "revision", "position")}
                           for d in report["devices"]]
    for key in ("sync", "spin_tail_us", "trace_requested", "within_1ms_limits", "cycle_outcomes",
                "elapsed_s", "telemetry_drops", "quantized_long_run", "omitted_context_rows", "exitcode",
                "workload", "workload_complete", "page_pulses", "plots", "viewer_drops", "diagnostics_points",
                "journal_drops", "streams", "lateness_ms", "early_ms", "ipc_ms", "source_complete"):
        if key in report:
            selected[key] = report[key]
    if report["kind"] == "zero_soak":
        selected["samples"] = [_fields(sample, "cycle_seq", "scheduled_seq", "missed_slots", "wkc", "expected_wkc",
                                       "planned_ns", "host_send_ns", "host_return_ns", "health", "cycle_outcome",
                                       "interval_ms", "roundtrip_ms") for sample in report["samples"]]
    return selected
