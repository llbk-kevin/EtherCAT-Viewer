"""在主站退出以后逐行核对同名 CSV 和 JSON。只聚合计时、质量和计数，不导出采集内容。"""
from collections import Counter
import csv
import json
from pathlib import Path

from viewer.soak import LongSeries
from .evidence import read_record


def summarize(path, *, scope=None, recording_id=None, period_ms=None, window=None, outputs=None):
    path = Path(path)
    meta = read_record(path.with_suffix(".json"))
    if meta["state"] != "complete" or meta["tail"] != "complete" or meta["dropped_samples"]:
        raise ValueError("录制未完整结束或有写入缺口")
    identity = tuple(meta[k] for k in ("run_id", "bus_id", "connection_epoch"))
    if ((scope is not None and identity != tuple(scope))
            or (recording_id is not None and meta["recording_id"] != recording_id)):
        raise ValueError("录制与本次实验身份不同")
    if outputs is None:
        outputs = sum(ch["kind"] == "ao" for ch in meta["channels"])
    interval, roundtrip, late, early, ipc = (LongSeries() for _ in range(5))
    values, outcomes = Counter(), Counter()
    count = cycles = gaps = unmapped_time = unknown = nonzero = 0
    first = previous = seq = expected = initial_missed = final_missed = None
    with path.open(encoding="utf-8-sig", newline="") as src:
        for row in csv.DictReader(src):
            count += 1
            keys = ("run_id", "bus_id", "connection_epoch")
            if row["recording_id"] != meta["recording_id"] or tuple(row[k] for k in keys) != identity:
                raise ValueError(f"录制第 {count} 行混入其他运行或连接代次")
            stamp = int(row["host_send_ns"] or 0)
            if not stamp:
                unmapped_time += 1
            elif window and not window[0] <= stamp < window[1]:
                continue
            cycles += 1
            actual = int(row["wkc"]) if row["wkc"] else None
            wanted = int(row["expected_wkc"])
            expected = wanted if expected is None else expected
            period_ms = float(row["target_period_ms"]) if period_ms is None else period_ms
            if (wanted != expected or wanted <= 0 or float(row["target_period_ms"]) != period_ms
                    or not 1 <= period_ms <= 50):
                raise ValueError("录制期间预期 WKC 或目标周期发生变化")
            values[str(actual) if actual is not None else "unknown"] += 1
            outcomes[row["cycle_outcome"]] += 1
            n = int(row["cycle_seq"])
            if seq is not None:
                if n <= seq:
                    raise ValueError("录制序号重复或回退")
                gaps += n-seq-1
                if stamp and previous and n == seq+1:
                    if stamp <= previous:
                        raise ValueError("录制发送时刻回退")
                    interval.append((stamp-previous)/1e6)
            if first is None:
                first = stamp
                initial_missed = int(row["missed_slots"])
            final_missed = int(row["missed_slots"])
            seq, previous = n, stamp
            end = int(row["host_return_ns"] or 0)
            planned = int(row["planned_ns"] or 0)
            if stamp and end >= stamp:
                roundtrip.append((end-stamp)/1e6)
            if stamp and planned:
                (late if stamp >= planned else early).append(abs(stamp-planned)/1e6)
            published, consumed = int(row["published_ns"] or 0), int(row["consumed_ns"] or 0)
            if published and consumed >= published:
                ipc.append((consumed-published)/1e6)
            if outputs:
                receipt = json.loads(row["output_confirmation_json"])
                requested = receipt.get("requested") or []
                unknown += int(receipt["state"] != "acknowledged" or row["ao_valid"] != "True")
                if len(requested) != outputs and receipt["state"] == "acknowledged":
                    raise ValueError("输出目标数量与通道目录不符")
                if (any(requested) or any(receipt.get("safety_requested") or [])
                        or any(float(row[f"ao_v{i}"] or 0) != 0 for i in range(1, outputs+1))):
                    nonzero += 1
    if count != meta["samples"] or cycles < 2:
        raise ValueError("CSV 行数与配套说明不符，或窗口内样本不足")
    duration = (previous-first)/1e9
    complete = (not gaps and not unmapped_time and len(interval) == cycles-1 and len(roundtrip) == cycles
                and len(early)+len(late) == cycles and duration > 0)
    if window:
        # 首尾允许各两个周期的对齐余量。缺少大段数据的 CSV 不能通过长测。
        margin = 2 * period_ms * 1e6
        complete &= first - window[0] <= margin and window[1] - previous <= margin
    return dict(cycles=cycles, csv_rows=count, target_period_ms=period_ms, span_s=duration, expected_wkc=expected,
                observed_hz=(cycles-1)/duration if complete else None, sequence_gaps=gaps, source_complete=complete,
                missing_send_time=unmapped_time, missed_slots=final_missed-initial_missed, wkc=dict(values),
                wkc_errors=cycles-values[str(expected)], cycle_outcomes=dict(outcomes), nonzero_outputs=nonzero,
                unknown_output_receipts=unknown, interval_ms=interval.summary(), roundtrip_ms=roundtrip.summary(),
                lateness_ms=late.summary(), early_ms=early.summary(), ipc_ms=ipc.summary())
