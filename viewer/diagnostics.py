"""有界诊断历史、事件与故障片段；磁盘写入不占用通信线程。"""
from collections import deque, OrderedDict
from bisect import bisect_left, bisect_right
import csv
from datetime import datetime
from dataclasses import dataclass
from heapq import merge
from itertools import groupby, islice
import json
import math
from pathlib import Path
from queue import Queue, Empty, Full
from struct import Struct
from threading import Thread, RLock, Lock, Event
from tempfile import TemporaryFile
import hashlib
import uuid
import time
from . import journal_files

FIELDS = ("time_ms", "interval_ms", "roundtrip_ms", "period_ms", "wkc", "expected_wkc", "session",
          "run_id", "bus_id", "connection_epoch", "cycle_seq", "host_send_ns", "host_return_ns",
          "planned_ns", "published_ns", "consumed_ns", "finished_ns", "occurred_ns", "scheduled_seq",
          "missed_slots", "timeline_ns")
# 运行/总线/连接代次在每批只存一份；整数序号和纳秒从不经过 double。
_CYCLE = Struct("<Q5dH10Q")
_STAMP = Struct("<Q")
# 10 位存在标志对应 cycle_seq 至 missed_slots。真零与缺值必须分开。
_OPTIONAL = FIELDS.index("cycle_seq")
_MISSING_FIELDS = tuple(tuple(_OPTIONAL+i for i in range(10) if not mask & (1 << i))
                        for mask in range(1 << 10))
_WINDOW_NS = 5_000_000_000
_SLOT = FIELDS.index("scheduled_seq")
_MISSED = FIELDS.index("missed_slots")


def _stream(sample):
    return (sample.get("run_id"), sample.get("bus_id"), sample.get("connection_epoch"))


def _seq(sample):
    return sample.get("cycle_seq", sample.get("seq"))


def _send(sample):
    stamp = sample.get("host_send_ns")
    return sample["time_ns"] if stamp is None else stamp


def _schedule_delta(previous, current):
    """相邻已收到记录之间漏执行的时隙数，排除已执行但未收到记录的周期。"""
    counted = derived = None
    if previous[_MISSED] is not None and current[_MISSED] is not None:
        counted = current[_MISSED]-previous[_MISSED]
    if (previous[_SLOT] is not None and current[_SLOT] is not None and
            previous[10] is not None and current[10] is not None):
        executions = current[10]-previous[10]
        if executions <= 0:
            return None
        derived = current[_SLOT]-previous[_SLOT]-executions
    if counted is not None and derived is not None and derived != counted:
        return None
    delta = derived if counted is None else counted
    return delta if delta is not None and delta >= 0 else None


def _schedule_coverage(rows, left, right, start, end):
    gaps = []
    known_missed = 0
    measurable = bool(rows) and all(row[_SLOT] is not None or row[_MISSED] is not None for row in rows)
    for previous, current in zip(rows, rows[1:]):
        missed = _schedule_delta(previous, current)
        if missed is None:
            measurable = False
        elif missed:
            known_missed += missed
            # 源序号也有缺口时，不能把中间每个时隙精确归为漏调度或丢记录。
            gaps.append(dict(previous_cycle_seq=previous[10], next_cycle_seq=current[10],
                             previous_scheduled_seq=previous[_SLOT], next_scheduled_seq=current[_SLOT],
                             previous_ns=previous[-1], next_ns=current[-1], missed_slots=missed))
    left_known = bool(rows) and (rows[0][-1] == start or left is not None and _schedule_delta(left, rows[0]) == 0)
    right_known = bool(rows) and (rows[-1][-1] == end or right is not None and _schedule_delta(rows[-1], right) == 0)
    whole = measurable and left_known and right_known
    expected = None
    if whole:
        if rows[0][_SLOT] is not None and rows[-1][_SLOT] is not None:
            expected = rows[-1][_SLOT]-rows[0][_SLOT]+1
        elif rows[0][10] is not None and rows[-1][10] is not None:
            expected = rows[-1][10]-rows[0][10]+1+known_missed
    return dict(expected_scheduled_slots=expected, missed_scheduled_slots=known_missed if whole else None,
                known_missed_scheduled_slots=known_missed, schedule_gaps=gaps,
                schedule_status="missing" if gaps else "complete" if whole else "unknown")


def _chart_rows(rows):
    previous = None
    for row in rows:
        if previous is not None:
            identity_change = previous[6:10] != row[6:10]
            missing = row[10] is not None and previous[10] is not None and row[10] > previous[10]+1
            periods = [v for v in (previous[3], row[3]) if v is not None and v > 0]
            delayed = bool(periods) and row[-1]-previous[-1] > 1.5e6*max(periods)
            skipped = (row[_MISSED] is not None and previous[_MISSED] is not None and row[_MISSED] > previous[_MISSED]
                       or row[_SLOT] is not None and previous[_SLOT] is not None and row[_SLOT] > previous[_SLOT]+1)
            if identity_change or missing or delayed or skipped:
                # 空行仅为绘图断线，未获得周期 ID，不计入采样数。
                yield [(previous[0]+row[0])/2, *([None]*5), *row[6:10], *([None]*(len(FIELDS)-10))]
        yield row
        previous = row


def _decimate(rows, start, end, limit, anchors):
    """只抽稀显示；显式故障锚点、断线、局部极值和空值边缘都要留下。"""
    width = max(0.001, (end-start) / max(1, min(20000, max(32, limit)) // 8))
    selected = []
    for _, group in groupby(rows, lambda row: int((row[0]-start)/width)):
        extremes, pinned, breaks = {}, {}, {}
        for idx, row in enumerate(group):
            point = idx, row
            if idx == 0 or row[10] is not None and tuple(row[7:11]) in anchors:
                pinned[idx] = row
            for col in (1, 2, 4):
                val = row[col]
                if val is None:
                    breaks.setdefault(col, []).append(point)
                    extremes.setdefault((col,"first_null"), point)
                    extremes[col,"last_null"] = point
                else:
                    low = extremes.get((col,"min"))
                    high = extremes.get((col,"max"))
                    if low is None or val < low[1][col]:
                        extremes[col,"min"] = point
                    if high is None or val > high[1][col]:
                        extremes[col,"max"] = point
        pinned.update(extremes.values())
        pinned[idx] = row
        # 每对保留的有效点之间至少保留一个真实缺口，避免两个故障锚点
        # 跨越同一像素内第三、第四个缺口被错误地连成实线。
        if breaks:
            positions = sorted(pinned)
            for column, missing in breaks.items():
                inserted_after = -1
                for pos, marker in missing:
                    previous = positions[bisect_right(positions,pos)-1]
                    if inserted_after != previous and pinned[previous][column] is not None:
                        pinned.setdefault(pos, marker)
                        inserted_after = previous
        selected.extend(pinned[i] for i in sorted(pinned))
    return selected


class History:
    def __init__(self, seconds=1800, max_rows=2_000_000):
        self.seconds = seconds
        self.chunks = deque()
        self.lock = Lock()
        self.offset = time.time()*1000-time.perf_counter_ns()/1e6
        self.max_rows = max(1, int(max_rows))
        self.row_count = 0
        self.latest_ns = -1
        self.evicted_through = -1
        self.late_revision = 0
        self.anchors = OrderedDict()
        self._tile_lock = Lock()
        self._tiles, self._cached_rows = OrderedDict(), 0
        self._anchor_revision = 0

    def add(self, samples):
        for (stream, session), batch in groupby(samples, key=lambda s: (_stream(s), s.get("session"))):
            batch = sorted(batch, key=_send)
            data = bytearray()
            for s in batch:
                numbers = [float(s[k]) if s.get(k) is not None else math.nan for k in FIELDS[1:6]]
                stamps = [_seq(s), s.get("host_send_ns"), s.get("host_return_ns"), s.get("planned_ns"),
                          s.get("published_ns"), s.get("consumed_ns"), s.get("finished_ns"), s.get("occurred_ns"),
                          s.get("scheduled_seq"), s.get("missed_slots")]
                present = sum(1 << i for i,v in enumerate(stamps) if v is not None)
                data.extend(_CYCLE.pack(_send(s), *numbers, present, *(v or 0 for v in stamps)))
            first, last = _send(batch[0]), _send(batch[-1])
            chunk = (first, last, stream, session, data)
            with self.lock:
                if first <= self.latest_ns:
                    self.late_revision += 1
                self.latest_ns = max(last, self.latest_ns)
                cutoff = self.latest_ns - int(self.seconds*1e9)
                if last < cutoff:
                    continue
                if self.chunks and first < self.chunks[-1][1]:
                    self._insert_late(chunk)
                else:
                    self.chunks.append(chunk)
                self.row_count += len(batch)
                while self.chunks and (self.chunks[0][1] < cutoff or self.row_count > self.max_rows):
                    first, last, key, old_session, buffer = self.chunks[0]
                    size = len(buffer) // _CYCLE.size
                    excess = self.row_count-self.max_rows
                    if last >= cutoff and 0 < excess < size:
                        pos = excess*_CYCLE.size
                        last_removed = _CYCLE.unpack_from(buffer, pos-_CYCLE.size)[0]
                        self.chunks[0] = (_CYCLE.unpack_from(buffer, pos)[0], last, key, old_session, buffer[pos:])
                        self.row_count -= excess
                        self.evicted_through = max(self.evicted_through, last_removed)
                        break
                    self.chunks.popleft()
                    self.row_count -= size
                    self.evicted_through = max(self.evicted_through, last)

    def _insert_late(self, incoming):
        """晚到的小批次与重叠部分按行归并，保证最先淘汰的是最早发送的样本。"""
        first, last = incoming[:2]
        index = bisect_right(self.chunks, first, key=lambda c:c[1])
        overlaps = []
        while index < len(self.chunks) and self.chunks[index][0] <= last:
            overlaps.append(self.chunks[index])
            del self.chunks[index]
        if not overlaps:
            self.chunks.insert(index,incoming)
            return
        def packed(chunk):
            start,end,key,session,buffer = chunk
            data = memoryview(buffer)
            for position in range(0,len(data),_CYCLE.size):
                stamp = _CYCLE.unpack_from(data,position)[0]
                yield stamp, (key,session), data[position:position+_CYCLE.size]
        ordered = merge(*(packed(part) for part in [*overlaps,incoming]),key=lambda row:row[0])
        for (key,session), values in groupby(ordered,key=lambda row:row[1]):
            buffer = bytearray()
            for stamp,_,row in values:
                if not buffer:
                    start = stamp
                buffer.extend(row)
            self.chunks.insert(index,(start,stamp,key,session,buffer))
            index += 1

    def pin(self, key, generation):
        with self.lock:
            self._anchor_revision += 1
            self.anchors[key] = generation
            self.anchors.move_to_end(key)
            if len(self.anchors) > 2000:
                self.anchors.popitem(last=False)

    def _rows(self, chunks, start_ns, end_ns, stream=None):
        def unpack(chunk):
            first, last, key, session, data = chunk
            if first < start_ns or last > end_ns:
                # 一个较长批次可能跨越很多显示区间。只解码当前区间内的完整记录。
                offsets = range(0, len(data), _CYCLE.size)
                def timestamp(offset):
                    return _STAMP.unpack_from(data, offset)[0]
                lo = bisect_left(offsets, start_ns, key=timestamp)
                hi = bisect_right(offsets, end_ns, lo=lo, key=timestamp)
                data = memoryview(data)[lo*_CYCLE.size:hi*_CYCLE.size]
            for packed in _CYCLE.iter_unpack(data):
                stamp = packed[0]
                row = [self.offset + stamp/1e6, *packed[1:6], session, *key, *packed[7:], stamp]
                for i in (1, 2, 3, 4, 5):
                    if math.isnan(row[i]):
                        row[i] = None
                for i in _MISSING_FIELDS[packed[6]]:
                    row[i] = None
                yield row

        def ordered(groups):
            return groups[0] if len(groups) == 1 else merge(*groups, key=lambda row:row[-1])
        # 绝大部分批次首尾相接；只对实际重叠乱序的批次做归并。
        overlaps = []
        last = -1
        chunks = sorted((c for c in chunks if c[1] >= start_ns and c[0] <= end_ns
                         and (stream is None or c[2] == stream)), key=lambda c:c[0])
        for chunk in chunks:
            if overlaps and chunk[0] > last:
                yield from ordered(overlaps)
                overlaps.clear()
            overlaps.append(unpack(chunk))
            last = max(last, chunk[1])
        yield from ordered(overlaps)

    def _window(self, start_ns, *, chart=False):
        # 锁内只固定已发布批次的引用；过滤、解包和文件导出都在锁外。
        with self.lock:
            snapshot, anchors = tuple(self.chunks), frozenset(self.anchors)
            cutoff = self.latest_ns-int(self.seconds*1e9)
            version = (self.latest_ns, self.late_revision, self.evicted_through, self._anchor_revision)
        chunks = []
        for chunk in reversed(snapshot):
            if chunk[1] < start_ns:
                break
            chunks.append(chunk)
        if chart:
            return chunks, anchors, cutoff, version
        return chunks, anchors, cutoff

    def _chart_window(self, chunks, anchors, version, lower, upper, start, end, limit):
        """按固定时间格复用已封闭区间。乱序补报、故障锚点或淘汰会使对应结果失效。"""
        newest, revision, evicted, anchor_revision = version
        width = max(1, round((end-start)*1e6 / max(1, min(20000, max(32,limit))//8)))
        tile = max(10_000_000, width*4)
        if upper-lower < tile*3 or not chunks:
            rows = (r for r in self._rows(chunks,lower,upper) if start<=r[0]<=end)
            return _decimate(_chart_rows(rows),start,end,limit,anchors)
        # 只解包边沿和缓存未命中的区间，不把抽稀后相隔较远的点当成源丢失。
        sections = {}
        for chunk in chunks:
            left, right = max(lower,chunk[0]), min(upper,chunk[1])
            if left > right:
                continue
            for point in range(left//tile, right//tile+1):
                sections.setdefault(point,[]).append(chunk)
        result = []
        for point, group in sorted(sections.items()):
            a, b = point*tile, (point+1)*tile-1
            key = (a, tile, revision, anchor_revision)
            if not (a>lower and b<upper and a>evicted and b<newest and
                    self.offset+a/1e6>=start and self.offset+b/1e6<=end):
                # 相邻浮点边界可落在同一整数纳秒。部分区间必须区分原始起止值、
                # 已淘汰端及本次快照的写入水位，不能把新到的样本挡在旧缓存之后。
                key += (lower, upper, start, end, min(b,newest), evicted)
            with self._tile_lock:
                cached = self._tiles.get(key)
                if cached is not None:
                    self._tiles.move_to_end(key)
            if cached is None:
                rows = (r for r in self._rows(group,max(a,lower),min(upper,b)) if start<=r[0]<=end)
                selected = _decimate(_chart_rows(rows),self.offset+a/1e6,self.offset+(b+1)/1e6,32,anchors)
                cached = tuple(map(tuple,selected))
                with self._tile_lock:
                    if key not in self._tiles:
                        self._tiles[key] = cached
                        self._cached_rows += len(cached)
                    while self._cached_rows > 32000 or len(self._tiles)>1200:
                        self._cached_rows -= len(self._tiles.popitem(last=False)[1])
            if result and cached:
                boundary = list(_chart_rows((result[-1], list(cached[0]))))
                if len(boundary)==3:
                    result.append(boundary[1])
            result.extend(map(list,cached))
        return result

    def query(self, start=None, end=None, limit=4000):
        end = float(time.time()*1000 if end is None else end)
        start = float(start if start is not None else end-30000)
        if not math.isfinite(start) or not math.isfinite(end) or start > end:
            raise ValueError("诊断时间范围无效")
        # 浮点墙时只用于图表过滤，边界舍入不可漏掉对应的整纳秒样本。
        lower = math.floor((start-self.offset)*1e6)-256
        upper = math.ceil((end-self.offset)*1e6)+256
        chunks, anchors, cutoff, version = self._window(lower, chart=True)
        rows = self._chart_window(chunks,anchors,version,max(lower,cutoff),upper,start,end,int(limit))
        return dict(fields=FIELDS, rows=rows,
                    start_ms=start, end_ms=end, retention_seconds=self.seconds, decimation="bucket_min_max")

    def fragment(self, anchor, *, final=False):
        origin = anchor["occurred_ns"]
        start, end = origin-_WINDOW_NS, origin+_WINDOW_NS
        stream = _stream(anchor)
        key = (*stream, _seq(anchor))
        # 窗口往外读取近邻周期，用序号核实落在两个 PDO 之间的边界。
        # 事件（如通道报警）可以只有故障锚点而不带目标周期。
        padding_ns = max(1_000_000_000, round((anchor.get("period_ms") or 0)*1e6))
        chunks, _, cutoff = self._window(start-padding_ns)
        with self.lock:
            cutoff = max(self.evicted_through, cutoff)
        stream_chunks = [c for c in chunks if c[2] == stream]
        next_connection = any(c[2][1] == stream[1] and c[2] != stream and c[0] > origin for c in chunks)
        watermark = max((chunk[1] for chunk in stream_chunks), default=None)
        samples = self._rows(stream_chunks, max(start-padding_ns, cutoff), end+padding_ns)
        # 按统一周期 ID 去重。未带序号的历史样本可显示，但不可证明片段连续。
        rows, seen = [], set()
        left_neighbor = right_neighbor = None
        for row in samples:
            if row[-1] < start:
                left_neighbor = row
                continue
            if row[-1] > end:
                right_neighbor = row
                break
            seq = row[10]
            if seq is not None:
                if seq in seen:
                    continue
                seen.add(seq)
            rows.append(row)
        seqs = sorted(seen)
        gaps = [[a+1,b-1] for a,b in zip(seqs, seqs[1:]) if b > a+1]
        known_missing = sum(last-first+1 for first,last in gaps)
        anchor_seen = key[-1] is not None and key[-1] in seen
        reached = watermark is not None and watermark >= end
        left_covered = bool(rows) and (rows[0][-1] == start or left_neighbor is not None and
                                       left_neighbor[10] is not None and left_neighbor[10]+1 == rows[0][10])
        right_covered = bool(rows) and (rows[-1][-1] == end or right_neighbor is not None and
                                        rows[-1][10] is not None and rows[-1][10]+1 == right_neighbor[10])
        schedule = _schedule_coverage(rows, left_neighbor if left_covered else None,
                                      right_neighbor if right_covered else None, start, end)
        if cutoff >= end:
            state = "expired"
        elif not reached:
            state = "incomplete" if final or next_connection else "collecting"
        elif gaps or schedule["schedule_status"] == "missing" or not (anchor_seen and left_covered and right_covered and len(seen) == len(rows)):
            state = "missing"
        elif schedule["schedule_status"] == "unknown":
            state = "incomplete"
        else:
            state = "complete"
        def view(first, last, subset):
            a, b = self.offset+first/1e6, self.offset+last/1e6
            return dict(fields=FIELDS, rows=_decimate(subset, a, b, 2000, {key}), start_ms=a, end_ms=b)
        chart = list(_chart_rows(rows))
        origin_ms = self.offset+origin/1e6
        return dict(fragment_state=state, before=view(start, origin, (r for r in chart if r[0] <= origin_ms)),
                    after=view(origin, end, (r for r in chart if r[0] > origin_ms)),
                    coverage=dict(start_ns=start, end_ns=end, watermark_ns=watermark,
                                  received_cycles=len(seen), expected_cycles=(seqs[-1]-seqs[0]+1)
                                  if seqs and left_covered and right_covered else None,
                                  missing_ranges=gaps, known_missing_cycles=known_missing,
                                  missing_cycles=known_missing if left_covered and right_covered else None,
                                  left_covered=left_covered, right_covered=right_covered, anchor_present=anchor_seen,
                                  **schedule))


@dataclass(frozen=True, slots=True)
class _ClipProgress:
    late_revision: int
    phase: int
    state: str


def _clip_due(origin, latest, revision, progress, retention_ns):
    """已具备故障前历史、锚点、后五秒水位时各保存一次；晚到的批次可再补。"""
    if latest < 0 or latest < origin-_WINDOW_NS:
        return False
    phase = int(latest >= origin) + int(latest >= origin+_WINDOW_NS)
    return (progress is None or phase > progress.phase or latest-retention_ns >= origin+_WINDOW_NS or
            phase == 2 and revision != progress.late_revision)


class ClipTracker:
    """按采样水位补齐故障片段。乱序补报可以修复已观察到的缺口。"""
    def __init__(self, history, journal, capacity=128):
        self.history, self.journal, self.capacity = history, journal, capacity
        self.pending = OrderedDict()
        self.lock, self.extraction = Lock(), Lock()

    def track(self, event_id, generation, anchor):
        anchor = dict(anchor)
        origin = anchor.get("occurred_ns", anchor.get("host_send_ns"))
        if origin is None or _seq(anchor) is None:
            self.journal.update(event_id, generation, fragment_state="missing", fragment_reason="缺少故障周期锚点")
            return
        anchor["occurred_ns"] = origin
        key = (*_stream(anchor), _seq(anchor))
        with self.lock:
            if self.journal.anchor_state(event_id, generation) == "stale":
                return
            self.history.pin(key, generation)
            self.pending[event_id] = (generation, anchor, None)
            if len(self.pending) > self.capacity:
                old, (gen, _, attempted) = self.pending.popitem(last=False)
                if attempted is None or attempted.state == "collecting":
                    self.journal.update(old, gen, fragment_state="incomplete", fragment_reason="待补全故障片段容量已满")

    def clear(self):
        """只清理旧代次。慢盘清空期间登记的新故障继续按水位收集。"""
        with self.lock:
            generation = self.journal.generation
            self.pending = OrderedDict((key, entry) for key, entry in self.pending.items() if entry[0] == generation)
            with self.history.lock:
                self.history.anchors = OrderedDict((key, gen) for key, gen in self.history.anchors.items() if gen == generation)
                self.history._anchor_revision += 1

    @property
    def ready(self):
        with self.lock:
            with self.history.lock:
                latest, revision = self.history.latest_ns, self.history.late_revision
            for event_id, (generation, anchor, attempted) in self.pending.items():
                state = self.journal.anchor_state(event_id, generation)
                if state == "stale" or state == "active" and _clip_due(
                        anchor["occurred_ns"], latest, revision, attempted, int(self.history.seconds*1e9)):
                    return True
            return False

    def advance(self, *, final=False):
        # 取消 asyncio 包装的任务不会终止已启动的提取线程；退出补全与它排队，
        # 不持登记锁，新的事件和清空仍能立即更新 pending。
        with self.extraction:
            self._advance(final)

    def _advance(self, final):
        with self.lock:
            entries = list(self.pending.items())
        with self.history.lock:
            latest, late_revision = self.history.latest_ns, self.history.late_revision
        for event_id, entry in entries:
            generation, anchor, attempted = entry
            origin = anchor["occurred_ns"]
            retention_ns = int(self.history.seconds*1e9)
            expired = latest-retention_ns >= origin+_WINDOW_NS
            state = self.journal.anchor_state(event_id, generation)
            if state == "clearing":
                continue
            if state == "active":
                if not final and not _clip_due(origin, latest, late_revision, attempted, retention_ns):
                    continue
                result = self.history.fragment(anchor, final=final)
                if attempted is not None and expired:
                    # 已保存的有缺口片段比已淘汰的内存数据更完整。
                    result = None if attempted.state in ("missing", "incomplete") else dict(fragment_state="expired")
            else:
                result = None
            with self.lock:
                if self.pending.get(event_id) is not entry:
                    continue
                if result is not None:
                    accepted = self.journal.update(event_id, generation, **result)
                    if not accepted and self.journal.anchor_state(event_id, generation) == "clearing":
                        continue
                if result is not None and not final and result["fragment_state"] in ("missing", "collecting", "incomplete"):
                    phase = int(latest >= origin) + int(latest >= origin+_WINDOW_NS)
                    progress = _ClipProgress(late_revision, phase, result["fragment_state"])
                    self.pending[event_id] = (generation, anchor, progress)
                else:
                    self.pending.pop(event_id)

    def finish(self):
        self.advance(final=True)


class Journal:
    def __init__(self, folder, *, capacity=256):
        self.folder = Path(folder)
        self.events = deque(maxlen=2000)
        self.capacity = max(1, int(capacity))
        self.queue = Queue(maxsize=self.capacity+1)  # 为清空屏障预留一个位置。
        self.counter = self.dropped = self.summary_revision = 0
        self.error = self.persistence_error = ""
        self.generation = uuid.uuid4().hex
        self.wall_offset_ms = time.time()*1000-time.perf_counter_ns()/1e6
        self.lock, self.disk_lock, self.clear_lock = RLock(), Lock(), Lock()
        self.closed = Event()
        self.locations, self.pending, self.event_generations = {}, {}, {}
        self.clear_cutoff = self.clear_bus = None
        try:
            self._probe_folder()
            self._restore()
        except OSError as exc:
            self.error = self.persistence_error = "诊断日志初始化失败："+str(exc)
        self.thread = Thread(target=self._writer, daemon=True, name="diagnostic-journal")
        self.thread.start()

    @staticmethod
    def _summary(record):
        summary = {k:record[k] for k in ("id","event_id","time","time_ms","category","severity","message","revision","bus_id","bus_name") if k in record}
        if not record.get("_update") or "fragment_state" in record:
            summary["fragment_state"] = record.get("fragment_state", "complete" if "before" in record or "after" in record else "none")
        return summary

    def _probe_folder(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        with TemporaryFile(dir=self.folder) as probe:
            probe.write(b"\0")
            probe.flush()

    def _files(self):
        return [p for p in self.folder.glob("events*.jsonl") if p.name == "events.jsonl" or p.name.startswith("events-")]

    def _remember(self, summary):
        self.summary_revision += 1
        if len(self.events) == self.events.maxlen:
            old = self.events[0]["event_id"]
            self.locations.pop(old, None)
            self.pending.pop(old, None)
            self.event_generations.pop(old, None)
        self.events.append(summary)
        self.event_generations[summary["event_id"]] = self.generation, summary["id"], summary.get("bus_id")

    def _restore(self):
        """只在内存保存摘要与磁盘偏移；大段周期数据在展开时读取。"""
        summaries = {}
        files = journal_files._ordered(self._files())
        for file in files:
            if time.time()-file.stat().st_mtime > 30*86400:
                continue
            with file.open("rb") as stream:
                while True:
                    offset, line = stream.tell(), stream.readline()
                    if not line:
                        break
                    try:
                        record = json.loads(line)
                        if not isinstance(record, dict):
                            raise ValueError("事件不是对象")
                        ident = record.get("event_id") or hashlib.sha256(line.rstrip()).hexdigest()
                        if record.get("_update"):
                            if ident in summaries:
                                summaries[ident].update(self._summary(record))
                                self.locations[ident].append((file,offset))
                            continue
                        record["event_id"] = ident
                        record.setdefault("revision", 1)
                        self.counter = max(self.counter, int(record["id"]))
                        if not isinstance(record["id"], int) or "category" not in record or "message" not in record:
                            raise ValueError("缺少事件摘要字段")
                        summaries[ident] = self._summary(record)
                        self.locations[ident] = [(file,offset)]
                        if len(summaries) > 2000:
                            oldest = next(iter(summaries))
                            del summaries[oldest]
                            self.locations.pop(oldest,None)
                    except (ValueError, TypeError, KeyError):
                        self.error = "部分诊断记录损坏，已跳过；其他记录仍可查看"
        for summary in summaries.values():
            if summary["fragment_state"] == "collecting":
                summary["fragment_state"] = "incomplete"
            self._remember(summary)

    def log(self, category, message, severity="info", **details):
        with self.lock:
            if "revision" in details:
                details["config_revision"] = details.pop("revision")
            self.counter += 1
            logged = time.perf_counter_ns()
            occurred = details.get("occurred_ns")
            event_ms = self.wall_offset_ms + (occurred if occurred is not None else logged)/1e6
            record = dict(details, id=self.counter,event_id=uuid.uuid4().hex,revision=1,journal_generation=self.generation,
                          time=datetime.fromtimestamp(event_ms/1000).astimezone().isoformat(timespec="milliseconds"),
                          time_ms=event_ms,monotonic_ns=logged,category=category,
                          severity=severity,message=message)
            summary = self._summary(record)
            self._remember(summary)
            self._enqueue(record, summary)
        return record

    def _enqueue(self, record, summary):
        # 调用方已持短锁。未入队的补丁只保留失败摘要，不积累在 pending 中。
        if self.closed.is_set() or self.queue.qsize() >= self.capacity:
            self.dropped += 1
            self.error = self.persistence_error = ("诊断写入者已关闭" if self.closed.is_set() else "诊断写入队列已满，部分记录未持久化")
            summary["persistence_state"] = "failed"
            return False
        self.queue.put_nowait(("write", record))
        self.pending.setdefault(record["event_id"], []).append(record)
        return True

    def anchor_state(self, ident, generation):
        with self.lock:
            known = self.event_generations.get(ident)
            if known is None or known[0] != generation:
                return "stale"
            if (self.clear_cutoff is not None and known[1] <= self.clear_cutoff and
                    (self.clear_bus is None or known[2] == self.clear_bus)):
                return "clearing"
            return "active"

    def update(self, ident, generation, **details):
        with self.lock:
            if self.anchor_state(ident, generation) != "active":
                return False
            summary = next((e for e in self.events if e["event_id"] == ident),None)
            record = dict(_update=True,event_id=ident,revision=summary.get("revision",1)+1,**details)
            if "bus_id" in summary:
                record["bus_id"] = summary["bus_id"]
            if summary.get("persistence_state") == "failed" or not self._enqueue(record, summary):
                return False
            summary.update(self._summary(record))
            self.summary_revision += 1
            return True

    def list(self, category=None, after=0, *, bus_id=None, limit=None):
        with self.lock:
            rows = (e for e in reversed(self.events) if e["id"] > after and
                    (not category or e["category"] == category) and (bus_id is None or e.get("bus_id") == bus_id))
            return [dict(e) for e in islice(rows,limit)][::-1]

    def export_logs(self, archive, bus_id=None):
        journal_files.export_logs(self, archive, bus_id)

    def detail(self, ident, generation=None):
        # 磁盘锁在状态锁之前取得，旋转/清空不能在按偏移读文件途中替换文件。
        with self.disk_lock:
            return self._read_detail(ident, generation)

    def _read_detail(self, ident, generation):
        with self.lock:
            if generation is not None and generation != self.generation:
                raise ValueError("诊断日志已清空，请刷新列表")
            summary = next((e for e in self.events if e["event_id"] == ident),None)
            if summary is None:
                raise KeyError("事件已过期或已清空")
            summary = dict(summary)
            generation = self.generation
            locations = tuple(self.locations.get(ident, ()))
            pending = tuple(self.pending.get(ident, ()))
        result = {}
        for file,offset in locations:
            try:
                with file.open("rb") as stream:
                    stream.seek(offset)
                    result.update(json.loads(stream.readline()))
            except (OSError,ValueError) as exc:
                raise OSError("事件详情读取失败："+str(exc)) from exc
        for patch in pending:
            result.update(patch)
        result.update(summary)
        result.pop("_update",None)
        with self.lock:
            if generation != self.generation:
                raise ValueError("诊断日志已清空，请刷新列表")
        return result

    def clear(self, bus_id=None):
        """写入屏障：不丢弃后续新事件，也不允许旧片段在清空后回填。"""
        with self.clear_lock:
            done, outcome = Event(), {}
            with self.lock:
                if self.closed.is_set():
                    raise OSError("诊断写入者已关闭")
                if self.clear_cutoff is not None:
                    raise OSError("诊断日志清空正在执行")
                cutoff = self.counter
                self.queue.put_nowait(("clear", cutoff, done, outcome))
                self.clear_cutoff = cutoff
                self.clear_bus = bus_id
                self.generation = uuid.uuid4().hex
            if not done.wait(15):
                raise OSError("等待诊断日志清空超时，请重新读取确认")
            if "error" in outcome:
                raise OSError(outcome["error"])
            return outcome

    def _clear_files(self):
        # 仅管理 events.jsonl / events-*.jsonl；其他日志和调试材料不属于此操作。
        files = self._files()
        moved = []
        try:
            for file in files:
                temporary = file.with_name(file.name+".clearing-"+uuid.uuid4().hex)
                file.rename(temporary)
                moved.append((file,temporary))
        except OSError:
            for original,temporary in reversed(moved):
                temporary.rename(original)
            raise
        error = ""
        for _,temporary in moved:
            try:
                temporary.unlink()
            except OSError as exc:
                error = "诊断日志已移出索引，磁盘文件删除失败："+str(exc)
        return len(files), error

    def _perform_clear(self, cutoff, done, outcome):
        try:
            self._probe_folder()
            bus = self.clear_bus
            if bus is None:
                count, error = self._clear_files()
            else:
                count, error = journal_files.remove_bus(self, bus), ""
            with self.lock:
                retained = deque(maxlen=self.events.maxlen)
                for event in self.events:
                    if event["id"] > cutoff or (bus is not None and event.get("bus_id") != bus):
                        retained.append(event)
                        continue
                    old = event["event_id"]
                    self.locations.pop(old, None)
                    self.pending.pop(old, None)
                    self.event_generations.pop(old, None)
                removed = len(self.events) - len(retained)
                self.events = retained
                self.summary_revision += 1
                if error:
                    self.error = self.persistence_error = outcome["error"] = error
                elif bus is None and not any(e.get("persistence_state") == "failed" for e in self.events):
                    self.error = self.persistence_error = ""
                outcome.update(generation=self.generation, files_removed=count if bus is None else 0,
                               files_filtered=count if bus is not None else 0, events_removed=removed, bus_id=bus)
        except Exception as exc:
            with self.lock:
                self.error = self.persistence_error = outcome["error"] = "诊断日志清空失败："+str(exc)
        finally:
            with self.lock:
                self.clear_cutoff = self.clear_bus = None
            done.set()

    def _append(self, target, record):
        if target.exists() and target.stat().st_size > 10*1024*1024:
            rotated = self.folder/f"events-{time.time_ns()}.jsonl"
            target.rename(rotated)
            with self.lock:
                for ident, locations in self.locations.items():
                    self.locations[ident] = [(rotated if p == target else p,offset) for p,offset in locations]
        encoded = (json.dumps(record,ensure_ascii=False,allow_nan=False)+"\n").encode("utf-8")
        with target.open("ab") as stream:
            offset = stream.tell()
            stream.write(encoded)
        return offset

    def _prune(self, target):
        files = sorted(self._files(), key=lambda p:p.stat().st_mtime, reverse=True)
        total = 0
        removed = set()
        for p in files:
            stat = p.stat()
            total += stat.st_size
            if p != target and (time.time()-stat.st_mtime > 30*86400 or total > 200*1024*1024):
                p.unlink()
                removed.add(p)
        if removed:
            with self.lock:
                for event in self.events:
                    ident = event["event_id"]
                    locations = self.locations.get(ident, [])
                    retained = [(p, offset) for p,offset in locations if p not in removed]
                    if len(retained) != len(locations):
                        self.locations[ident] = retained
                        event["detail_state"] = "expired"

    def _writer(self):
        target = self.folder/"events.jsonl"
        prune_at = 0
        while not self.closed.is_set() or not self.queue.empty():
            try:
                entry = self.queue.get(timeout=.1)
            except Empty:
                continue
            try:
                with self.disk_lock:
                    if entry[0] == "clear":
                        self._perform_clear(*entry[1:])
                        continue
                    _,record = entry
                    ident = record["event_id"]
                    offset = self._append(target, record)
                    with self.lock:
                        if ident in self.pending:
                            self.locations.setdefault(ident,[]).append((target,offset))
                    if time.monotonic() >= prune_at:
                        self._prune(target)
                        prune_at = time.monotonic()+60
            except Exception as exc:
                with self.lock:
                    self.error = self.persistence_error = f"诊断持久化失败（{type(exc).__name__}）：{exc}"
                    self.dropped += 1
                    if entry[0] == "write":
                        summary = next((e for e in self.events if e["event_id"] == ident), None)
                        if summary is not None:
                            summary["persistence_state"] = "failed"
            finally:
                if entry[0] == "write":
                    with self.lock:
                        patches = self.pending.get(ident)
                        if patches:
                            patches.pop(0)
                            if not patches:
                                self.pending.pop(ident, None)
                self.queue.task_done()

    def close(self, timeout=2):
        with self.lock:
            self.closed.set()
        self.thread.join(timeout)
        if self.thread.is_alive():
            with self.lock:
                self.error = self.persistence_error = "诊断写入者未在截止时间内退出，待写记录尚未确认"
            return False
        return True


class BoundedCSVWriter:
    """单个文件有且只有一个格式化/写入者。提交批次后调用方不再修改样本。"""
    def __init__(self, path, header, format_rows, *, capacity=64, metadata=None):
        self.path = Path(path)
        self.metadata = metadata
        self.finish_info = {"tail": "unknown"}
        self.rows_written = 0
        self.header = tuple(header)
        self.format_rows = format_rows
        self.queue = Queue(maxsize=max(1, int(capacity)))
        self.lock = Lock()
        self.stopping, self.finished = Event(), Event()
        self.error = ""
        self.dropped_samples = 0
        self.thread = Thread(target=self._run, name="csv-recording", daemon=True)
        self.thread.start()

    def submit(self, samples):
        with self.lock:
            if self.stopping.is_set():
                self.dropped_samples += len(samples)
                return False
            try:
                self.queue.put_nowait(tuple(samples))
            except Full:
                self.dropped_samples += len(samples)
                self.error = "CSV 写入队列已满，已停止接收并保留此前入队样本"
                self.stopping.set()
                return False
            return True

    def _describe(self, **result):
        path = self.path.with_suffix(".json")
        temporary = path.with_suffix(".json.tmp")
        try:
            temporary.write_text(json.dumps({**self.metadata, **result}, ensure_ascii=False,
                                             allow_nan=False, indent=2), encoding="utf-8")
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)

    def _run(self):
        batch, created = (), False
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("x", encoding="utf-8-sig", newline="") as stream:
                created = True
                if self.metadata:
                    self._describe(state="recording", tail="unknown")
                csv.writer(stream).writerow(self.header)
                while not self.stopping.is_set() or not self.queue.empty():
                    try:
                        batch = self.queue.get(timeout=.1)
                    except Empty:
                        continue
                    stream.write(self.format_rows(batch))
                    stream.flush()
                    self.rows_written += len(batch)
                    batch = ()
        except Exception as exc:
            with self.lock:
                self.stopping.set()
                self.error = f"CSV 未确认写入（{type(exc).__name__}）：{exc}"
                self.dropped_samples += len(batch)
                while not self.queue.empty():
                    self.dropped_samples += len(self.queue.get_nowait())
        finally:
            if self.metadata and created:
                try:
                    result = dict(self.finish_info, state="failed" if self.error else "complete",
                                  ended_at=datetime.now().astimezone().isoformat(), error=self.error,
                                  samples=self.rows_written, dropped_samples=self.dropped_samples)
                    if self.error:
                        result["tail"] = "unknown"
                    self._describe(**result)
                except Exception as exc:
                    self.error = self.error or f"录制说明未写入（{type(exc).__name__}）：{exc}"
            self.finished.set()

    def stop(self):
        with self.lock:
            self.stopping.set()

    def close(self, timeout=2):
        self.stop()
        if not self.finished.wait(timeout):
            with self.lock:
                self.error = self.error or "CSV 写入者未在截止时间内退出，文件尚未确认完成"
            return False
        return True
