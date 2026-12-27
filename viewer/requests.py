"""HTTP 命令去重；已淘汰结果只报过期，绝不重新执行旧序号。"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from weakref import ref
from collections import OrderedDict
import json
import time

from fastapi import HTTPException

from .contracts.state import status_order


_write_context = ContextVar("viewer_write_context", default=None)
# These HTTP operations are complete when the single native action completes.
# Configuration, topology and bridge operations still have local commit steps.
SINGLE_STEP_DEVICE_ACTIONS = frozenset({"set_output","wave","stop_wave","lock_channel","encoder_preset"})


class StaleWrite(ValueError):
    pass


class SupersededWrite(StaleWrite):
    def __init__(self, action, receipt):
        super().__init__("原操作已收到执行回执，管理页面、清零状态或连接代次随后改变")
        self.action = action
        self.receipt = receipt


@dataclass(frozen=True)
class WriteIntent:
    service: object
    scope: tuple
    emergency: int
    controller: str | None = None
    confirmed_action: str | None = None
    receipt: dict | None = None
    submit_before: float | None = None

    @classmethod
    def capture(cls, service, controller=None, *, submit_before=None):
        return cls(service, service.worker.current_scope, service.emergency_seq, controller, submit_before=submit_before)

    def check_submission(self, now):
        if self.submit_before is not None and now >= self.submit_before:
            raise ValueError("冷启动准入期限已结束，本次动作未投递")

    def check(self, service, *, scope=None):
        if (self.service is not service or self.emergency != service.emergency_seq
                or (self.scope if scope is None else scope) != service.worker.current_scope
                or self.controller is not None and service.controller != self.controller):
            if self.receipt is not None:
                raise SupersededWrite(self.confirmed_action,self.receipt)
            raise StaleWrite("连接代次、管理页面或清零状态已经改变，请重新提交")


@contextmanager
def bind_write(intent):
    marker = _write_context.set((ref(asyncio.current_task()), intent))
    try:
        yield
    finally:
        _write_context.reset(marker)


def check_write(service=None):
    bound = _write_context.get()
    # A persistent TCP listener or background pump must not inherit the web
    # command which happened to create its asyncio Task.
    if bound and bound[0]() is asyncio.current_task():
        bound[1].check(service if service is not None else bound[1].service)
        return bound[1]
    return None


def owned_zero(service):
    intent = check_write()
    service.critical_zero()
    if intent and intent.service is service:
        _write_context.set((ref(asyncio.current_task()), replace(intent, emergency=service.emergency_seq)))


def advance_write_scope(intent, scope):
    intent.check(intent.service, scope=scope)
    _write_context.set((ref(asyncio.current_task()), replace(intent, scope=scope)))


def remember_write_receipt(intent, action, answer):
    intent = replace(intent, confirmed_action=action, receipt=answer)
    _write_context.set((ref(asyncio.current_task()), intent))
    return intent


def update_worker_status(service, result):
    if result and result.get("connection_epoch") is not None:
        keys = ("run_id","bus_id","connection_epoch")
        scope = tuple(result.get(k) for k in keys)
        if scope == service.worker.current_scope:
            if scope == tuple(service.status.get(k) for k in keys):
                capture, known = status_order(result), status_order(service.status)
                if capture < known or capture == known and capture[1]:
                    return
                service.status.update(result)
            else:
                service.status = dict(result)
            # 回执携带的状态快照不能延长网页遥测的期限。
            check_telemetry = getattr(service,"check_ui_telemetry_timeout",None)
            if check_telemetry is not None:
                check_telemetry()


class RequestLedger:
    def __init__(self, capacity=256):
        self.capacity = capacity
        self.entries = OrderedDict()
        self.watermarks = {}
        self._urgent_slots = {}

    def end_authority(self, token):
        """A newly acquired management lease cannot use gaps from an older one."""
        self._urgent_slots.pop(token, None)

    async def execute(self, token, command, operation, known_tokens, urgent=None):
        sequence = command.sequence
        if type(sequence) is not int or sequence < 1:
            raise HTTPException(409,"命令缺少正整数序号，请刷新管理页面")
        try:
            payload = json.dumps(dict(sequence=sequence,action=command.action,args=command.args),
                                 ensure_ascii=False,sort_keys=True,allow_nan=False,separators=(",",":"))
        except (ValueError,TypeError) as exc:
            raise HTTPException(409,"命令参数必须是有限的 JSON 值") from exc
        key = token,command.id
        previous = self.entries.get(key)
        if previous is not None:
            if previous[0] != payload:
                raise HTTPException(409,"命令 ID 已用于不同参数")
            return await asyncio.shield(previous[1])
        highest = self.watermarks.get(token, 0)
        now = time.monotonic()
        gaps = self._urgent_slots.get(token, {})
        if sequence <= highest:
            # Only unused IDs skipped by a newer observation can signal protection.
            # Keep the ordinary watermark monotone, including after result eviction.
            if not urgent or gaps.get(sequence, 0) <= now:
                raise HTTPException(409,"命令序号已使用或结果已过期；不会重放动作")
        if urgent or command.action in {"arm","bridge_authorize","bridge_start","claim","connect","config_save"}:
            gaps = {}
        elif sequence > highest:
            gaps = {s:t for s,t in gaps.items() if s >= sequence-64 and t > now}
            for unused in range(max(highest + 1, sequence-64), sequence):
                gaps[unused] = now + 15
        if urgent:
            # 独立保护标记只执行首次有效请求，不重放旧 ID；不受普通账本容量限制。
            self.end_authority(token)
            urgent()
        while len(self.entries) >= self.capacity:
            completed = next((k for k,(_,task) in self.entries.items() if task.done()),None)
            if completed is None:
                if urgent:
                    self.watermarks[token] = max(highest, sequence)
                raise HTTPException(503,"未完成命令已达到上限，请查询原命令结果")
            self.entries.pop(completed)
        self.watermarks = {key:value for key,value in self.watermarks.items() if key in known_tokens or key == token}
        self.watermarks[token] = max(highest, sequence)
        self._urgent_slots = {k:v for k,v in self._urgent_slots.items() if k in self.watermarks}
        self._urgent_slots[token] = gaps
        task = asyncio.create_task(operation(),name=f"http-command:{command.id}")
        # 客户端超时后仍消费异常，按相同 ID 查询或重试得到同一个终态。
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        self.entries[key] = payload,task
        return await asyncio.shield(task)

    def query(self, token, ident):
        entry = self.entries.get((token,ident))
        if entry is None:
            return dict(state="expired_or_unknown")
        task = entry[1]
        if not task.done():
            return dict(state="pending")
        if task.cancelled():
            return dict(state="unknown",error="服务停止，结果未确认")
        error = task.exception()
        if error:
            if getattr(error,"status_code",None)==504:
                future = getattr(error,"receipt_future",None)
                receipt = future.result() if future is not None and future.done() and not future.cancelled() else None
                submitted = json.loads(entry[0])["action"]
                if receipt and submitted == getattr(error,"worker_action",None) and submitted in SINGLE_STEP_DEVICE_ACTIONS:
                    return dict(state="unknown" if receipt.get("outcome")=="unknown" else "complete" if receipt.get("ok") else "failed",response=receipt,late=True)
                if receipt and receipt.get("ok") and receipt.get("outcome")=="completed":
                    return dict(state="partial",response=receipt,confirmed_action=getattr(error,"worker_action",None),late=True)
                return dict(state="unknown",error=getattr(error,"detail",str(error)),late_worker_receipt=receipt)
            return dict(state="failed",error=getattr(error,"detail",str(error)))
        result = task.result()
        state = "partial" if isinstance(result,dict) and result.get("outcome")=="partial" else "complete"
        return dict(state=state,response=result)

    async def close(self):
        tasks = [task for _,task in self.entries.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
