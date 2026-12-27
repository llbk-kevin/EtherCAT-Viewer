"""诊断文件的范围快照。过滤旧片段时从磁盘追溯所属事件，不能依赖 2000 条摘要。"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


def _ordered(files):
    return sorted(files, key=lambda p: (p.name == "events.jsonl", p.stat().st_mtime_ns, p.name))


def _rows(file, limit, owners):
    with file.open("rb") as source:
        while source.tell() < limit:
            offset = source.tell()
            line = source.readline(limit - offset)
            if not line:
                raise OSError("日志快照在读取时被截断")
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
                ident = row.get("event_id") or hashlib.sha256(line.rstrip()).hexdigest()
                if not row.get("_update"):
                    owners[ident] = row.get("bus_id")
                bus = owners.get(ident, row.get("bus_id"))
            except (TypeError, ValueError, RecursionError):
                # 不能证明归属的旧行不跟随单总线导出或删除。
                ident, bus = None, None
            yield offset, line, ident, bus


def _snapshot(source, destination):
    # 同卷硬链接只固定文件对象。读取上限单独固定，后续追加不进入本次快照。
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


@contextmanager
def _capture(journal):
    with TemporaryDirectory(dir=journal.folder, prefix=".snapshot-") as scratch:
        captured = []
        with journal.disk_lock:
            for file in _ordered(journal._files()):
                copy = Path(scratch) / file.name
                _snapshot(file, copy)
                captured.append((copy, file.stat().st_size))
        yield captured


def export_logs(journal, archive, bus_id):
    owners = {}
    with _capture(journal) as files:
        for file, limit in files:
            with archive.open("日志/" + file.name, "w") as out:
                if bus_id is None:
                    with file.open("rb") as source:
                        while limit:
                            block = source.read(min(1024 * 1024, limit))
                            if not block:
                                raise OSError("日志快照在读取时被截断")
                            out.write(block)
                            limit -= len(block)
                else:
                    for _, line, _, owner in _rows(file, limit, owners):
                        if owner == bus_id:
                            out.write(line)


def remove_bus(journal, bus_id):
    """仅从串行写线程调用。先准备全部替换件，再提交，失败时按逆序恢复。"""
    owners, replacements, offsets = {}, [], {}
    with journal.lock:
        tracked = set(journal.locations)
    with TemporaryDirectory(dir=journal.folder, prefix=".filter-") as folder:
        for file in _ordered(journal._files()):
            stat = file.stat()
            filtered = Path(folder) / file.name
            removed = False
            with filtered.open("xb") as target:
                for offset, line, ident, owner in _rows(file, stat.st_size, owners):
                    if owner == bus_id:
                        removed = True
                        continue
                    if ident in tracked:
                        offsets[file, offset] = target.tell()
                    target.write(line)
            if removed:
                os.utime(filtered, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                backup = filtered.with_suffix(".previous")
                _snapshot(file, backup)
                replacements.append((file, filtered, backup))
        committed = []
        try:
            for file, filtered, backup in replacements:
                filtered.replace(file)
                committed.append((file, backup))
        except OSError:
            for original, backup in reversed(committed):
                backup.replace(original)
            raise
        with journal.lock:
            for ident, locations in journal.locations.items():
                journal.locations[ident] = [(path, offsets.get((path, pos), pos)) for path, pos in locations]
    return len(replacements)
