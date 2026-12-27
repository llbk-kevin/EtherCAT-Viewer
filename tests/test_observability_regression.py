"""通道报警与诊断图表回归。仅使用内存中的逐周期样本。"""

import math

import pytest

from viewer.alarms import ChannelAlarms
from viewer.diagnostics import History


BASE_MS = 65_536
STREAM = ("run", "bus", "epoch")
CHANNELS = {"ai": [{"id": "ai-1", "full_name": "回环电压"}]}


def cycle(i, **changes):
    stamp = (BASE_MS + i) * 1_000_000
    sample = dict(run_id=STREAM[0], bus_id=STREAM[1], connection_epoch=STREAM[2], session=1,
                  cycle_seq=i + 1, scheduled_seq=i + 1, missed_slots=0, time_ns=stamp, host_send_ns=stamp,
                  period_ms=1, interval_ms=1, roundtrip_ms=.1, wkc=10, expected_wkc=10,
                  cycle_outcome="ok", flags=[{"status": 0}], valid=[True])
    return dict(sample, **changes)


# EL3104 紧凑状态字只有 0x6043 指定的五个报警位。其余位包括限值和翻转位。
@pytest.mark.parametrize("mask,expected", [
    (0x0001, ["underrange"]), (0x0002, ["overrange"]), (0x0040, ["error"]),
    (0x2000, ["sync_error"]), (0x4000, ["invalid"]),
    (0x6043, ["underrange", "overrange", "error", "sync_error", "invalid"]),
    (0x9FBC, []),
])
def test_compact_status_opens_only_reported_alarms_and_restores_once(mask, expected):
    tracker = ChannelAlarms()
    events = tracker.observe(cycle(0, flags=[{"status": mask}], valid=[not expected]), CHANNELS)
    if not expected:
        assert events == []
        return
    opened, = events
    assert opened["flags"] == expected and not opened["restored"]
    assert opened["channel_id"] == "ai-1" and opened["channel_name"] == "回环电压"
    restored, = tracker.observe(cycle(1), CHANNELS)
    assert restored["restored"] and restored["previous_flags"] == expected
    assert not tracker.observe(cycle(2), CHANNELS)


def test_individual_and_compact_flags_combine_without_double_counting():
    tracker = ChannelAlarms()
    flags = {"status": 0x2002, "overrange": True, "sync_error": False, "error": True}
    opened, = tracker.observe(cycle(0, flags=[flags], valid=[False]), CHANNELS)
    assert opened["flags"] == ["overrange", "error", "sync_error"]
    assert not tracker.observe(cycle(1, flags=[{"status": 0x2042}], valid=[False]), CHANNELS)
    restored, = tracker.observe(cycle(2), CHANNELS)
    assert restored["affected_samples"] == 2 and restored["duration_ms"] == 2


@pytest.mark.parametrize("unreadable", [
    {"cycle_outcome": "exchange_error"}, {"cycle_outcome": "processing_error"},
    {"wkc": None}, {"wkc": -1}, {"wkc": 9},
    {"flags": [None], "valid": [False]}, {"flags": [{"status": None}]},
    {"flags": [{"error": None}]}, {"valid": [None]}, {"valid": []},
])
def test_unknown_cycle_neither_closes_alarm_nor_counts_as_observed(unreadable):
    tracker = ChannelAlarms()
    alarm = dict(flags=[{"status": 2}], valid=[False])
    opened, = tracker.observe(cycle(0, **alarm), CHANNELS)
    assert not tracker.observe(cycle(1, **unreadable), CHANNELS)
    assert not tracker.observe(cycle(2, **alarm), CHANNELS)
    restored, = tracker.observe(cycle(3), CHANNELS)
    assert restored["restored"] and restored["previous_flags"] == ["overrange"]
    assert restored["first_ns"] == opened["occurred_ns"]
    assert restored["cycle_seq"] == 4 and restored["affected_samples"] == 2
    assert restored["duration_ms"] == 3


def test_invalid_reading_and_missing_frame_are_distinct_for_ai_and_typed_channels():
    tracker = ChannelAlarms()
    rtd = dict(channel_id="rtd", kind="temperature", flags={}, valid=False, value=None)
    opened = tracker.observe(cycle(0, valid=[False], typed=[rtd]), CHANNELS)
    assert {e["channel_id"]: e["flags"] for e in opened} == {"ai-1": ["invalid"], "rtd": ["invalid"]}
    healthy = dict(rtd, valid=True, value=20)
    for i, change in enumerate([dict(wkc=-1), dict(cycle_outcome="exchange_error")], 1):
        assert not tracker.observe(cycle(i, typed=[healthy], **change), CHANNELS)
    ai, = tracker.observe(cycle(3, typed=[dict(rtd, flags=None)]), CHANNELS)
    assert ai["channel_id"] == "ai-1" and ai["restored"]
    temperature, = tracker.observe(cycle(4, typed=[healthy]), CHANNELS)
    assert temperature["channel_id"] == "rtd" and temperature["restored"]
    assert temperature["cycle_seq"] == 5 and temperature["affected_samples"] == 1


def test_failed_image_with_matching_wkc_cannot_open_phantom_alarms():
    tracker = ChannelAlarms()
    rtd = dict(channel_id="rtd", flags={"overrange": True}, valid=False, value=None)
    unreadable = cycle(0, cycle_outcome="exchange_error", flags=[{"status": 0x6043}],
                       valid=[False], typed=[rtd])
    assert not tracker.observe(unreadable, CHANNELS)
    assert not tracker.observe(cycle(1, typed=[dict(rtd, valid=True, flags={}, value=22)]), CHANNELS)


def chart(history, first=0, last=2048, limit=256):
    origin = history.offset + BASE_MS
    data = history.query(origin + first, origin + last, limit)
    return [dict(zip(data["fields"], row, strict=True)) for row in data["rows"]]


def gap_times(history, rows):
    gaps = [r for r in rows if r["timeline_ns"] is None]
    for row in gaps:
        assert all(row[k] is None for k in ("cycle_seq", "interval_ms", "roundtrip_ms", "wkc"))
    return [r["time_ms"] - (history.offset + BASE_MS) for r in gaps]


def test_packed_chart_preserves_every_timestamp_mask_and_real_zeros():
    from viewer.diagnostics import FIELDS

    optional = FIELDS[FIELDS.index("cycle_seq"):FIELDS.index("timeline_ns")]
    history = History()
    rows = []
    for mask in range(1 << len(optional)):
        data = {key: (0 if index % 2 else 2**53+1) if mask & (1 << index) else None
                for index, key in enumerate(optional)}
        if data["host_send_ns"] is not None:
            data["host_send_ns"] = mask + 1
        rows.append(dict(data, time_ns=mask+1))
    history.add(rows)
    unpacked = list(history._rows(tuple(history.chunks), 1, len(rows)))
    assert len(unpacked) == len(rows) == 1024
    for data, unpacked_row in zip(rows, unpacked):
        actual = dict(zip(FIELDS, unpacked_row))
        assert [actual[k] for k in optional] == [data[k] for k in optional]
        assert actual["timeline_ns"] == data["time_ns"]


def test_partial_tiles_can_be_repeated_without_hiding_new_rows_or_late_repairs(monkeypatch):
    history = History()
    history.add([cycle(i) for i in range(2001) if i != 1997])
    first = chart(history, 55, 2080)
    assert first[-1]["cycle_seq"] == 2001
    with monkeypatch.context() as patch:
        def no_reads(*args, **kwargs):
            pytest.fail("相同视图不应重新解包首尾区间")
        patch.setattr(history, "_rows", no_reads)
        assert chart(history, 55, 2080) == first
    history.add([cycle(i) for i in range(2001, 2031)])
    assert chart(history, 55, 2080)[-1]["cycle_seq"] == 2031
    history.add([cycle(1997)])
    assert gap_times(history, chart(history, 55, 2080)) == []


def test_frozen_and_scrolling_windows_keep_real_extrema_without_false_breaks():
    history = History()
    changes = {731: dict(interval_ms=8), 734: dict(interval_ms=.2),
               739: dict(roundtrip_ms=.95), 741: dict(roundtrip_ms=.01),
               745: dict(wkc=-1), 747: dict(wkc=12), 750: dict(wkc=None, roundtrip_ms=None)}
    history.add([cycle(i, **changes.get(i, {})) for i in range(2049)])
    frozen = chart(history)
    assert len(frozen) < 2049
    history.add([cycle(i) for i in range(2049, 2370)])
    assert chart(history) == frozen
    for first in (0, 73, 321):
        rows = chart(history, first, first + 2048)
        assert gap_times(history, rows) == []
        seqs = [r["cycle_seq"] for r in rows]
        assert seqs == sorted(set(seqs))
        assert (seqs[0], seqs[-1]) == (first + 1, first + 2049)
        displayed = {r["cycle_seq"] - 1: r for r in rows}
        for i, metrics in changes.items():
            assert displayed[i]["timeline_ns"] == cycle(i)["host_send_ns"]
            for key, value in metrics.items():
                assert displayed[i][key] == value


@pytest.mark.parametrize("exact_first", [True, False])
@pytest.mark.parametrize("edge", ["start", "end"])
def test_adjacent_wall_clock_bounds_do_not_share_an_excluded_endpoint(exact_first, edge):
    history = History()
    samples = [cycle(i) for i in range(2562)]
    # 毫秒墙时可能将相差 1 ns 的时间戳舍入到相同值。
    samples[2560]["host_send_ns"] -= 1
    samples[2560]["time_ns"] -= 1
    history.add(samples)
    start = history.offset + BASE_MS + 512
    # 浏览器框选后的浮点边界与采样时间可以只差一个可表示的步长。
    if edge == "start":
        bounds = [(start, 513), (math.nextafter(start, math.inf), 514)]
    else:
        end = history.offset + samples[2560]["host_send_ns"] / 1e6
        bounds = [(end - 2048, 2561), (math.nextafter(end, -math.inf) - 2048, 2560)]
    if not exact_first:
        bounds.reverse()
    for lower, expected_seq in bounds:
        data = history.query(lower, lower + 2048, 256)
        row = data["rows"][0 if edge == "start" else -1]
        endpoint = dict(zip(data["fields"], row, strict=True))
        assert endpoint["cycle_seq"] == expected_seq
        assert lower <= endpoint["time_ms"] <= lower + 2048


@pytest.mark.parametrize("transition", ["source", "schedule", "connection", "late"])
def test_joined_intervals_show_exactly_one_real_break(transition):
    history = History()
    history.add([cycle(i) for i in range(1024)])
    right = []
    for i in range(1024, 2113):
        row = cycle(i)
        if transition == "source":
            row.update(cycle_seq=i + 2, scheduled_seq=None)
        elif transition == "schedule":
            row.update(scheduled_seq=i + 2, missed_slots=1)
        elif transition == "connection":
            row.update(connection_epoch="next")
        else:
            row["time_ns"] += 600_000
            row["host_send_ns"] += 600_000
        right.append(row)
    history.add(right)
    for first in (0, 64, 0):
        gap, = gap_times(history, chart(history, first, first + 2048))
        assert 1023 < gap < (1024.6 if transition == "late" else 1024)


def test_multiple_dropouts_do_not_join_fault_points_across_a_missing_cycle():
    history = History()
    missing = (1030, 1042, 1054)
    history.add([cycle(i) for i in range(2049) if i not in missing])
    for i in (1041, 1043):
        history.pin((*STREAM, i + 1), "generation")
    rows = chart(history)
    assert {1042, 1044} <= {r["cycle_seq"] for r in rows}
    assert gap_times(history, rows) == list(missing)


def test_sparse_out_of_order_batches_repair_only_their_own_gaps():
    history = History(max_rows=2049)
    missing = set(range(1000, 1061, 2))
    for start in range(0, 2049, 37):
        history.add([cycle(i) for i in range(start, min(start + 37, 2049)) if i not in missing])
    for i in range(999, 1062, 2):
        history.pin((*STREAM, i + 1), "generation")
    for batch in ([], range(1060, 999, -4), range(1002, 1060, 4)):
        history.add([cycle(i) for i in batch])
        missing.difference_update(batch)
        for limit in (256, 32, 512, 256):
            rows = chart(history, limit=limit)
            assert gap_times(history, rows) == sorted(missing)
            assert {i + 1 for i in range(999, 1062, 2)} <= {r["cycle_seq"] for r in rows}


@pytest.mark.parametrize("missing", [("wkc", "roundtrip_ms"), ("roundtrip_ms",), ("wkc",)],
                         ids=["no-reply", "missing-time", "unknown-wkc"])
def test_null_measurements_break_only_affected_lines_without_inventing_source_loss(missing):
    history = History()
    unanswered = (1030, 1042, 1054)
    history.add([cycle(i, **dict.fromkeys(missing)) if i in unanswered else cycle(i)
                 for i in range(2049)])
    for i in (1041, 1043):
        history.pin((*STREAM, i + 1), "generation")
    rows = chart(history)
    assert gap_times(history, rows) == []
    failed = [r for r in rows if r[missing[0]] is None]
    assert [r["cycle_seq"] for r in failed] == [i + 1 for i in unanswered]
    assert all(r["interval_ms"] == 1 for r in failed)
    assert all(r["wkc"] == (None if "wkc" in missing else 10) for r in failed)
    assert all(r["roundtrip_ms"] == (None if "roundtrip_ms" in missing else .1) for r in failed)


def test_late_backfill_and_new_anchor_change_an_already_queried_window():
    history = History()
    history.add([cycle(i) for i in range(2049) if i not in (731, 1024)])
    assert gap_times(history, chart(history)) == [731, 1024]
    history.add([cycle(1024), cycle(731, roundtrip_ms=.9)])
    repaired = chart(history)
    assert not gap_times(history, repaired)
    assert any(r["cycle_seq"] == 732 and r["roundtrip_ms"] == .9 for r in repaired)
    shown = {r["cycle_seq"] for r in repaired}
    target = next(seq for seq in range(800, 950) if seq not in shown)
    history.pin((*STREAM, target), "generation")
    for rows in (chart(history), chart(history, 0, 2048, 512)):
        assert [r["cycle_seq"] for r in rows].count(target) == 1
        assert not gap_times(history, rows)


@pytest.mark.parametrize("bounds", [dict(max_rows=2049), dict(seconds=2.048)])
def test_warm_frozen_window_loses_only_expired_rows(bounds):
    history = History(**bounds)
    history.add([cycle(i) for i in range(2049)])
    assert chart(history)[0]["cycle_seq"] == 1
    history.add([cycle(i) for i in range(2049, 2826)])
    for first, last in ((0, 2048), (777, 2825), (0, 2048)):
        rows = chart(history, first, last)
        assert (rows[0]["cycle_seq"], rows[-1]["cycle_seq"]) == (778, last + 1)
        assert not gap_times(history, rows)
    assert chart(history, 0, 776) == []


def test_backfill_at_capacity_keeps_the_newest_cycles_by_send_time():
    history = History(max_rows=2048)
    history.add([cycle(i) for i in range(2049) if i != 950])
    assert gap_times(history, chart(history)) == [950]
    history.add([cycle(950)])
    rows = chart(history)
    assert (rows[0]["cycle_seq"], rows[-1]["cycle_seq"]) == (2, 2049)
    assert not gap_times(history, rows)
