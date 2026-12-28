"""使用真实资料和独立构造的两种 ECVT 字节流。不会创建 EtherCAT 主站。"""
from copy import deepcopy
import json

import pytest

from experiments import evidence, milestones, trace
from experiments.__main__ import main
from benchmark_offline import comparable_length


def ecvt(tmp_path, version, *, dropped=False, altered=None):
    layout = trace.LAYOUTS[version]
    metadata = dict(row_struct=layout.format, fields=trace.FIELDS, clock="QPC_ns", phase_bits=trace.PHASES,
                    exchange_phase_bits=trace.EXCHANGE, initial_epoch="a"*32, run_id="run", bus_id="A")
    if version == 2:
        metadata.update(fields=trace.FIELDS + trace.SOEM_FIELDS,
                        soem_trace=dict(qpc_frequency_hz=10_000_000, offset=320, size=160, format="<"+trace.V2))
    names = metadata["fields"]
    data = bytearray()
    for i, (epoch, n, wkc, bits) in enumerate([("", 1, 10, 15), ("", 2, -1, 15),
                                               ("b"*32, 1, 10, 15), ("b"*32, 2, 0, 1)], 1):
        now = 1000000 * i if i < 3 else 20000000 + 1000000 * i
        row = dict.fromkeys(names, 0)
        row.update(entry_epoch=b"", pdo_epoch=epoch.encode(), end_epoch=b"", step_id=i,
                   cycle_seq=n, phases=4, exchange_phases=bits, send_begin_ns=now, send_end_ns=now+2,
                   receive_begin_ns=now+3, receive_end_ns=now+10000, wkc=wkc,
                   soem_flags=1 if i < 4 else 0, soem_tx_count=1, soem_rx_timeout=int(i == 2),
                   soem_max_timeout_elapsed_qpc=2500)
        if altered == "step" and i == 2:
            row["step_id"] = 8
        data.extend(layout.pack(*(row[k] for k in names)))
    if altered == "fields":
        metadata["fields"] = list(reversed(names))
    if altered == "clock":
        metadata["soem_trace"]["qpc_frequency_hz"] = 0
    encoded = json.dumps(metadata).encode()
    header = trace.HEADER.pack(b"ECVT", version, 48, layout.size, len(encoded), 4, 4,
                               int(dropped), 5 if dropped else 0)
    path = tmp_path / "中文 路径.ecvt"
    path.write_bytes(header + encoded + data + b"DONE")
    return path


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("dropped", [False, True])
def test_trace_respects_connection_boundary_phase_masks_and_drop_marker(tmp_path, version, dropped):
    result = trace.analyze(ecvt(tmp_path, version, dropped=dropped), 10)
    assert result["metrics"]["interval_ms"]["max"] == 1.0
    assert result["metrics"]["interval_ms"]["count"] == 2
    assert result["metrics"]["roundtrip_ms"]["count"] == 3
    assert result["bad_wkc"] == 1 and result["unknown_wkc"] == 1
    assert result["sequence_breaks"] == 1 and result["dropped_steps"] == int(dropped)
    assert result["soem_observed"] == (3 if version == 2 else 0)
    assert result["soem_max_timeout_ms"] == (.25 if version == 2 else None)


@pytest.mark.parametrize("damage", ["step", "fields", "clock", "short", "tail", "header", "extra", "version"])
def test_incomplete_trace_never_looks_complete(tmp_path, damage):
    path = ecvt(tmp_path, 2, altered=damage)
    good = path.read_bytes()
    path.write_bytes({"short": good[:-50], "tail": good[:-4]+b"FAIL", "header": good[:12],
                      "extra": good+b"!", "version": good[:4]+b"\x03"+good[5:]}.get(damage, good))
    with pytest.raises(ValueError):
        trace.analyze(path, 10)


def test_repository_milestones_are_consistent():
    report = milestones.verify()
    assert sum(probe["anomalies"] for probe in report["probes"]) == 48
    assert sum(probe["retained"] for probe in report["probes"]) == 229
    assert report["fault_cases"] == 5 and report["bridge_trials"] == 6
    assert report["events"] == {"control": 12, "connection": 9}


def test_edited_gap_or_timing_is_not_accepted():
    probe = json.loads(next(milestones.ROOT.rglob("*160014.json")).read_text(encoding="utf-8"))
    for edit in (lambda p: p["samples"].pop(), lambda p: p["samples"][1].update(interval_ns=0),
                 lambda p: p.update(observed_hz=1000), lambda p: p.update(anomaly_cycles=[])):
        bad = deepcopy(probe)
        edit(bad)
        with pytest.raises(ValueError):
            evidence.verify_probe(bad)


def test_offline_cli_compares_rates_hardware_and_missing_values(tmp_path):
    files = sorted(milestones.ROOT.rglob("零输出-*.json"))
    output = tmp_path / "对照结果.json"
    command = ["compare", *map(str, files), "--output", str(output)]
    assert main(command) == 0
    data = evidence.read_record(output)
    assert {"adapter", "guid", "source_head"} <= set(data["changed"])
    assert "driver_version" not in data["changed"] + data["unknown"]
    assert data["after_minus_before"]["observed_hz"] == pytest.approx(-497.763, abs=.01)
    assert data["after_minus_before"]["wkc_errors"] == -38
    assert data["after_minus_before"]["missed_slots"] == 29928
    assert data["after_minus_before"]["sequence_gaps"] is None
    before = output.read_bytes()
    assert main(command) == 2 and output.read_bytes() == before


def test_offline_extract_omits_local_paths_and_unrequested_values(tmp_path):
    row = dict(schema=1, kind="zero_soak", full_business=False, target_period_ms=1, receive_timeout_us=750,
               started_utc="start", duration_s=1, run_id="r", bus_id="b", connection_epoch="e", cycles=4,
               observed_hz=999., expected_wkc=10, wkc={"10":4}, wkc_errors=0, sequence_gaps=0, missed_slots=0,
               source_drops=0, interval_ms={"count":3}, roundtrip_ms={"count":4}, nonzero_outputs=0,
               unknown_output_receipts=0, zero_ack=True, passed=True, samples=[], shutdown_log="private",
               devices=[dict(name="EK1100", serial="private")], settings={"admin":"private"},
               environment=dict(version="test", source_head=None, os="os", python="py", tracked_changes=False,
                                other="private", executable_sha256="hash", atomic_sha256="hash",
                                adapter=dict(guid="A", description="NIC", speed="100 Mbps", driver_version="1")))
    source = tmp_path / "report.json"
    output = tmp_path / "selected.json"
    source.write_text(json.dumps(row), encoding="utf-8")
    assert main(["extract", str(source), "--output", str(output)]) == 0
    selected = evidence.read_record(output)
    assert selected["report_sha256"] == evidence.sha256(source)
    assert "private" not in str(selected)
    assert main(["compare", str(source), str(output)]) == 0


def test_trace_cli_accepts_no_format_supplied_by_user(tmp_path):
    file = ecvt(tmp_path, 2)
    output = tmp_path/"report.json"
    assert main(["trace", str(file), "--expected-wkc", "0", "--output", str(output)]) == 2
    assert not output.exists()
    assert main(["trace", str(file), "--expected-wkc", "10", "--output", str(output)]) == 0
    assert evidence.read_record(output)["unknown_wkc"] == 1


@pytest.mark.parametrize("stamp", [100_001, 10**13, 10**14, 10**14-1, 10**16])
def test_normalized_frame_length_matches_wire_after_changing_only_clock_width(stamp):
    from viewer.bridge.protocol import data_frame
    fixed = dict(sequence=52, logical_interval_ns=10_000_000.0, unit="°C")
    def meta(start):
        return dict(fixed, host_send_ns=start, host_return_ns=start+1000, logical_start_ns=start)
    model = meta(stamp)
    before = data_frame(model, bytes(2))
    assert comparable_length(len(before), model) == len(data_frame(meta(10**13), bytes(2)))
    assert data_frame(model, bytes(2)) == before
    with pytest.raises(ValueError):
        comparable_length(len(before), dict(model, host_return_ns=None))
