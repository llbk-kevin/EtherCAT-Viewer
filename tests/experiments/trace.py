"""离线解析 ECVT v1/v2。只使用已知的固定布局，不执行输入中的格式串。"""
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import struct

from viewer.soak import distribution


HEADER = struct.Struct("<4sHHII4Q")
BASE = "<32s32s32s21QII4QiiII"
V2 = "4Q10IiHH16i16B"
LAYOUTS = {1: struct.Struct(BASE), 2: struct.Struct(BASE + V2)}
FIELDS = (
    "entry_epoch pdo_epoch end_epoch step_id cycle_seq scheduled_seq period_ns step_enter_ns "
    "schedule_check_ns entry_deadline_ns entry_skipped planned_ns decode_end_ns offer_end_ns "
    "tail_check_ns tail_deadline_ns tail_skipped tail_next_ns step_exit_ns next_wake_ns "
    "wait_checked_ns timer_set_begin_ns timer_set_end_ns wait_return_ns phases reserved "
    "send_begin_ns send_end_ns receive_begin_ns receive_end_ns send_result wkc exchange_phases exchange_reserved"
).split()
SOEM_FIELDS = ["soem_" + name for name in (
    "last_match_qpc last_wait_begin_qpc last_wait_end_qpc max_timeout_elapsed_qpc flags tx_count rx_zero "
    "rx_negative rx_positive rx_wrong_index rx_wrong_ethertype rx_bad_length rx_wrong_cmd rx_pcap_errors "
    "rx_last_negative rx_match rx_timeout").split()]
SOEM_FIELDS.extend(f"soem_tx_{field}_{i}" for field in ("result", "index") for i in range(16))
PHASES = ("step_entered schedule_checked pdo_attempted decode_finished offer_returned offer_published "
          "tail_checked step_returned step_threw wait_checked wait_bypassed timer_set_entered "
          "timer_set_returned timer_set_ok wait_returned wait_ok ordinary_exchange_error step_finished").split()
EXCHANGE = ["send_entered", "send_returned", "receive_entered", "receive_returned"]


def _exact(stream, length):
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("ECVT 文件截断")
    return data


def _header(stream, size):
    magic, version, header_size, width, length, capacity, count, dropped, first = HEADER.unpack(
        _exact(stream, HEADER.size))
    if magic != b"ECVT" or version not in LAYOUTS:
        raise ValueError("不支持的 ECVT 文件或版本")
    layout = LAYOUTS[version]
    if header_size != HEADER.size or width != layout.size or not 0 < length <= 1024 * 1024:
        raise ValueError("ECVT 行宽或元数据长度错误")
    if not 0 <= count <= capacity <= 131072 or not capacity or size != header_size + length + count * width + 4:
        raise ValueError("ECVT 记录数、容量或文件大小错误")
    if (dropped and (count != capacity or first != count + 1)) or (not dropped and first):
        raise ValueError("ECVT 丢步骤标记不一致")
    meta = json.loads(_exact(stream, length).decode("utf-8"))
    fields = FIELDS + (SOEM_FIELDS if version == 2 else [])
    if (not isinstance(meta, dict) or meta.get("row_struct") != layout.format or meta.get("fields") != fields
            or not isinstance(meta.get("phase_bits"), list) or meta["phase_bits"][:len(PHASES)] != PHASES
            or meta.get("exchange_phase_bits") != EXCHANGE or meta.get("clock") != "QPC_ns"
            or not all(isinstance(meta.get(k), str) and meta[k] for k in ("run_id", "bus_id", "initial_epoch"))):
        raise ValueError("ECVT 元数据与固定布局不一致")
    if version == 2:
        soem = meta.get("soem_trace")
        if (not isinstance(soem, dict) or soem.get("format") != "<" + V2
                or soem.get("offset") != 320 or soem.get("size") != 160
                or type(soem.get("qpc_frequency_hz")) is not int or soem["qpc_frequency_hz"] <= 0):
            raise ValueError("SOEM 元数据缺失或计时基准无效")
    return dict(version=version, steps=count, capacity=capacity, dropped_steps=dropped,
                first_dropped_step=first), meta, layout, fields


def _epoch(value, fallback):
    if value == bytes(32):
        return fallback
    if not all(b in b"0123456789abcdefABCDEF" for b in value):
        raise ValueError("ECVT 连接代次编码错误")
    return value.decode("ascii")


def analyze(path, expected_wkc, *, check_cycle=None):
    """按主机发送起点计算间隔。多次连接不拼接，缺失阶段不会伪装成 0 ms。"""
    if type(expected_wkc) is not int or expected_wkc <= 0:
        raise ValueError("请提供本次实际映射的预期 WKC")
    path = Path(path)
    metrics = defaultdict(list)
    wkc, soem = Counter(), Counter()
    previous = None
    longest = None
    with path.open("rb") as src:
        report, meta, layout, fields = _header(src, path.stat().st_size)
        report.update(run_id=meta["run_id"], bus_id=meta["bus_id"], timer=meta.get("timer"),
                      spin_tail_us=meta.get("spin_tail_us", 0), pdo_count=0, expected_wkc=expected_wkc,
                      unknown_wkc=0, bad_wkc=0, sequence_breaks=0, invalid_timings=0,
                      soem_observed=0, soem_max_timeout_ms=None)
        for step in range(1, report["steps"] + 1):
            row = dict(zip(fields, layout.unpack(_exact(src, layout.size)), strict=True))
            if row["step_id"] != step or row["reserved"] or row["exchange_reserved"]:
                raise ValueError(f"ECVT 步骤编号或保留位异常 {step}")
            if not row["phases"] & 4:
                continue
            report["pdo_count"] += 1
            seq = row["cycle_seq"]
            epoch = _epoch(row["pdo_epoch"], meta["initial_epoch"])
            bits = row["exchange_phases"]
            if bits & ~15:
                raise ValueError("ECVT 含未知的收发阶段标记")
            value = row["wkc"] if bits & 8 else None
            if value is None:
                report["unknown_wkc"] += 1
            else:
                wkc[str(value)] += 1
                report["bad_wkc"] += int(value != expected_wkc)
            send, end = row["send_begin_ns"], row["receive_end_ns"]
            if bits & 6 == 6 and row["receive_begin_ns"] < row["send_end_ns"]:
                report["invalid_timings"] += 1
            if check_cycle:
                check_cycle(epoch, seq, send if bits & 1 else None, end if bits & 8 else None, value)
            if previous:
                old_epoch, old_seq, old_send = previous
                if old_epoch != epoch or seq != old_seq + 1:
                    report["sequence_breaks"] += 1
                elif bits & 1 and old_send is not None:
                    if send > old_send:
                        delta = (send - old_send) / 1e6
                        metrics["interval_ms"].append(delta)
                        if longest is None or delta > longest["ms"]:
                            longest = dict(epoch=epoch, cycle_seq=seq, ms=delta)
                    else:
                        report["invalid_timings"] += 1
            previous = (epoch, seq, send if bits & 1 else None)
            for key, mask, left, right in (
                ("send_call_ms", 3, send, row["send_end_ns"]),
                ("receive_call_ms", 12, row["receive_begin_ns"], end),
                ("roundtrip_ms", 9, send, end),
            ):
                if bits & mask == mask:
                    if right >= left:
                        metrics[key].append((right - left) / 1e6)
                    else:
                        report["invalid_timings"] += 1
            if bits & 1 and row["planned_ns"]:
                metrics["lateness_ms"].append((send-row["planned_ns"]) / 1e6)
            if bits & 8 and row["phases"] & 8 and row["decode_end_ns"] >= end:
                metrics["decode_ms"].append((row["decode_end_ns"] - end) / 1e6)
            if report["version"] == 2 and row["soem_flags"] & 1:
                report["soem_observed"] += 1
                for name in SOEM_FIELDS[5:17]:
                    if name != "soem_rx_last_negative":
                        soem[name[5:]] += row[name]
                soem["tx_overflow_cycles"] += bool(row["soem_flags"] & 2)
                soem["submission_errors"] += sum(
                    row[f"soem_tx_result_{i}"] != 0 for i in range(min(16, row["soem_tx_count"])))
                if row["soem_rx_timeout"]:
                    elapsed = row["soem_max_timeout_elapsed_qpc"] * 1000 / meta["soem_trace"]["qpc_frequency_hz"]
                    report["soem_max_timeout_ms"] = max(report["soem_max_timeout_ms"] or 0, elapsed)
        if src.read(4) != b"DONE" or src.read(1):
            raise ValueError("ECVT 缺少 DONE 结束标记或解析期间长度变化")
        src.seek(0)
        report["sha256"] = hashlib.file_digest(src, "sha256").hexdigest()
    report.update(wkc=dict(wkc), longest_interval=longest, soem=dict(soem),
                  metrics={name: distribution(values) for name, values in metrics.items()})
    return report
