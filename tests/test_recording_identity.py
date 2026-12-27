"""隔离原生进程，验证录制文件、末批完整性和按总线下载。"""
import asyncio
import csv
import json
import time
from copy import deepcopy
from pathlib import Path
from queue import Queue
from threading import Event
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException, Request

from viewer import recording, server
from viewer.settings import bus_defaults


@pytest.fixture
def buses(tmp_path, monkeypatch):
    def start_worker(service):
        bus_id = service.settings.data["id"]
        service.worker = SimpleNamespace(current_scope=("run", bus_id, "epoch"), is_alive=lambda: True)
        service.events, service.results, service.telemetry = Queue(), Queue(), Queue()

    monkeypatch.setattr(server.Service, "start_worker", start_worker)
    monkeypatch.setattr(server, "data_root", lambda: tmp_path)
    runtimes = {}
    for bus_id in ("east", "west"):
        config = bus_defaults(bus_id)
        config["revision"] = 17
        channels = dict(ai=[dict(id=f"{bus_id}-ai", name="回环电压")],
                        ao=[dict(id=f"{bus_id}-ao", name="测试输出")], typed=[])
        config["topology"]["channels"] = deepcopy(channels)
        config["channels"][f"{bus_id}-ai"] = dict(calibration=dict(enabled=True, gain=1.25, offset=0.0))
        service = server.Service(SimpleNamespace(data=config), SimpleNamespace(log=lambda *a, **kw: None))
        service.status.update(run_id="run", bus_id=bus_id, connection_epoch="epoch", session=1,
                              connection="OP", devices=[], zero="unknown", channels=channels,
                              ao=[0.0], period_ms=1, wkc=3, expected_wkc=3)
        runtimes[bus_id] = service
    try:
        yield runtimes
    finally:
        for service in runtimes.values():
            if service.csv_writer:
                assert service.csv_writer.close(2)


def publish(service, seq, tail=None):
    run_id, bus_id, epoch = service.worker.current_scope
    cycle = dict(run_id=run_id, bus_id=bus_id, connection_epoch=epoch, cycle_seq=seq)
    sample = dict(cycle, seq=seq, time_ns=time.perf_counter_ns(), session=1, mode="LIVE",
                  wkc=3, expected_wkc=3, raw=[123], ai=[0.04], valid=[True], flags=[{}],
                  engineering=[0.04], ao=[0.0], ao_engineering=[0.0], ao_valid=True, typed=[],
                  period_ms=1, interval_ms=1, roundtrip_ms=0.2, cycle_outcome="ok",
                  output_confirmation=dict(state="acknowledged", requested=[0.0]),
                  ordinary_output_confirmation=dict(state="acknowledged", requested=[0.0]),
                  safety_receipt=None)
    packet = dict(status=dict(service.status), samples=[sample])
    if tail is not None:
        sample.update(cycle_outcome="no_frame", wkc=None, raw=[None], ai=[None], valid=[False],
                      flags=[None], engineering=[None], ao=[None], ao_engineering=[None], ao_valid=False,
                      output_confirmation=dict(state="unknown"),
                      ordinary_output_confirmation=dict(state="unknown", requested=[0.5]),
                      safety_receipt=dict(state="acknowledged", requested=[0.0], cycle=cycle, wkc=3))
        packet["status"]["connection"] = "DISCONNECTED"
        packet["retired_scope_drained"] = tail
    service.telemetry.put(packet)
    service.consume_worker_updates()
    return sample


def download(buses, bus_id, recording_id=None, fmt="csv"):
    query = dict(bus_id=bus_id, format=fmt)
    if recording_id is not None:
        query["recording_id"] = recording_id
    manager = SimpleNamespace(runtime=buses.__getitem__)
    app = SimpleNamespace(state=SimpleNamespace(service=manager))
    request = Request(dict(type="http", app=app, method="GET", headers=[],
                           query_string=urlencode(query).encode("ascii")))
    return asyncio.run(server.recording(request))


def assert_unavailable(buses, bus_id, recording_id=None):
    for fmt in ("csv", "metadata"):
        with pytest.raises(HTTPException) as error:
            download(buses, bus_id, recording_id, fmt)
        assert 400 <= error.value.status_code < 500


def finish(service, seq):
    service.record_start()
    path = service.recording
    publish(service, seq)
    service.record_stop()
    assert service.csv_writer.finished.wait(2)
    assert service.recording_status() == "complete"
    return service.recording_id, path


@pytest.mark.parametrize("tail", ["complete", "missing", "unknown"])
def test_recording_preserves_start_snapshot_receipts_and_tail(buses, tail):
    service = buses["east"]
    assert service.recording_status() == "idle"
    assert_unavailable(buses, "east")
    service.record_start()
    ident, path = service.recording_id, service.recording
    assert isinstance(ident, str) and ident
    assert isinstance(path, Path) and path.suffix == ".csv"
    service.settings.data["revision"] += 1
    service.settings.data["channels"]["east-ai"]["calibration"]["gain"] = 2.5
    service.status["channels"]["ai"][0]["name"] = "更名后"
    publish(service, 40)
    last = publish(service, 41, tail)
    assert service.recording is None and service.csv_writer.finished.wait(2)
    assert service.recording_status() == "complete"
    assert service.record_tail == tail
    metadata_path = path.with_suffix(".json")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8-sig"))
    assert metadata["recording_id"] == ident and metadata["bus_id"] == "east"
    assert metadata["filename"] == path.name and metadata["revision"] == 17
    assert metadata["state"] == "complete" and metadata["tail"] == tail
    assert metadata["samples"] == 2 and metadata["dropped_samples"] == 0
    channels = {row["id"]: row for row in metadata["channels"]}
    assert channels["east-ai"]["name"] == "回环电压"
    assert channels["east-ai"]["calibration"]["gain"] == 1.25
    assert channels["east-ai"]["column"] == "ai_v1" and channels["east-ao"]["column"] == "ao_v1"
    assert Path(download(buses, "east", ident, "metadata").path) == metadata_path
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        assert reader.fieldnames[-4:] == ["cycle_outcome", "ordinary_output_confirmation_json",
                                         "safety_receipt_json", "recording_id"]
        rows = list(reader)
    assert [(r["bus_id"], r["seq"], r["recording_id"]) for r in rows] == [
        ("east", "40", ident), ("east", "41", ident)]
    assert rows[0]["cycle_outcome"] == "ok" and json.loads(rows[0]["safety_receipt_json"]) is None
    assert rows[-1]["cycle_outcome"] == last["cycle_outcome"] and rows[-1]["ai_v1"] == ""
    for field in ("output_confirmation", "ordinary_output_confirmation", "safety_receipt"):
        assert json.loads(rows[-1][f"{field}_json"]) == last[field]


def test_download_selects_exact_recording_within_requested_bus(buses):
    old_id, old_path = finish(buses["east"], 1)
    other_id, other_path = finish(buses["west"], 2)
    new_id, new_path = finish(buses["east"], 3)
    assert len({old_id, other_id, new_id}) == 3
    assert len({old_path, other_path, new_path}) == 3
    for fmt, suffix in (("csv", ".csv"), ("metadata", ".json")):
        assert Path(download(buses, "east", None, fmt).path) == new_path.with_suffix(suffix)
        assert Path(download(buses, "east", new_id, fmt).path) == new_path.with_suffix(suffix)
        assert Path(download(buses, "west", other_id, fmt).path) == other_path.with_suffix(suffix)
    for invalid in (other_id, "unknown", old_path.name, str(old_path), "../recordings/" + old_path.name):
        assert_unavailable(buses, "east", invalid)
    assert_unavailable(buses, "west", new_id)


@pytest.mark.parametrize("fail", [False, True])
def test_new_recording_never_implicitly_returns_previous_file_during_flush_or_failure(buses, monkeypatch, fail):
    service = buses["east"]
    old_id, old_path = finish(service, 1)
    started, release = Event(), Event()
    format_rows = recording.csv_rows

    def slow_rows(*args, **kwargs):
        started.set()
        assert release.wait(5)
        if fail:
            raise OSError("模拟 CSV 写入失败")
        return format_rows(*args, **kwargs)

    monkeypatch.setattr(recording, "csv_rows", slow_rows)
    service.record_start()
    ident, path = service.recording_id, service.recording
    try:
        publish(service, 2)
        assert started.wait(2)
        assert service.recording_status() == "recording"
        assert_unavailable(buses, "east")
        assert_unavailable(buses, "east", ident)
        assert Path(download(buses, "east", old_id, "metadata").path) == old_path.with_suffix(".json")
        publish(service, 3)
        service.record_stop()
        assert service.recording_status() == "flushing"
        assert_unavailable(buses, "east")
        assert_unavailable(buses, "east", ident)
        assert Path(download(buses, "east", old_id).path) == old_path
        with pytest.raises(ValueError):
            service.record_start()
    finally:
        release.set()
    assert service.csv_writer.finished.wait(2)
    if fail:
        assert service.recording_status() == "failed"
        assert_unavailable(buses, "east")
        assert_unavailable(buses, "east", ident)
        assert Path(download(buses, "east", old_id).path) == old_path
        metadata = json.loads(path.with_suffix(".json").read_text(encoding="utf-8-sig"))
        assert metadata["recording_id"] == ident and metadata["state"] == "failed"
        assert metadata["tail"] == "unknown" and metadata["dropped_samples"] == 2
        assert metadata["error"] and service.record_error
    else:
        assert service.recording_status() == "complete"
        assert Path(download(buses, "east").path) == path
        with path.open(encoding="utf-8-sig", newline="") as stream:
            assert [(r["seq"], r["recording_id"]) for r in csv.DictReader(stream)] == [("2", ident), ("3", ident)]
