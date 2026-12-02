"""从实际 HTTP 处理入口验证总线替换，不依赖 EtherCAT 硬件。"""
import asyncio
from copy import deepcopy
from threading import Event
from types import SimpleNamespace

from fastapi import Request
from fastapi import HTTPException
import pytest

from viewer.buses import BusManager
from viewer.server import Command, commands
from viewer.supervision import TaskHealth


class ModelRuntime:
    def __init__(self, settings, journal, hub):
        self.settings,self.journal,self.hub=settings,journal,hub
        self.http_requests=hub.http_requests
        self.status=dict(connection="DISCONNECTED",connection_epoch="epoch",desired_connected=False)
        self.task_health=TaskHealth()
        self.stop=Event()
        self.emergency_seq=0
        self.worker=SimpleNamespace(current_scope=("run",settings.data["id"],"epoch"),
                                    join=lambda *_:None,is_alive=lambda:False,stop=self.stop.set)
        self.operation_task=None
        self.background_tasks=set()
        self.csv_writer=None
        self.fault_clips=SimpleNamespace(finish=lambda:None)
        self.bridge=SimpleNamespace(active=False,stop=self.bridge_stop)
        self.config_lock=asyncio.Lock()

    async def bridge_stop(self,*_args,**_kwargs):pass
    async def bridge_request(self,action,args):return {"zero":"confirmed"}
    def record_stop(self):pass
    def drain_tail(self):pass
    def critical_zero(self):pass
    def heartbeat(self):pass
    def status_for(self,_token):return self.status


def incoming(manager):
    return Request(dict(type="http",query_string=b"",app=SimpleNamespace(state=SimpleNamespace(service=manager)),
                        headers=[(b"host",b"127.0.0.1"),(b"origin",b"http://127.0.0.1"),(b"x-viewer-session",b"manager")]))


def test_http_remove_and_import_keep_the_manager_command_ledger_alive(tmp_path,monkeypatch):
    from viewer.settings import bus_defaults,stored_bus
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    monkeypatch.setattr("viewer.buses.data_root",lambda:tmp_path)
    async def check():
        manager=BusManager(ModelRuntime)
        manager.start_runtime=lambda _runtime:None
        manager.clients={"manager":None}
        manager.known_sessions={"manager"}
        manager.claim("manager")
        primary=next(iter(manager.runtimes))
        data=manager.settings.data
        data["buses"].append(stored_bus(bus_defaults("second")))
        manager.settings.save(data,data["revision"])
        manager.add_runtime("second")
        for runtime in manager.runtimes.values():runtime.clients=manager.clients
        try:
            remove=Command(id="remove",sequence=1,action="bus_remove",args=dict(bus_id="second",connection_epoch="epoch"))
            result=await asyncio.wait_for(commands(remove,incoming(manager)),2)
            assert result["ok"] and "second" not in manager.runtimes
            assert manager.http_requests.query("manager","remove")["state"]=="complete"
            document=manager.settings.data
            document["buses"][0]["name"]="导入后的总线"
            edit=Command(id="import",sequence=2,action="config_save",args=dict(bus_id=primary,connection_epoch="epoch",
                         config=document,revision=document["revision"]))
            result=await asyncio.wait_for(commands(edit,incoming(manager)),2)
            assert result["ok"] and manager.settings.data["buses"][0]["name"]=="导入后的总线"
            assert manager.http_requests.query("manager","import")["state"]=="complete"
        finally:
            await manager.close()
    asyncio.run(check())


def test_confirm_topology_does_not_overwrite_config_saved_after_scan(tmp_path,monkeypatch):
    from test_configuration import service,configuration
    from viewer.bridge.config import preset
    async def check():
        runtime=service(tmp_path,monkeypatch,configuration())
        scanned=deepcopy(runtime.settings.data)
        runtime.status.update(topology=deepcopy(scanned["topology"]),interface=scanned["hardware"]["interface"])
        current=deepcopy(scanned)
        current["startup"]["auto_connect"]=True
        current["bridge"]=preset(current["topology"]["channels"],current["topology"]["fingerprint"],"legacy","default")
        current["bridge"]["cards"][0]["port"]=16001
        first=next(iter(current["channels"]))
        current["channels"][first]["name"]="扫描之后修改"
        runtime.settings.save(current,current["revision"])
        async def confirm(_action,args):
            assert args["config"]["startup"]["auto_connect"]
            assert args["config"]["channels"][first]["name"]=="扫描之后修改"
            return dict(bus_config=deepcopy(args["config"]),connection="REVIEW")
        runtime.bridge_request=confirm
        manager=BusManager.__new__(BusManager)
        manager.lock=asyncio.Lock()
        manager.runtimes={"default":runtime}
        await manager.manage_command("confirm_topology",dict(bus_id="default",fingerprint=scanned["topology"]["fingerprint"]),"manager")
        saved=runtime.settings.data
        assert saved["startup"]["auto_connect"]
        assert saved["bridge"]["cards"][0]["port"]==16001
        assert saved["channels"][first]["name"]=="扫描之后修改"
    asyncio.run(check())


def test_confirm_topology_native_receipt_is_partial_until_settings_are_saved(tmp_path,monkeypatch):
    from queue import Queue
    from collections import OrderedDict
    from test_configuration import configuration,service
    from viewer.requests import RequestLedger
    async def check():
        runtime=service(tmp_path,monkeypatch,configuration())
        del runtime.bridge_request
        manager=BusManager.__new__(BusManager)
        manager.lock=asyncio.Lock()
        manager.runtimes={"default":runtime}
        manager.known_sessions={"manager"}
        runtime.clients={"manager":None}
        runtime.controller="manager"
        runtime.http_requests=RequestLedger()
        runtime.command_seq=0
        runtime.commands=Queue()
        runtime.pending={}
        runtime.late_receipts=OrderedDict()
        runtime.run_id="run"
        runtime.worker.current_scope=("run","default","epoch")
        runtime.worker.is_alive=lambda:True
        runtime.status.update(connection="REVIEW",connection_epoch="epoch")
        writes=[]
        monkeypatch.setattr(runtime.settings,"save",lambda *args:writes.append(args))
        command=Command(id="confirm",sequence=1,action="confirm_topology",args=dict(bus_id="default",
                        connection_epoch="epoch",fingerprint=runtime.status["topology"]["fingerprint"]))
        task=asyncio.create_task(commands(command,incoming(manager)))
        async with asyncio.timeout(1):
            while runtime.commands.empty():
                await asyncio.sleep(0)
        req=runtime.commands.get_nowait()
        runtime.critical_zero()
        receipt=dict(ok=True,outcome="completed",result=dict(runtime.status),run_id="run",
                     connection_epoch="epoch",command_id=req["command_id"])
        runtime.pending[req["id"]].set_result(receipt)
        result=await task
        assert not result["ok"] and result["outcome"]=="partial" and result["receipt"]==receipt
        assert not writes and runtime.http_requests.query("manager","confirm")["state"]=="partial"
    asyncio.run(check())


def test_delete_save_failure_restarts_locked_runtime_and_allows_retry(tmp_path,monkeypatch):
    from viewer.settings import bus_defaults,stored_bus
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    monkeypatch.setattr("viewer.buses.data_root",lambda:tmp_path)
    async def check():
        manager=BusManager(ModelRuntime)
        manager.start_runtime=lambda _:None
        manager.clients={"manager":None}
        manager.known_sessions={"manager"}
        manager.claim("manager")
        document=manager.settings.data
        document["buses"].append(stored_bus(bus_defaults("second")))
        manager.settings.save(document,document["revision"])
        old=manager.add_runtime("second")
        for runtime in manager.runtimes.values():runtime.clients=manager.clients
        save=manager.settings.save
        failures=[True]
        def sometimes_fail(*args):
            if failures.pop() if failures else False:raise OSError("disk busy")
            return save(*args)
        manager.settings.save=sometimes_fail
        try:
            with pytest.raises(HTTPException):
                await commands(Command(id="delete-failed",sequence=1,action="bus_remove",
                                       args=dict(bus_id="second",connection_epoch="epoch")),incoming(manager))
            replacement=manager.runtimes["second"]
            assert old.stop.is_set() and replacement is not old
            assert not replacement.stop.is_set() and not replacement.task_health.closing and replacement.manual_lock
            assert "second" in {b["id"] for b in manager.settings.data["buses"]}
            answer=await commands(Command(id="delete-retry",sequence=2,action="bus_remove",
                                         args=dict(bus_id="second",connection_epoch="epoch")),incoming(manager))
            assert answer["ok"] and "second" not in manager.runtimes
        finally:
            await manager.close()
    asyncio.run(check())


def test_timeout_stop_drains_after_termination_before_csv_close(monkeypatch):
    trace=[]
    tail=[]
    warnings=[]
    class DelayedWorker:
        pid=123
        alive=True
        def stop(self):
            trace.append("stop")
        def join(self,timeout):
            if "terminate" in trace:
                tail.extend(["last-sample","unknown-receipt"])
                self.alive=False
        def is_alive(self):
            return self.alive
        def terminate(self):
            trace.append("terminate")
    async def bridge_stop(*_args,**_kwargs):
        pass
    def drain():
        assert not worker.is_alive()
        trace.extend(tail)
    worker=DelayedWorker()
    runtime=SimpleNamespace(task_health=TaskHealth(),worker=worker,operation_task=None,
        bridge=SimpleNamespace(stop=bridge_stop),background_tasks=set(),drain_tail=drain,
        record_stop=lambda:trace.append("record-stop"),csv_writer=SimpleNamespace(close=lambda _:trace.append("csv-close")),
        fault_clips=SimpleNamespace(finish=lambda:None))
    manager=BusManager.__new__(BusManager)
    manager.runtimes={"bus":runtime}
    manager.tasks={}
    monkeypatch.setattr("viewer.buses.log_stop",lambda name,**kw:warnings.append((name,kw)))
    asyncio.run(manager.close_runtime("bus"))
    assert trace==["stop","terminate","last-sample","unknown-receipt","record-stop","csv-close"]
    assert warnings[0][1]["zero"]=="unknown"


def test_websocket_reload_restores_management_on_each_bus_and_preserves_explicit_takeover():
    from starlette.websockets import WebSocketDisconnect
    from viewer.server import websocket

    class Socket:
        def __init__(self, manager, resume=None, bus_id=None):
            self.app=SimpleNamespace(state=SimpleNamespace(service=manager))
            self.headers={"origin":"http://localhost","host":"localhost"}
            self.query_params={"resume":resume,"bus_id":bus_id}
            self.input=asyncio.Queue()
            self.accepted=asyncio.Event()
            self.hello=asyncio.get_running_loop().create_future()
            self.task=asyncio.create_task(websocket(self))
        async def accept(self):
            self.accepted.set()
        async def send_text(self,data):
            import json
            message=json.loads(data)
            if message["kind"]=="hello":
                self.hello.set_result(message)
        async def send_json(self,message):
            pass
        async def receive_text(self):
            message=await self.input.get()
            if message is None:
                raise WebSocketDisconnect(1000)
            return message
        async def disconnect(self):
            self.input.put_nowait(None)
            await self.task

    async def scenario():
        manager=BusManager.__new__(BusManager)
        manager.clients,manager.viewer_drops={},{}
        manager.page_hiding,manager.known_sessions=set(),set()
        manager.controller=None
        manager.runtimes={}
        background=[]
        async def presence(_present):
            pass
        def spawn(aw,_name):
            background.append(asyncio.create_task(aw))
        for ident in ("first","second"):
            runtime=SimpleNamespace(controller=None,recent=[{"bus_id":ident,"seq":1}],presence=presence,spawn_task=spawn)
            runtime.status_for=lambda token,bus=runtime,ident=ident: {"controller":bus.controller==token,"bus_id":ident}
            manager.runtimes[ident]=runtime
        page=Socket(manager,bus_id="second")
        hello=await page.hello
        token=hello["token"]
        assert hello["status"]["controller"] and all(r.controller==token for r in manager.runtimes.values())
        assert hello["bus_id"]==hello["status"]["bus_id"]==hello["samples"][0]["bus_id"]=="second"
        assert hello["status_url"]=="/api/status?bus_id=second"

        # Old socket closes first, as in the normal browser refresh path.
        for _ in range(3):
            await page.disconnect()
            page=Socket(manager,token,"removed-bus")
            hello=await page.hello
            assert hello["token"]==token and hello["status"]["controller"]
            assert hello["status"]["bus_id"]==hello["samples"][0]["bus_id"]=="first"
            assert all(r.controller==token for r in manager.runtimes.values())

        # The new HELLO may arrive before the old pagehide. Its eventual
        # disconnect, or another pagehide from that old socket, cannot detach the replacement.
        old,page=page,Socket(manager,token)
        await page.accepted.wait()
        assert not page.hello.done()
        old.input.put_nowait("pagehide")
        assert (await page.hello)["token"]==token
        old.input.put_nowait("pagehide")
        await old.disconnect()
        assert token in manager.clients and token not in manager.page_hiding

        duplicate=Socket(manager,token)
        second=await duplicate.hello
        assert second["token"]!=token and not second["status"]["controller"]
        manager.claim(second["token"])
        await page.disconnect()
        page=Socket(manager,token)
        assert not (await page.hello)["status"]["controller"]
        assert all(r.controller==second["token"] for r in manager.runtimes.values())
        await page.disconnect()
        await duplicate.disconnect()
        await asyncio.gather(*background)
    asyncio.run(asyncio.wait_for(scenario(),3))


def test_websocket_hello_replays_a_bounded_suffix_of_original_samples():
    import json
    from viewer.server import HELLO_MAX_BYTES, HELLO_MAX_SAMPLES, hello_message
    notes="测量记录"*1000
    rows=[{"cycle_seq":i,"notes":notes,"wkc":None if i%7==0 else 10} for i in range(1,3001)]
    status={"bus_id":"bus","controller":True,"diagnostic":{"notes":"诊断"*20_000}}
    wire=hello_message("resume-token",status,reversed(rows),len(rows))
    hello=json.loads(wire)
    count=hello["replay"]["returned"]
    assert len(wire.encode("utf-8"))<=HELLO_MAX_BYTES
    assert 0<count<HELLO_MAX_SAMPLES and hello["samples"]==rows[-count:]
    assert hello["status"]==status and hello["status_complete"]
    assert hello["replay"]==dict(available=3000,returned=count,max_message_bytes=HELLO_MAX_BYTES,
                                 max_samples=HELLO_MAX_SAMPLES)
    tiny=[{"cycle_seq":i} for i in range(3000)]
    hello=json.loads(hello_message("token",status,reversed(tiny),3000))
    assert hello["samples"]==tiny[-HELLO_MAX_SAMPLES:]


def test_websocket_hello_keeps_resume_identity_and_explains_oversized_status_or_sample():
    import json
    from viewer.server import HELLO_MAX_BYTES,hello_message
    status=dict(bus_id="总线 A",controller=True,connection_epoch="epoch",ready=False,
                diagnostic={"details":"大"*HELLO_MAX_BYTES})
    wire=hello_message("token",status,iter([{"oversized":"大"*HELLO_MAX_BYTES},{"cycle_seq":1}]),2)
    hello=json.loads(wire)
    assert len(wire.encode("utf-8"))<=HELLO_MAX_BYTES
    assert hello["token"]=="token" and hello["samples"]==[] and hello["replay"]["available"]==2
    assert hello["status_complete"] is False and hello["status"]["controller"] and not hello["status"]["ready"]
    assert hello["status"]["connection_epoch"]=="epoch" and "diagnostic" not in hello["status"]
    assert hello["status_url"].startswith("/api/status?bus_id=")


def test_websocket_live_frame_bounds_exact_fit_and_reports_page_only_omissions():
    import json
    from viewer.server import HELLO_MAX_BYTES,page_message
    scope=dict(bus_id="bus",run_id="run",connection_epoch="epoch",session=1,config_revision=4)
    base,_=page_message("samples",scope,iter([{"s":""}]),1,incremental=True)
    message={"s":"x"*(HELLO_MAX_BYTES-len(base.encode("utf-8")))}
    wire,omitted=page_message("samples",scope,iter([message]),1,incremental=True)
    decoded=json.loads(wire)
    assert len(wire.encode("utf-8"))==HELLO_MAX_BYTES and omitted==0
    assert decoded["samples"]==[message] and decoded["status_incremental"] and not decoded["status_complete"]

    status=dict(scope,source_drops=2,controller=True,ready=True,bridge={"notes":"大"*HELLO_MAX_BYTES})
    wire,omitted=page_message("samples",status,iter([message,message]),2,viewer_drops=8)
    decoded=json.loads(wire)
    assert len(wire.encode("utf-8"))<=HELLO_MAX_BYTES and omitted==2
    assert not decoded["status_complete"] and not decoded["status_incremental"]
    assert decoded["viewer_drops"]==10 and decoded["status"]["config_revision"]==4
    assert decoded["status"]["ready"] and decoded["status"]["controller"]
    assert "connection_epoch=epoch" in decoded["status_url"]


def test_http_status_rejects_old_scope_and_oversize_without_changing_state(monkeypatch):
    import json
    from viewer.server import status as get_status

    image=dict(bus_id="bus",run_id="run",connection_epoch="epoch",session=1,detail="中文"*64)
    runtime=SimpleNamespace(status=image,status_for=lambda token:dict(image,controller=token=="manager"))
    manager=SimpleNamespace(runtime=lambda _bus:runtime)
    request=incoming(manager)
    request.scope["query_string"]=b"bus_id=bus&run_id=run&connection_epoch=epoch&session=1"
    response=asyncio.run(get_status(request))
    assert response.headers["cache-control"]=="no-store" and json.loads(response.body)["controller"]

    monkeypatch.setattr("viewer.server.STATUS_MAX_BYTES", 128)
    with pytest.raises(HTTPException) as size_error:
        asyncio.run(get_status(request))
    assert size_error.value.status_code==413
    image["connection_epoch"]="new"
    with pytest.raises(HTTPException) as old_scope:
        asyncio.run(get_status(request))
    assert old_scope.value.status_code==409
