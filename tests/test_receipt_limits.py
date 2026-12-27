"""回执全部丢失时仍有界，未知不会被改写成执行失败。"""
import asyncio
from collections import OrderedDict
from queue import Queue
from types import SimpleNamespace

from fastapi import HTTPException,Request
import pytest

from viewer.requests import RequestLedger
from viewer.server import Command,commands,worker_request


def test_all_lost_receipts_keep_a_bounded_late_index_and_no_orphan_queries(monkeypatch):
    async def immediate_timeout(_future,timeout):raise TimeoutError()
    monkeypatch.setattr("viewer.server.asyncio.wait_for",immediate_timeout)
    async def check():
        service=SimpleNamespace(worker=SimpleNamespace(is_alive=lambda:True,current_scope=("r","bus","e")),pending={},late_receipts=OrderedDict(),
                                command_seq=0,status={"connection_epoch":"e"},run_id="r",emergency_seq=0,
                                settings=SimpleNamespace(data={"id":"bus"}),commands=SimpleNamespace(put_nowait=lambda _:None))
        earliest=None
        for _ in range(300):
            with pytest.raises(HTTPException) as exc:
                await worker_request(service,"zero",{},1)
            earliest=earliest or exc.value.receipt_future
            assert not service.pending and len(service.late_receipts)<=256
        assert len(service.late_receipts)==256
        assert earliest.done() and earliest.result()["outcome"]=="unknown"
        assert service.command_seq==600
    asyncio.run(check())


def test_late_unknown_is_never_reported_as_failed():
    async def check():
        ledger=RequestLedger()
        future=asyncio.get_running_loop().create_future()
        async def execute():
            error=HTTPException(504,"等待回执")
            error.receipt_future,error.worker_action=future,"set_output"
            raise error
        request=Command(id="1",sequence=1,action="set_output")
        with pytest.raises(HTTPException):await ledger.execute("page",request,execute,{"page"})
        future.set_result(dict(ok=False,outcome="unknown",error="worker restart"))
        assert ledger.query("page","1")["state"]=="unknown"
    asyncio.run(check())


def test_page_channel_id_selects_engineering_profile_and_preserves_unknown(monkeypatch):
    from viewer.calibration import validate_profile
    profile=validate_profile({"engineering":dict(enabled=True,voltage1=0,voltage2=10,value1=0,value2=100)})
    calls=[]
    async def request(_service,action,args,generation):
        calls.append(args)
        return dict(ok=False,outcome="unknown",error="回帧缺失")
    monkeypatch.setattr("viewer.server.worker_request",request)
    service=SimpleNamespace(clients={"page":None},controller="page",http_requests=RequestLedger(),generation=1,
                            worker=SimpleNamespace(current_scope=("run","bus","epoch")),emergency_seq=0,
                            status=dict(connection_epoch="epoch",channels={"ao":[dict(id="one"),dict(id="two")]}),
                            settings=SimpleNamespace(data={"channels":{"two":profile},
                                "topology":{"channels":{"ao":[dict(id="one"),dict(id="two")]}}}),heartbeat=lambda:None)
    incoming=Request(dict(type="http",query_string=b"",app=SimpleNamespace(state=SimpleNamespace(service=service)),
                          headers=[(b"host",b"127.0.0.1"),(b"origin",b"http://127.0.0.1"),(b"x-viewer-session",b"page")]))
    async def check():
        command=Command(id="physical",sequence=1,action="set_output",
                        args=dict(connection_epoch="epoch",channel_id="two",engineering=50,
                                  profile_review={key:profile[key] for key in ("calibration","engineering")}))
        with pytest.raises(HTTPException) as error:await commands(command,incoming)
        assert error.value.status_code==504 and error.value.detail["outcome"]=="unknown"
        assert calls[0]["voltage"]==5
        assert service.http_requests.query("page","physical")["state"]=="unknown"
    asyncio.run(check())
