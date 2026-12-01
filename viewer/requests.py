"""HTTP 命令去重；已淘汰结果只报过期，绝不重新执行旧序号。"""
import asyncio
from collections import OrderedDict
import json

from fastapi import HTTPException


class RequestLedger:
    def __init__(self, capacity=256):
        self.capacity = capacity
        self.entries = OrderedDict()
        self.watermarks = {}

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
        if sequence <= self.watermarks.get(token,0):
            raise HTTPException(409,"命令序号已使用或结果已过期；不会重放动作")
        if urgent:
            # 独立保护标记只执行首次有效请求，不重放旧 ID；不受普通账本容量限制。
            urgent()
        while len(self.entries) >= self.capacity:
            completed = next((k for k,(_,task) in self.entries.items() if task.done()),None)
            if completed is None:
                if urgent:
                    self.watermarks[token] = sequence
                raise HTTPException(503,"未完成命令已达到上限，请查询原命令结果")
            self.entries.pop(completed)
        self.watermarks = {key:value for key,value in self.watermarks.items() if key in known_tokens or key == token}
        self.watermarks[token] = sequence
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
                if receipt and json.loads(entry[0])["action"] == getattr(error,"worker_action",None):
                    return dict(state="unknown" if receipt.get("outcome")=="unknown" else "complete" if receipt.get("ok") else "failed",response=receipt,late=True)
                return dict(state="unknown",error=getattr(error,"detail",str(error)),late_worker_receipt=receipt)
            return dict(state="failed",error=getattr(error,"detail",str(error)))
        return dict(state="complete",response=task.result())

    async def close(self):
        tasks = [task for _,task in self.entries.values() if not task.done()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
