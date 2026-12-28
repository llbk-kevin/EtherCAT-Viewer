"""同单位展示两次试验。保留未知项和不同条件，避免用较小的错误总数推断性能更好。"""
import math

from .evidence import verify_probe


def snapshot(row):
    kind = row["kind"]
    if row.get("schema") != 1 or kind not in ("locked_probe", "zero_soak", "business_load"):
        raise ValueError("仅支持锁零探针、零输出长测或联合负载报告 v1")
    if kind == "locked_probe":
        verify_probe(row)
        trace = row["trace"]
        metrics, env, hardware = trace["metrics"], row, row["hardware"]
        timing = dict(target_period_ms=hardware["period_ms"], receive_timeout_us=hardware["receive_timeout_us"],
                      sync=hardware["sync"], spin_tail_us=trace["spin_tail_us"], trace_requested=True)
        cycles, wkc, expected = trace["pdo_count"], trace["bad_wkc"], trace["expected_wkc"]
        zero = row["exit"]["zero_acknowledged"]
    else:
        metrics, env = row, row.get("environment") or {}
        timing = {key: row.get(key) for key in ("target_period_ms", "receive_timeout_us", "sync",
                                                "spin_tail_us", "trace_requested")}
        cycles, wkc, expected = row["cycles"], row["wkc_errors"], row["expected_wkc"]
        zero = row.get("zero_ack")
    if (type(cycles) is not int or type(wkc) is not int or not 0 <= wkc <= cycles or cycles < 2 or
            type(expected) is not int or expected <= 0 or row["full_business"] != (kind == "business_load")):
        raise ValueError("无法比较空试次、错误的负载类型或无效的 WKC 计数")
    adapter = env.get("adapter") or {}
    properties = dict(timing, full_business=row["full_business"], expected_wkc=expected,
                      guid=adapter.get("guid"), adapter=adapter.get("description"),
                      driver_version=adapter.get("driver_version"), speed=adapter.get("speed"),
                      native_sha256=env.get("executable_sha256"), source_head=env.get("source_head"),
                      source_changed=env.get("tracked_changes", row.get("source_changed")),
                      software=env.get("version"), os=env.get("os"), protocol=row.get("workload"),
                      devices=[[d.get("product"), d.get("revision")] for d in row.get("devices", [])] or None)
    values = dict(cycles=cycles, observed_hz=row.get("observed_hz"), wkc_errors=wkc, wkc_error_pct=wkc*100/cycles,
                  missed_slots=row.get("missed_slots"), source_drops=row.get("source_drops"),
                  sequence_gaps=row.get("sequence_gaps"))
    for name in ("interval_ms", "roundtrip_ms", "lateness_ms", "receive_call_ms"):
        for field in ("count", "p50", "p95", "p99", "p99_9", "max"):
            values[f"{name}.{field}"] = metrics.get(name, {}).get(field)
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in values.values() if v is not None):
        raise ValueError("对照数值必须有限")
    return dict(kind=kind, conditions=properties, metrics=values, zero_ack=zero, passed=row.get("passed"))


def compare(before, after):
    a, b = snapshot(before), snapshot(after)
    x, y = a["conditions"], b["conditions"]
    changes = [k for k in x if x[k] != y[k]]
    unknowns = [k for k in x if (x[k] is None or y[k] is None) and
                (k != "protocol" or x["full_business"] or y["full_business"])]
    delta = {k: None if v is None or b["metrics"][k] is None else b["metrics"][k]-v
             for k, v in a["metrics"].items()}
    return dict(before=a, after=b, after_minus_before=delta, changed=changes, unknown=unknowns,
                note="差值为后减前，异常率差以百分点计。空值表示缺少数据。请结合负载、时长与软硬件条件解释差异。")
