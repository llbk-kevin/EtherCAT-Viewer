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
        self.worker=SimpleNamespace(join=lambda *_:None,is_alive=lambda:False)
        self.operation_task=None
        self.background_tasks=set()
        self.csv_writer=None
        self.fault_clips=SimpleNamespace(finish=lambda:None)
        self.bridge=SimpleNamespace(active=False,stop=self.bridge_stop)
        self.config_lock=asyncio.Lock()

    async def bridge_stop(self,*_args,**_kwargs):pass
    async def bridge_request(self,action,args):return {"zero":"confirmed"}
    def record_stop(self):pass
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
        current=deepcopy(scanned)
        current["startup"]["auto_connect"]=True
        current["bridge"]=preset(current["topology"]["channels"],current["topology"]["fingerprint"],"legacy","default")
        current["bridge"]["cards"][0]["port"]=16001
        first=next(iter(current["channels"]))
        current["channels"][first]["name"]="扫描之后修改"
        runtime.settings.save(current,current["revision"])
        async def confirm(*_args):return dict(bus_config=deepcopy(scanned),connection="REVIEW")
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
