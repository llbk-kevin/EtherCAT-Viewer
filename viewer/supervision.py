"""管理服务的有界任务健康；独立于 AO 授权和浏览器是否存在。"""
from dataclasses import dataclass
import time


def try_shared_write(shared, value):
    """父进程不能等待被强杀的子进程遗留的 multiprocessing 锁。"""
    lock = shared.get_lock()
    if not lock.acquire(False):
        return False
    try:
        target = shared.get_obj()
        if isinstance(value,(tuple,list)):
            target[:] = value
        else:
            target.value = value
        return True
    finally:
        lock.release()


@dataclass
class Progress:
    last_ns: int
    deadline_ns: int
    failure: str = ""
    waiting: str = ""


class TaskHealth:
    def __init__(self, names=("pump", "source_pump", "supervise"), timeout_ns=1_000_000_000):
        self.timeout_ns = timeout_ns
        now = time.perf_counter_ns()
        self.tasks = {name: Progress(now, now + timeout_ns) for name in names}
        self.closing = False

    def progress(self, name, now_ns=None):
        now = time.perf_counter_ns() if now_ns is None else now_ns
        row = self.tasks[name]
        if not row.failure:
            row.last_ns, row.deadline_ns, row.waiting = now, now + self.timeout_ns, ""

    def wait(self, name, reason, seconds, now_ns=None):
        if not 0 < seconds <= 30:
            raise ValueError("关键任务等待必须在 0–30 秒内")
        now = time.perf_counter_ns() if now_ns is None else now_ns
        row = self.tasks[name]
        if not row.failure:
            row.last_ns, row.deadline_ns, row.waiting = now, now + int(seconds * 1e9), reason

    def fail(self, name, error):
        self.tasks[name].failure = str(error) or type(error).__name__

    def failures(self, now_ns=None):
        now = time.perf_counter_ns() if now_ns is None else now_ns
        return {name: row.failure or (f"任务未在期限内取得进展：{row.waiting or '正常循环'}" if now > row.deadline_ns else "")
                for name, row in self.tasks.items()
                if row.failure or now > row.deadline_ns}

    def healthy(self, now_ns=None):
        return not self.closing and not self.failures(now_ns)

    def snapshot(self):
        errors = self.failures()
        return {name: dict(last_progress_ns=row.last_ns, deadline_ns=row.deadline_ns,
                          waiting=row.waiting, error=errors.get(name, ""))
                for name, row in self.tasks.items()}
