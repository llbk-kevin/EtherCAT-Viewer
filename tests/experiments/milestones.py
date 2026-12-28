"""仓库内里程碑验收集。只读六份精选材料，不扫描本机日志目录。"""
from collections import Counter
from pathlib import Path

from .evidence import read_record, _require, verify_probe


ROOT = Path(__file__).resolve().parents[2] / "docs/experiments"


def verify(root=ROOT):
    def load(name):
        record = read_record(root / (name + ".json"))
        _require(record.get("schema") == 1, f"{name} 格式不受支持")
        return record

    probes = [load(f"通信性能对照/零输出-{stamp}") for stamp in ("160014", "161227")]
    _require(probes[0]["executable_sha256"] == probes[1]["executable_sha256"], "对照内核不一致")
    _require(probes[0]["adapter"]["guid"] != probes[1]["adapter"]["guid"] and
             all(p["adapter"]["driver_version"] == "10.67.20.113" and p["hardware"]["period_ms"] == 1
                 and p["trace"]["expected_wkc"] == 10 and len(p["devices"]) == 8 for p in probes),
             "硬件、驱动或周期条件失配")
    summaries = [verify_probe(probe) for probe in probes]
    _require([(s["cycles"], s["anomalies"], s["retained"]) for s in summaries] ==
             [(60052, 43, 187), (30059, 5, 42)], "实测周期或故障窗口数量变化")
    for probe in probes:
        _require(probe["trace"]["soem"]["rx_timeout"] == len(probe["anomaly_cycles"])
                 and probe["exit"]["zero_acknowledged"] is True, "接收超时或零目标回执失配")

    multi = load("通信性能对照/双耦合器-2026-12-01")
    _require(multi["windows"]["samples"] == 17021 and multi["csv_window"]["samples"] == 16433,
             "三分钟报告和 CSV 覆盖范围不同")
    tail = multi["csv_window"]["tail"]
    _require([s["seq"] for s in tail] == list(range(25286, 25299))
             and all(r["wkc"] == 8 and r["expected_wkc"] == 10 and not r["ao_valid"] for r in tail[-10:]),
             "连续 WKC 8/10 片段或输出有效性失配")
    temps = [s for s in multi["typed"] if s["kind"] == "temperature"]
    _require(len(temps) == 2 and all(not s["valid"] and s["value"] is None for s in temps),
             "无效温度不能显示成有效零值")

    trials = load("中瑞协议桥接/2026-11-23")["trials"]
    for name in ("soak", "soak-exe"):
        for stream in trials[name]["streams"].values():
            _require(stream["bytes"] == stream["frames"] * 1460 and not stream["frame_gaps"],
                     "原版采集帧长度或帧连续性不符")
    for name in ("extended", "native-lan"):
        blocks = trials[name]["blocks"]
        for row in blocks:
            _require(row["sample_count"] == row["held_count"] + 1
                     and (row["sampling"] != "native" or row["held_count"] == 0),
                     "真实 PDO 样本与兼容保持点数不符")
    _require(trials["bipolar"]["physical_zero_after_disconnect"] == [0]*4, "双极性断开目标失配")

    cases = load("故障保护/2026-12-03")["cases"]
    events = Counter(row["category"] for case in cases for stage in ("fault", "restart")
                     for row in case.get(stage, {}).get("events", []))
    _require(events == {"control": 12, "connection": 9}, "控制或连接事件不完整")
    _require([trial["passed"] for trial in cases] == [True, False, True, False, True] and
             all(c["fault"]["shutdown"]["zero_acknowledged"] for c in cases), "保护结果失配")
    _require(cases[1]["fault"]["passed"] and not cases[1]["restart"]["shutdown"]["was_online"]
             and cases[1]["restart"]["shutdown"]["zero_acknowledged"] is None, "重启失败误记为在线清零")
    _require(not cases[-2]["fault"]["reader"]["closed"] and cases[-1]["fault"]["reader"]["closed"]
             and bool(cases[-1]["fault"]["reader"]["healthy_cycles_after_close"]),
             "慢客户端初试和复试的观察范围不同")

    benchmark = load("通信性能对照/管理服务-2026-12-27")
    for name in benchmark["order"]:
        trial = benchmark["measurements"][name]
        _require(len(trial["pages"]) == 6 and all(not p["omitted_samples"] for p in trial["pages"])
                 and all(h["breaks"] == 1 and len(h["pinned"]) == 4 for h in trial["history"]),
                 "管理服务历史异常锚点或遗漏数不符")
    return dict(probes=summaries, fault_cases=len(cases), events=dict(events), bridge_trials=len(trials),
                benchmark_runs=len(benchmark["order"]))
