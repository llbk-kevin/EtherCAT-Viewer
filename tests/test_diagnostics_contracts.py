"""用本地隔离文件和可控单调时钟验证故障证据及慢消费者。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, current_thread
import pytest

from viewer.diagnostics import BoundedCSVWriter, ClipTracker, History, Journal


BASE = 20_000_000_000
STEP = 10_000_000


def sample(i, **changes):
    t = BASE+i*STEP
    result = dict(run_id="run", bus_id="bus", connection_epoch="conn", session=1,
                  cycle_seq=i+1, scheduled_seq=i+1, missed_slots=0, time_ns=t, planned_ns=t-100,
                  host_send_ns=t, host_return_ns=t+15,
                  published_ns=t+30, consumed_ns=t+50, period_ms=10, interval_ms=10, roundtrip_ms=.2,
                  wkc=3, expected_wkc=3)
    result.update(changes)
    return result


def fault(tracker, journal, i=500):
    anchor = dict(sample(i), occurred_ns=BASE+i*STEP)
    record = journal.log("alarm", "瞬时报警", fragment_state="collecting")
    tracker.track(record["event_id"], journal.generation, anchor)
    return record["event_id"]


def test_history_preserves_uint64_identity_and_absent_host_timestamps():
    history = History()
    seq = 2**64-1
    history.add([sample(0, cycle_seq=seq, host_send_ns=None, host_return_ns=None)])
    data = history.query(history.offset+BASE/1e6-1, history.offset+BASE/1e6+1)
    row = dict(zip(data["fields"], data["rows"][0]))
    assert row["cycle_seq"] == seq and isinstance(row["cycle_seq"], int)
    assert (row["run_id"], row["bus_id"], row["connection_epoch"]) == ("run", "bus", "conn")
    assert row["host_send_ns"] is None and row["host_return_ns"] is None
    assert row["planned_ns"] == BASE-100 and row["timeline_ns"] == BASE
    assert row["published_ns"] == BASE+30 and row["consumed_ns"] == BASE+50


def test_history_time_limit_filters_partial_batches_and_capacity_keeps_latest_rows():
    data = [sample(i) for i in range(10)]
    for history in (History(seconds=.025), History(max_rows=3)):
        history.add(data)
        result = history.query(history.offset+BASE/1e6-1, history.offset+(BASE+10*STEP)/1e6)
        assert [r[10] for r in result["rows"]] == [8,9,10]


def test_fault_event_before_samples_fills_by_watermark_and_keeps_non_extreme_point(tmp_path):
    journal, history = Journal(tmp_path), History()
    tracker = ClipTracker(history, journal)
    try:
        ident = fault(tracker, journal, i=503)
        history.add([sample(i) for i in range(6,1004) if i != 503])
        tracker.advance()
        missing = journal.detail(ident)
        # 窗口前端超出本次数据，故障本身也未收到。
        assert missing["fragment_state"] == "missing" and not missing["coverage"]["anchor_present"]
        history.add([sample(i) for i in (3,4,5,503)])
        assert tracker.ready
        tracker.advance()
        detail = journal.detail(ident)
        assert detail["fragment_state"] == "complete"
        assert detail["coverage"]["expected_cycles"] == detail["coverage"]["received_cycles"] == 1001
        assert detail["coverage"]["missing_ranges"] == [] and not tracker.ready
        data = history.query(history.offset+(BASE+3*STEP)/1e6, history.offset+(BASE+1003*STEP)/1e6, 32)
        assert 504 in [row[10] for row in data["rows"]]
        assert all(len(row) == len(data["fields"]) for row in data["rows"])
    finally:
        journal.close()


def test_missing_ranges_measure_source_cycles_before_decimation_and_isolate_streams(tmp_path):
    journal, history = Journal(tmp_path), History()
    tracker = ClipTracker(history, journal)
    try:
        ident = fault(tracker, journal)
        history.add([sample(i) for i in range(800, 1001)])
        history.add([sample(i) for i in range(800) if i not in (520,521)])
        history.add([sample(520, connection_epoch="other"), sample(521, bus_id="other")])
        tracker.advance()
        event = journal.detail(ident)
        assert event["fragment_state"] == "missing"
        coverage = event["coverage"]
        assert (coverage["expected_cycles"], coverage["received_cycles"], coverage["missing_cycles"]) == (1001,999,2)
        assert coverage["missing_ranges"] == [[521,522]] and coverage["anchor_present"]
        assert coverage["schedule_status"] == "complete" and coverage["missed_scheduled_slots"] == 0
        assert any(row[1] is None for row in event["after"]["rows"])
        assert not tracker.ready
        journal.clear()
        history.add([sample(520), sample(521)])
        tracker.advance()
        assert journal.list() == [] and not tracker.ready
    finally:
        journal.close()


@pytest.mark.parametrize("lost_source", [False, True])
def test_200_missed_slots_and_independent_source_loss_in_ten_seconds(lost_source):
    history = History()
    executed = [i for i in range(1001) if not 600 <= i < 800]
    history.add([sample(i, cycle_seq=seq, missed_slots=200 if i >= 800 else 0)
                 for seq,i in enumerate(executed,1) if i != 800 or not lost_source])
    event = history.fragment(dict(sample(500), occurred_ns=BASE+500*STEP))
    assert event["fragment_state"] == "missing"
    coverage = event["coverage"]
    assert coverage["schedule_status"] == "missing" and coverage["anchor_present"]
    assert coverage["expected_scheduled_slots"] == 1001 and coverage["missed_scheduled_slots"] == 200
    assert coverage["expected_cycles"] == 801 and coverage["received_cycles"] == 801-int(lost_source)
    assert coverage["missing_cycles"] == int(lost_source)
    assert coverage["missing_ranges"] == ([[601,601]] if lost_source else [])
    gap, = coverage["schedule_gaps"]
    assert (gap["previous_scheduled_seq"],gap["next_scheduled_seq"],gap["missed_slots"]) == (600,801+int(lost_source),200)
    after = event["after"]
    rows = [dict(zip(after["fields"], values)) for values in after["rows"]]
    assert any(row["missed_slots"] == 200 and row["scheduled_seq"] >= 801 for row in rows)
    assert any(row["interval_ms"] is None and row["cycle_seq"] is None for row in rows)


def test_unknown_or_disagreeing_schedule_counters_do_not_certify_complete_fragment():
    for profile in (lambda i:dict(scheduled_seq=None, missed_slots=None),
                    lambda i:dict(missed_slots=100 if i > 600 else 0)):
        history = History()
        history.add([sample(i, **profile(i)) for i in range(1001)])
        fragment = history.fragment(dict(sample(500), occurred_ns=BASE+500*STEP))
        assert fragment["fragment_state"] == "incomplete"
        coverage = fragment["coverage"]
        assert coverage["missing_cycles"] == 0 and coverage["missed_scheduled_slots"] is None
        assert coverage["schedule_status"] == "unknown"


def test_unfinished_and_expired_fragments_are_explicit(tmp_path):
    journal, history = Journal(tmp_path), History(seconds=15)
    tracker = ClipTracker(history, journal)
    try:
        ident = fault(tracker, journal)
        history.add([sample(400),sample(500)])
        tracker.advance()
        partial = journal.detail(ident)
        assert partial["fragment_state"] == "collecting" and partial["before"]["rows"]
        tracker.finish()
        assert journal.detail(ident)["fragment_state"] == "incomplete"
        history.add([sample(4000)])
        old = fault(tracker, journal)
        tracker.advance()
        assert journal.detail(old)["fragment_state"] == "expired"
    finally:
        journal.close()


def test_slow_clear_accepts_new_records_and_rejects_old_generation(tmp_path, monkeypatch):
    journal = Journal(tmp_path)
    tracker = ClipTracker(History(), journal)
    initial = fault(tracker, journal)
    old_generation = journal.generation
    entered, release = Event(), Event()
    original = journal._clear_files
    def paused_clear():
        entered.set()
        assert release.wait(3)
        return original()
    monkeypatch.setattr(journal, "_clear_files", paused_clear)
    try:
        with ThreadPoolExecutor(2) as pool:
            clearing = pool.submit(journal.clear)
            assert entered.wait(2)
            fresh = pool.submit(journal.log, "runtime", "清空期间新事件").result(.5)
            tracker.track(fresh["event_id"], fresh["journal_generation"], dict(sample(500), occurred_ns=BASE+500*STEP))
            assert not journal.update(initial, old_generation, fragment_state="complete")
            release.set()
            clearing.result(2)
        assert [r["event_id"] for r in journal.list()] == [fresh["event_id"]]
        tracker.clear()
        tracker.history.add([sample(i) for i in range(1001)])
        assert tracker.ready
        tracker.advance()
        assert journal.detail(fresh["event_id"])["fragment_state"] == "complete"
    finally:
        release.set()
        journal.close()
    restored = Journal(tmp_path)
    try:
        assert restored.detail(fresh["event_id"])["message"] == "清空期间新事件"
    finally:
        restored.close()


def test_failed_clear_preserves_original_fragment_and_persistence_error(tmp_path, monkeypatch):
    journal, history = Journal(tmp_path), History()
    tracker = ClipTracker(history, journal)
    try:
        ident = fault(tracker, journal)
        journal.queue.join()
        def fail():
            raise PermissionError("测试占用")
        monkeypatch.setattr(journal, "_clear_files", fail)
        with pytest.raises(OSError, match="测试占用"):
            journal.clear()
        history.add([sample(i) for i in range(1001)])
        assert tracker.ready
        tracker.advance()
        assert journal.detail(ident)["fragment_state"] == "complete"
        assert journal.persistence_error
    finally:
        journal.close()


def test_slow_and_failed_disk_bounds_pending_and_does_not_block_log_or_list(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    journal = Journal(tmp_path, capacity=2)
    def stalled_write(*_):
        entered.set()
        assert release.wait(3)
        raise OSError("模拟磁盘已满")
    monkeypatch.setattr(journal, "_append", stalled_write)
    try:
        event = journal.log("runtime", "首事件")
        assert entered.wait(2)
        with ThreadPoolExecutor() as pool:
            def fill():
                for i in range(100):
                    journal.update(event["event_id"], journal.generation, count=i)
                    journal.log("runtime", str(i))
                return journal.list()
            rows = pool.submit(fill).result(.5)
        assert rows and journal.dropped and journal.persistence_error
        assert sum(map(len, journal.pending.values())) <= 3
        assert journal.close(.01) is False
        release.set()
        assert journal.close() and not journal.pending
        assert "模拟磁盘已满" in journal.persistence_error
    finally:
        release.set()
        journal.close()


def test_detail_disk_reads_do_not_block_log(tmp_path, monkeypatch):
    entered, release = Event(), Event()
    journal = Journal(tmp_path)
    first = journal.log("runtime", "磁盘详情")
    journal.queue.join()
    original = Path.open
    def block_reader(file, mode="r", *args, **kwargs):
        if mode == "rb" and file.parent == tmp_path:
            entered.set()
            assert release.wait(3)
        return original(file, mode, *args, **kwargs)
    monkeypatch.setattr(Path, "open", block_reader)
    try:
        with ThreadPoolExecutor(2) as pool:
            reading = pool.submit(journal.detail, first["event_id"])
            assert entered.wait(2)
            assert pool.submit(journal.log, "runtime", "独立写入").result(.5)
            release.set()
            assert reading.result(2)["message"] == "磁盘详情"
    finally:
        release.set()
        journal.close()


def test_csv_formats_on_writer_and_drains_accepted_samples_after_overflow(tmp_path):
    entered, release = Event(), Event()
    def format_rows(batch):
        assert current_thread().name == "csv-recording"
        entered.set()
        assert release.wait(3)
        return "".join(f"{value}\n" for value in batch)
    path = tmp_path/"记录 1.csv"
    writer = BoundedCSVWriter(path, ["序号"], format_rows, capacity=1)
    try:
        assert writer.submit([1]) and entered.wait(2)
        assert writer.submit([2]) and not writer.submit([3,4])
        assert writer.dropped_samples == 2 and "已满" in writer.error
        assert not writer.close(.01)
        release.set()
        assert writer.close()
        assert path.read_text(encoding="utf-8-sig").splitlines() == ["序号","1","2"]
    finally:
        release.set()
        writer.close()


def test_csv_open_failure_is_visible_and_preserves_existing_file(tmp_path):
    path = tmp_path/"已有.csv"
    path.write_text("保留", encoding="utf-8")
    writer = BoundedCSVWriter(path, ["列"], lambda batch:"")
    assert writer.finished.wait(2) and "FileExistsError" in writer.error
    assert not writer.submit([1])
    assert path.read_text("utf-8") == "保留"
