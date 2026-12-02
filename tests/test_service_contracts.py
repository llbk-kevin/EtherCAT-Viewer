"""管理服务并发去重、生命周期进展及逐周期报警回归。"""
import asyncio
import multiprocessing as mp
import os
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from viewer.alarms import ChannelAlarms
from viewer.requests import RequestLedger
from viewer.supervision import TaskHealth, try_shared_write


def request(ident="one", sequence=1, value=0):
    return SimpleNamespace(id=ident,sequence=sequence,action="set_output",args={"voltage":value})


def test_concurrent_duplicates_share_the_same_execution_and_failed_result():
    async def check():
        ledger = RequestLedger()
        entered,release = asyncio.Event(),asyncio.Event()
        calls = []
        async def execute():
            calls.append(True)
            entered.set()
            await release.wait()
            raise HTTPException(409,"未获输出回执")
        first = asyncio.create_task(ledger.execute("page",request(),execute,{"page"}))
        await entered.wait()
        second = asyncio.create_task(ledger.execute("page",request(),execute,{"page"}))
        assert ledger.query("page","one")["state"] == "pending"
        release.set()
        answers = await asyncio.gather(first,second,return_exceptions=True)
        assert len(calls) == 1 and all(isinstance(x,HTTPException) for x in answers)
        assert ledger.query("page","one")["state"] == "failed"
        with pytest.raises(HTTPException) as conflict:
            await ledger.execute("page",request(value=2),execute,{"page"})
        assert conflict.value.detail == "命令 ID 已用于不同参数"
    asyncio.run(check())


def test_evicted_command_cannot_execute_again_and_cancelled_waiter_does_not_cancel_action():
    async def check():
        ledger = RequestLedger(capacity=1)
        release = asyncio.Event()
        calls = []
        async def execute():
            calls.append(True)
            await release.wait()
            return {"ok":True}
        waiter = asyncio.create_task(ledger.execute("page",request(),execute,{"page"}))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.gather(waiter,return_exceptions=True)
        assert ledger.query("page","one")["state"] == "pending"
        release.set()
        assert await ledger.execute("page",request(),execute,{"page"}) == {"ok":True}
        await ledger.execute("page",request("two",2),execute,{"page"})
        with pytest.raises(HTTPException) as error:
            await ledger.execute("page",request(),execute,{"page"})
        assert "过期" in error.value.detail and len(calls) == 2
    asyncio.run(check())


def test_full_command_ledger_does_not_block_emergency_and_duplicate_does_not_repeat_it():
    async def check():
        ledger = RequestLedger(capacity=1)
        blocker = asyncio.Event()
        calls=[]
        async def execute():
            await blocker.wait()
            return {"ok":True}
        task=asyncio.create_task(ledger.execute("page",request(),execute,{"page"}))
        await asyncio.sleep(0)
        with pytest.raises(HTTPException):
            await ledger.execute("page",request("zero",2),execute,{"page"},urgent=lambda:calls.append(True))
        with pytest.raises(HTTPException):
            await ledger.execute("page",request("zero",2),execute,{"page"},urgent=lambda:calls.append(True))
        assert calls==[True]
        blocker.set()
        await task
    asyncio.run(check())


def test_health_needs_all_tasks_even_when_no_output_is_owned():
    health=TaskHealth(timeout_ns=100)
    for name in health.tasks:health.progress(name,now_ns=1000)
    assert health.healthy(1050)
    health.progress("source_pump",now_ns=1090)
    assert not health.healthy(1101)
    assert set(health.failures(1101))=={"pump","supervise"}
    health.wait("supervise","NIC query",.001,now_ns=1100)
    health.progress("pump",now_ns=1100)
    assert health.healthy(1101)
    health.fail("pump",RuntimeError("stopped"))
    health.progress("pump",now_ns=1200)
    assert not health.healthy(1200)


def test_short_voltage_and_temperature_alarm_survive_same_batch_and_unknown_cycle():
    tracker=ChannelAlarms()
    channels={"ai":[{"id":"ai-1"}]}
    def sample(seq,flags,wkc=10):
        return dict(run_id="run",bus_id="bus",connection_epoch="e",session=1,seq=seq,
                    time_ns=seq*1_000_000,wkc=wkc,expected_wkc=10,flags=[flags],
                    typed=[dict(id="rtd",flags={"overrange":True,"error":True},valid=False,value=None)])
    events=[]
    for row in [sample(1,{}),sample(2,{"overrange":True}),sample(3,None,-1),sample(4,{})]:
        events.extend(tracker.observe(row,channels))
    voltage=[e for e in events if e['channel_id']=='ai-1']
    assert [e['restored'] for e in voltage]==[False,True]
    assert [e['cycle_seq'] for e in voltage]==[2,4]
    assert voltage[-1]['duration_ms']==2
    rtd=[e for e in events if e['channel_id']=='rtd']
    assert len(rtd)==1 and not rtd[0]['restored']


def test_new_connection_does_not_report_unknown_old_alarm_as_recovered():
    tracker=ChannelAlarms()
    row=dict(run_id="r",bus_id="b",connection_epoch="old",session=1,seq=1,time_ns=1,
             wkc=1,expected_wkc=1,flags=[{"overrange":True}])
    assert tracker.observe(row,{})
    row.update(connection_epoch="new",session=2,seq=2,time_ns=2,flags=[{}])
    assert tracker.observe(row,{})==[]


def hold_process_lock(shared, ready):
    shared.get_lock().acquire()
    ready.send(True)
    time.sleep(30)


def test_dead_child_semaphore_cannot_block_parent_and_new_generation_is_fresh():
    ctx=mp.get_context("spawn")
    value=ctx.Value("q",1)
    read,write=ctx.Pipe(False)
    child=ctx.Process(target=hold_process_lock,args=(value,write))
    child.start()
    try:
        assert read.poll(5) and read.recv()
        child.terminate()
        child.join(3)
        assert not child.is_alive()
        start=time.perf_counter()
        assert not try_shared_write(value,2)
        assert time.perf_counter()-start<.1
        replacement=ctx.Value("q",1)
        assert try_shared_write(replacement,2) and replacement.value==2
    finally:
        if child.is_alive():child.terminate();child.join(3)
        read.close();write.close()


@pytest.mark.skipif(os.name!="nt",reason="Windows 内核事件")
def test_windows_signal_can_be_shared_without_a_python_condition_lock():
    from viewer.signals import WindowsEvent
    import pickle
    original=WindowsEvent()
    other=pickle.loads(pickle.dumps(original))
    try:
        assert not original.is_set()
        other.set()
        assert original.wait(.1)
        original.clear()
        assert not other.is_set()
    finally:
        original.close();other.close()


def test_output_confirmation_becomes_unknown_but_retains_last_ack_on_worker_loss():
    from viewer.server import Service
    service=Service.__new__(Service)
    service.status=dict(wkc=10,ao=[.5],output_owners=["web"],
                        output_confirmation={"state":"acknowledged","last_ack":[.5],"last_ack_cycle":123})
    service.invalidate_worker_state("worker exited")
    assert service.status["wkc"] is None and service.status["output_owners"]==["locked"]
    assert service.status["output_confirmation"]["state"]=="unknown"
    assert service.status["output_confirmation"]["last_ack"]==[.5]


def test_recording_download_is_published_only_after_final_batch_finishes():
    from viewer.server import Service
    service=Service.__new__(Service)
    writer=SimpleNamespace(path=Path("completed.csv"),error="",finished=Event(),stop=lambda:None)
    service.csv_writer,service.recording,service.last_recording=writer,writer.path,None
    service.record_stop()
    assert service.recording_status()=="flushing" and service.last_recording is None
    writer.finished.set()
    assert service.recording_status()=="complete" and service.last_recording==writer.path


def test_unknown_http_result_can_expose_late_worker_receipt_without_reexecuting():
    async def check():
        ledger=RequestLedger()
        receipt=asyncio.get_running_loop().create_future()
        async def execute():
            error=HTTPException(504,"回执等待超时")
            error.receipt_future,error.worker_action=receipt,"set_output"
            raise error
        with pytest.raises(HTTPException):
            await ledger.execute("page",request(),execute,{"page"})
        assert ledger.query("page","one")["state"]=="unknown"
        receipt.set_result({"ok":True,"result":{"output_confirmation":{"state":"acknowledged"}}})
        result=ledger.query("page","one")
        assert result["state"]=="complete" and result["late"]
    asyncio.run(check())


def test_http_stale_epoch_is_rejected_and_old_claim_cannot_steal_management_again():
    from fastapi import Request
    from viewer.server import Command,commands
    service=SimpleNamespace(clients={"first":None,"second":None},controller="first",
                            status={"connection_epoch":"new"},http_requests=RequestLedger(),emergency_seq=0,
                            worker=SimpleNamespace(current_scope=("run","bus","new")),
                            heartbeat=lambda:None,can_authorize=lambda:True,
                            status_for=lambda token:{"controller":service.controller==token})
    def incoming(token):
        return Request(dict(type="http",query_string=b"",app=SimpleNamespace(state=SimpleNamespace(service=service)),
                            headers=[(b"host",b"127.0.0.1"),(b"origin",b"http://127.0.0.1"),(b"x-viewer-session",token.encode())]))
    async def check():
        with pytest.raises(HTTPException) as stale:
            await commands(Command(id="stale",sequence=1,action="bridge_authorize",args={"connection_epoch":"old"}),incoming("first"))
        assert stale.value.status_code==409
        old=Command(id="claim-first",sequence=2,action="claim",args={"takeover":True})
        await commands(old,incoming("first"))
        await commands(Command(id="claim-second",sequence=1,action="claim",args={"takeover":True}),incoming("second"))
        assert service.controller=="second"
        await commands(old,incoming("first"))
        assert service.controller=="second"
    asyncio.run(check())
