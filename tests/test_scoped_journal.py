"""按总线清理和导出使用隔离目录中的真实 JSONL、写入线程和 ZIP。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import time
from threading import Event
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from viewer.diagnostics import ClipTracker, History, Journal


def _lines(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode("utf-8")


@pytest.fixture
def rotated(tmp_path):
    # 基础事件和旧版无 bus_id 的补丁分属不同文件。移除多字节内容会改变后续字节偏移。
    files = {
        "events-100.jsonl": [
            dict(id=1, event_id="fault-a", category="alarm", bus_id="a", message="甲线报警", before="甲前"),
            dict(id=2, event_id="fault-b", category="alarm", bus_id="b", message="乙线报警", before="乙前"),
            dict(id=3, event_id="common", category="runtime", message="全局", context="未指定总线"),
        ],
        "events-200.jsonl": [
            dict(_update=True, event_id="fault-b", revision=2, coverage="乙水位"),
        ],
        "events.jsonl": [
            dict(_update=True, event_id="fault-a", revision=2, after="甲后", fragment_state="complete"),
            dict(_update=True, event_id="fault-b", revision=3, after="乙后", fragment_state="complete"),
            dict(_update=True, event_id="common", revision=2, note="全局补充"),
        ],
    }
    start = int(time.time()) - 60
    for index, (name, rows) in enumerate(files.items()):
        path = tmp_path / name
        path.write_bytes(_lines(rows))
        os.utime(path, (start + index, start + index))
    for name in ("backend-shutdown.jsonl", "events_backup.jsonl", "debug.jsonl"):
        (tmp_path / name).write_text("独立记录", encoding="utf-8")
    return files


def _export(journal, bus_id=None):
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        journal.export_logs(archive, bus_id=bus_id)
    with ZipFile(output) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _check_retained(journal):
    assert [row["event_id"] for row in journal.list()] == ["fault-b", "common"]
    assert journal.list(bus_id="a") == []
    with pytest.raises(KeyError):
        journal.detail("fault-a")
    detail = journal.detail("fault-b", journal.generation)
    assert (detail["before"], detail["coverage"], detail["after"]) == ("乙前", "乙水位", "乙后")
    assert detail["revision"] == 3 and detail["fragment_state"] == "complete"
    common = journal.detail("common")
    assert (common["context"], common["note"]) == ("未指定总线", "全局补充")


def test_scoped_clear_rebuilds_offsets_across_rotations_and_restart(tmp_path, rotated):
    with closing(Journal(tmp_path)) as journal:
        assert journal.detail("fault-a")["after"] == "甲后"
        result = journal.clear(bus_id="a")
        assert result["events_removed"] == 1 and result["bus_id"] == "a"
        _check_retained(journal)
    for name, rows in rotated.items():
        assert (tmp_path / name).read_bytes() == _lines(r for r in rows if r["event_id"] != "fault-a")
    with closing(Journal(tmp_path)) as restored:
        _check_retained(restored)
        restored.clear()
        assert not restored.list()
    with closing(Journal(tmp_path)) as empty:
        assert not empty.list()
    assert {p.name: p.read_text(encoding="utf-8") for p in tmp_path.iterdir()} == {
        name: "独立记录" for name in ("backend-shutdown.jsonl", "events_backup.jsonl", "debug.jsonl")
    }


def test_export_and_clear_trace_old_updates_beyond_summary_limit(tmp_path, rotated):
    # 让原始事件退出摘要索引，不能只用内存中的 event_id 判断补丁归属。
    filler = [dict(id=i, event_id=f"other-{i}", category="runtime", message="系统") for i in range(4, 2005)]
    rotated["events.jsonl"][:0] = filler
    (tmp_path / "events.jsonl").write_bytes(_lines(rotated["events.jsonl"]))
    with closing(Journal(tmp_path)) as journal:
        assert not journal.list(bus_id="a") and not journal.list(bus_id="b")
        assert _export(journal) == {"日志/" + name: _lines(rows) for name, rows in rotated.items()}
        for bus in ("a", "b"):
            contents = _export(journal, bus)
            assert set(contents) <= {"日志/" + name for name in rotated}
            for name, rows in rotated.items():
                expected = _lines(r for r in rows if r["event_id"] == "fault-" + bus)
                assert contents.get("日志/" + name, b"") == expected
        journal.clear(bus_id="a")
    for name, rows in rotated.items():
        assert (tmp_path / name).read_bytes() == _lines(r for r in rows if r["event_id"] != "fault-a")


def test_scoped_clear_barrier_keeps_other_pending_clips_and_new_events(tmp_path, monkeypatch):
    with closing(Journal(tmp_path)) as journal, ThreadPoolExecutor(2) as pool:
        queued = Event()
        put = journal.queue.put_nowait

        def observe(entry):
            put(entry)
            if entry[0] == "clear":
                queued.set()

        monkeypatch.setattr(journal.queue, "put_nowait", observe)
        tracker = ClipTracker(History(), journal)
        samples = [dict(bus_id="b", cycle_seq=i, scheduled_seq=i, time_ns=i * 5_000_000_000,
                        host_send_ns=i * 5_000_000_000, period_ms=5000) for i in (1, 2, 3)]
        with journal.disk_lock:
            # 堵住写入者，确保新旧两批记录在屏障两侧，避免用 sleep 猜测线程顺序。
            old = journal.log("alarm", "旧甲", bus_id="a", fragment_state="collecting")
            other = journal.log("alarm", "旧乙", bus_id="b", fragment_state="collecting")
            shared = journal.log("runtime", "系统")
            tracker.track(other["event_id"], other["journal_generation"], samples[1])
            clearing = pool.submit(journal.clear, bus_id="a")
            assert queued.wait(2)
            fresh = pool.submit(journal.log, "alarm", "新甲", bus_id="a").result(2)
            pool.submit(journal.log, "runtime", "新乙", bus_id="b").result(2)
            assert not journal.update(old["event_id"], old["journal_generation"], after="过时")
            assert journal.update(shared["event_id"], shared["journal_generation"], note="进行中")
        clearing.result(3)
        assert not journal.update(old["event_id"], old["journal_generation"], after="过时")
        assert journal.update(fresh["event_id"], fresh["journal_generation"], note="清理后")
        tracker.history.add(samples)
        tracker.advance()
        assert journal.detail(other["event_id"])["fragment_state"] == "complete"
        assert not journal.dropped and not journal.persistence_error
    with closing(Journal(tmp_path)) as restored:
        assert [e["message"] for e in restored.list()] == ["旧乙", "系统", "新甲", "新乙"]
        assert restored.detail(other["event_id"])["coverage"]["received_cycles"] == 3
        assert restored.detail(shared["event_id"])["note"] == "进行中"
        assert restored.detail(fresh["event_id"])["note"] == "清理后"
        assert old["event_id"].encode() not in (tmp_path / "events.jsonl").read_bytes()


def test_scoped_clear_rolls_back_earlier_replacements_on_failure(tmp_path, rotated, monkeypatch):
    replace = Path.replace

    def fail_last(source, target):
        if target == tmp_path / "events.jsonl":
            raise PermissionError("模拟当前日志被占用")
        return replace(source, target)

    with closing(Journal(tmp_path)) as journal:
        monkeypatch.setattr(Path, "replace", fail_last)
        with pytest.raises(OSError, match="模拟当前日志被占用"):
            journal.clear(bus_id="a")
        assert journal.persistence_error
        for name, rows in rotated.items():
            assert (tmp_path / name).read_bytes() == _lines(rows)
        assert journal.detail("fault-a")["before"] == "甲前"
        assert journal.detail("fault-b")["after"] == "乙后"


@pytest.mark.parametrize("scope", [None, "a"])
def test_zip_compression_does_not_block_writer_or_include_later_appends(tmp_path, scope):
    entered, release = Event(), Event()

    class SlowOutput(BytesIO):
        def write(self, data):
            entered.set()
            assert release.wait(5)
            return super().write(data)

    with closing(Journal(tmp_path)) as journal:
        def append_and_flush():
            journal.log("runtime", "快照后写入", bus_id="a")
            journal.queue.join()

        first = journal.log("runtime", "快照前写入", bus_id="a")
        journal.queue.join()
        output = SlowOutput()
        with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive, ThreadPoolExecutor(2) as pool:
            exporting = pool.submit(journal.export_logs, archive, bus_id=scope)
            try:
                assert entered.wait(2)
                pool.submit(append_and_flush).result(2)
                assert len((tmp_path / "events.jsonl").read_bytes().splitlines()) == 2
            finally:
                release.set()
            exporting.result(3)
        with ZipFile(output) as archive:
            assert archive.namelist() == ["日志/events.jsonl"]
            assert json.loads(archive.read("日志/events.jsonl")) == first
