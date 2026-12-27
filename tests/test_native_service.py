"""管理服务接入原生进程后的清零、租约与尾批职责。"""
import asyncio
import time
from collections import OrderedDict
from copy import deepcopy
from queue import Queue
from types import SimpleNamespace

import pytest

from viewer.server import Service, connect_outcome, worker_request
from viewer.supervision import TaskHealth


@pytest.fixture
def boot_service(monkeypatch):
    from viewer.bridge.config import preset
    from viewer.bridge.runtime import Bridge
    from viewer.requests import WriteIntent
    from viewer.server import BootCard

    service, _ = authority()
    channels = {"ai": [{"id":"input"}], "ao": [{"id":"output"}]}
    config = preset(channels, "fingerprint", "legacy", "bus")
    legacy = config["cards"][0]
    legacy.update(id="legacy", start_on_boot=True)
    extended = preset(channels, "fingerprint", "extended", "bus")["cards"][0]
    extended.update(id="extended", start_on_boot=True, ao_writable=[False])
    config["cards"].append(extended)
    model = SimpleNamespace(now=100., results={}, calls=[], listeners=[], events=[], occupied=set())
    monkeypatch.setattr("viewer.server.time",SimpleNamespace(monotonic=lambda:model.now,perf_counter_ns=time.perf_counter_ns))
    monkeypatch.setattr("viewer.bridge.runtime.local_addresses",lambda:["127.0.0.1"])
    class Listener:
        def close(self):
            self.closed = True
        async def wait_closed(self):
            pass
        async def start_serving(self):
            self.serving = True
    async def open_listener(_callback,_host,port,**_kwargs):
        if port in model.occupied:
            raise OSError("端口已占用")
        listener = Listener()
        listener.port,listener.serving,listener.closed = port,False,False
        model.listeners.append(listener)
        return listener
    monkeypatch.setattr("viewer.bridge.runtime.asyncio.start_server",open_listener)
    async def native(_service,action,args,_generation):
        if action == "bridge_setup":
            ident = args["cards"][0]["id"]
        elif action == "bridge_add":
            ident = args["definition"]["id"]
        else:
            ident = args["card"]
        model.calls.append((action,ident))
        responses = model.results.get((action,ident), [])
        if responses:
            outcome,error = responses.pop(0)
            return dict(ok=False,outcome=outcome,error=error,run_id="run",connection_epoch="epoch")
        return dict(ok=True,outcome="completed",result={})
    monkeypatch.setattr("viewer.server.worker_request",native)
    service.status = dict(connection="OP",ready=True,channels=channels,fingerprint="fingerprint",bus_id="bus")
    service.settings = SimpleNamespace(data={"id":"bus","bridge":config})
    service.bridge = Bridge(service.bridge_request,service.critical_zero,"bus")
    service.bridge.config = deepcopy(config)
    service.config_lock = asyncio.Lock()
    service.stopping = False
    service.journal.log = lambda *event:model.events.append(event)
    service.boot_scope = WriteIntent.capture(service, submit_before=130.)
    service.publish_intent = {c["id"]:BootCard(deepcopy(c)) for c in config["cards"]}
    return service,model


def test_cold_start_temporarily_rejected_first_card_retries_without_restarting_its_peer(boot_service):
    service,model = boot_service
    async def run():
        model.results["bridge_setup","legacy"] = [("rejected","等待通信连续正常 1 秒")]
        await service.publish_boot_cards()
        assert model.calls == [("bridge_setup","legacy"),("bridge_setup","extended")]
        assert model.listeners[0].closed and not model.listeners[0].serving
        assert model.listeners[1].serving and list(service.bridge.cards) == ["extended"]
        model.now += .2
        await service.publish_boot_cards()
        assert len(model.calls) == 2
        model.now += .1
        await service.publish_boot_cards()
        assert model.calls[-1] == ("bridge_add","legacy")
        assert set(service.bridge.cards) == {"legacy","extended"} and len(model.listeners)==3
        assert model.listeners[1].serving and not model.listeners[1].closed
        assert not service.publish_intent and not any(c.authorized for c in service.bridge.cards.values())
        assert any("已恢复" in e[1] for e in model.events)
    asyncio.run(run())


def test_cold_start_retries_only_authorization_for_an_existing_listener(boot_service):
    service,model = boot_service
    async def run():
        service.settings.data["bridge"]["cards"][0]["authorize_on_boot"] = True
        service.publish_intent["legacy"].config["authorize_on_boot"] = True
        model.results["bridge_authorize","legacy"] = [("rejected","等待输出看门狗回读确认")]
        await service.publish_boot_cards()
        await service.publish_boot_cards()
        assert not service.bridge.cards["legacy"].authorized
        model.now += 1
        await service.publish_boot_cards()
        assert service.bridge.cards["legacy"].authorized and not service.publish_intent
        assert model.calls == [("bridge_setup","legacy"),("bridge_add","extended"),("bridge_authorize","legacy"),("bridge_authorize","legacy")]
        assert len(model.listeners)==2 and not any(l.closed for l in model.listeners)
    asyncio.run(run())


def test_cold_start_zero_during_native_registration_discards_all_unfinished_boot_work(boot_service,monkeypatch):
    service,model = boot_service
    async def run():
        submitted,reply = asyncio.Event(),asyncio.Event()
        async def late_registration(_service,action,args,_generation):
            assert action=="bridge_setup" and args["cards"][0]["id"]=="legacy"
            submitted.set()
            await reply.wait()
            return dict(ok=True,outcome="completed",result={})
        monkeypatch.setattr("viewer.server.worker_request",late_registration)
        batch = asyncio.create_task(service.publish_boot_cards())
        await submitted.wait()
        service.critical_zero()
        reply.set()
        await batch
        assert not service.publish_intent and not service.bridge.cards
        assert len(model.listeners)==1 and model.listeners[0].closed and not model.listeners[0].serving
        service.manual_lock = False
        await service.publish_boot_cards()
        assert len(model.listeners)==1
    asyncio.run(run())


@pytest.mark.parametrize("timing", ["slow_address_lookup","expired_at_enqueue","late_ack","late_unknown"])
def test_cold_start_deadline_bounds_submission_and_preserves_late_receipt(boot_service,monkeypatch,timing):
    service,model = boot_service
    async def run():
        service.publish_intent.pop("extended")
        service.pending,service.late_receipts = {},OrderedDict()
        service.run_id,service.command_seq = "run",0
        model.now = 129.9
        def submit(command):
            model.calls.append((command["action"],model.now))
            model.now = 131.
            known = timing=="late_ack"
            receipt = dict(ok=known,outcome="completed" if known else "unknown",result={} if known else None,
                           error=None if known else "PDO 回执未知",run_id="run",connection_epoch="epoch")
            asyncio.get_running_loop().call_soon(service.pending[command["id"]].set_result,receipt)
        service.commands = SimpleNamespace(put_nowait=submit)
        monkeypatch.setattr("viewer.server.worker_request",worker_request)
        if timing=="slow_address_lookup":
            def slow_addresses():
                model.now = 131.
                return ["127.0.0.1"]
            monkeypatch.setattr("viewer.bridge.runtime.local_addresses",slow_addresses)
            service.worker.output_generation_floor = service.generation
        elif timing=="expired_at_enqueue":
            original = service.prepare_authorization
            async def prepare(outputs):
                await original(outputs)
                model.now = 130.
            service.prepare_authorization = prepare
        await service.publish_boot_cards()
        await service.publish_boot_cards()
        assert not service.publish_intent and not service.pending
        assert len(model.listeners)==1
        if timing in ("slow_address_lookup","expired_at_enqueue"):
            assert not model.calls and not service.bridge.cards
            assert any("未投递" in event[1] for event in model.events)
            if timing=="slow_address_lookup":
                assert service.generation==7
        else:
            assert model.calls==[("bridge_setup",129.9)]
        if timing=="late_ack":
            assert list(service.bridge.cards)==["legacy"] and model.listeners[0].serving
        else:
            assert not service.bridge.cards and model.listeners[0].closed and not model.listeners[0].serving
        if timing=="late_unknown":
            assert any("PDO 回执未知" in event[1] for event in model.events)
    asyncio.run(run())


@pytest.mark.parametrize("cause", ["unknown", "config", "port", "delete", "mapping", "boot_option", "zero", "epoch", "count", "deadline"])
def test_cold_start_never_replays_unknown_permanent_or_superseded_card(boot_service,cause):
    service,model = boot_service
    async def run():
        temporary = ("rejected","等待通信连续正常 1 秒")
        if cause == "port":
            model.occupied.add(service.settings.data["bridge"]["cards"][0]["port"])
        elif cause in ("unknown","config"):
            model.results["bridge_setup","legacy"] = [("unknown",temporary[1]) if cause=="unknown" else ("rejected","映射无效")]
        else:
            model.results["bridge_setup","legacy"] = [temporary]
        await service.publish_boot_cards()
        assert "extended" in service.bridge.cards and "legacy" not in service.bridge.cards
        if cause == "zero":
            service.critical_zero()
            service.manual_lock = False  # A later explicit unlock cannot resurrect boot work.
        elif cause == "epoch":
            service.worker.current_scope=("run","bus","new")
        elif cause == "delete":
            service.settings.data["bridge"]["cards"].pop(0)
        elif cause == "mapping":
            service.settings.data["bridge"]["cards"][0]["ao_writable"][0] = False
        elif cause == "boot_option":
            service.settings.data["bridge"]["cards"][0]["start_on_boot"] = False
        elif cause == "count":
            model.results["bridge_add","legacy"] = [temporary] * 10
        elif cause == "deadline":
            service.status["ready"] = False
            model.now = 130.
        for _ in range(12):
            await service.publish_boot_cards()
            model.now += 2
        assert not service.publish_intent and list(service.bridge.cards)==["extended"]
        assert model.calls.count(("bridge_add","legacy")) == (7 if cause=="count" else 0)
        assert model.calls.count(("bridge_setup","legacy")) == (0 if cause=="port" else 1)
        assert not service.bridge.cards["extended"].authorized
        if cause != "zero":
            assert any(len(e)>2 and e[2]=="error" and "legacy" in e[1] for e in model.events)
    asyncio.run(run())


def authority():
    obj=Service.__new__(Service)
    obj.generation=7
    obj.emergency_seq=0
    obj.authorization_lock=asyncio.Lock()
    obj.task_health=TaskHealth()
    obj.journal=SimpleNamespace(persistence_error='')
    obj.service_error=''
    obj.manual_lock=False
    obj.publish_intent=True
    writes=[]
    worker=SimpleNamespace(current_scope=("run","bus","epoch"),emergency_acknowledged=0,output_generation_floor=0,
                           is_alive=lambda:True,heartbeat=lambda gen,ns:writes.append((gen,ns)))
    worker.emergency=lambda:obj.emergency_seq+1
    obj.worker=worker
    return obj,writes


def test_zero_keeps_generation_until_native_ack_then_explicit_authorization_advances():
    async def scenario():
        obj,writes=authority()
        obj.critical_zero()
        assert obj.generation==7 and obj.emergency_seq==1 and obj.manual_lock and not obj.publish_intent
        task=asyncio.create_task(obj.prepare_authorization())
        await asyncio.sleep(.01)
        assert not task.done() and all(gen==7 for gen,_ in writes)
        obj.worker.output_generation_floor=7
        obj.worker.emergency_acknowledged=1
        await task
        assert obj.generation==8 and writes[-1][0]==8
        # 重新取得代次不自动解开人工锁，也不自动启动桥接。
        assert obj.manual_lock and not obj.publish_intent
        await obj.prepare_authorization()
        assert obj.generation==8
    asyncio.run(scenario())


def test_log_failure_blocks_output_grants_but_allows_read_only_bridge_setup():
    async def scenario():
        obj,_=authority()
        obj.journal.persistence_error='disk unavailable'
        with pytest.raises(ValueError,match='日志'):
            await obj.prepare_authorization()
        await obj.prepare_authorization(outputs=False)
        obj.task_health.fail('pump','stalled')
        with pytest.raises(ValueError):
            await obj.prepare_authorization(outputs=False)
    asyncio.run(scenario())


def test_unhealthy_service_does_not_refresh_native_lease_even_when_outputs_locked():
    obj,writes=authority()
    obj.heartbeat()
    assert writes[-1][1]>0
    obj.task_health.fail('source_pump','stopped')
    obj.heartbeat()
    assert writes[-1]==(7,None)


def test_status_only_and_retired_source_packets_do_not_fake_current_sample_progress():
    obj=Service.__new__(Service)
    scope=('run','bus','new')
    obj.worker=SimpleNamespace(current_scope=scope)
    obj.settings=SimpleNamespace(channel_profiles={})
    obj.source=Queue()
    seen=[]
    obj.bridge=SimpleNamespace(feed=lambda state,rows:seen.append((state,rows)))
    def packet(epoch,rows,retired=False):
        return dict(status=dict(run_id='run',bus_id='bus',connection_epoch=epoch,connection='OP'),samples=rows,retired=retired)
    obj.source.put(packet('old',[{'seq':1}]))
    obj.source.put(packet('new',[]))
    assert not obj.consume_source()
    assert len(seen)==1 and seen[0][1]==[]
    obj.source.put(packet('new',[{'seq':2}]))
    assert obj.consume_source()
    assert seen[-1][1][0]['consumed_ns']>0


@pytest.fixture
def ui_telemetry_service(tmp_path, monkeypatch):
    from viewer.settings import bus_defaults

    def fake_start(self):
        self.worker = SimpleNamespace(current_scope=("run","bus","old"),is_alive=lambda:True)
        self.events,self.results,self.source,self.telemetry = Queue(),Queue(),Queue(),Queue()

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr("viewer.server.time",SimpleNamespace(monotonic=lambda:clock.now,perf_counter_ns=time.perf_counter_ns))
    monkeypatch.setattr(Service,"start_worker",fake_start)
    monkeypatch.setattr("viewer.server.data_root",lambda:tmp_path)
    settings = SimpleNamespace(data=bus_defaults("bus"),channel_profiles={},error=None)
    journal = SimpleNamespace(log=lambda *args,**kwargs:None,list=lambda **kwargs:[],error=None,persistence_error=None)
    service = Service(settings,journal)
    return service,clock


def ui_packet(epoch, event_seq, *, connection="OP", session=1, sequence=0, with_sample=False):
    identity = dict(run_id="run",bus_id="bus",connection_epoch=epoch,session=session)
    state = dict(identity,connection=connection,period_ms=10,devices=[],zero="unknown",ready=bool(sequence),
                 event_seq=event_seq,cycle_seq=sequence,wkc=10 if sequence else None,expected_wkc=10,
                 channels={"ai":[],"ao":[],"typed":[]})
    rows = [dict(identity,seq=sequence,cycle_seq=sequence,mode="LIVE",period_ms=10,time_ns=time.perf_counter_ns(),
                 wkc=10,expected_wkc=10,raw=[],ai=[],valid=[],flags=[],ao=[],ao_valid=True,interval_ms=10,
                 roundtrip_ms=.25)] if with_sample else []
    return dict(status=state,samples=rows)


def test_page_observation_revision_precedes_queue_and_survives_compaction(ui_telemetry_service):
    import json
    from fastapi import Request
    from viewer.server import HELLO_MAX_BYTES, page_message, status as status_route

    service, clock = ui_telemetry_service
    service.worker.current_scope = ("run", "bus", "epoch")
    packet = ui_packet("epoch", 1, sequence=100, with_sample=True)
    packet["status"]["output_owners"] = ["web"]
    packet["status"]["status_revision"] = 9
    service.controller = "page"
    service.telemetry.put(packet)
    service.consume_worker_updates()
    queued = service.status_for("page", incremental=True)
    assert queued["connection"] == "OP" and queued["controller"] and queued["output_owners"] == ["web"]

    # Management ownership and host-observed stale state change without any new PDO.
    service.controller = None
    service.status["output_owners"][0] = "locked"
    clock.now += 5
    manager = SimpleNamespace(runtime=lambda _id: service)
    req = Request(dict(type="http", app=SimpleNamespace(state=SimpleNamespace(service=manager)),
                       headers=[(b"x-viewer-session", b"page")], query_string=b"bus_id=bus"))
    latest = json.loads(asyncio.run(status_route(req)).body)
    assert latest["page_revision"] > queued["page_revision"]
    assert latest["connection"] == "STALE" and not latest["ready"] and not latest["controller"]
    assert latest["status_revision"] == 9

    # A delayed/oversized frame keeps the revision captured before the GET.
    wire, _ = page_message("samples", dict(queued, output_owners=["x" * HELLO_MAX_BYTES]), iter(()), 0, incremental=True)
    reduced = json.loads(wire)["status"]
    assert reduced["page_revision"] == queued["page_revision"] and reduced["controller"]
    assert "output_owners" not in reduced and queued["output_owners"] == ["web"]


def test_late_status_and_same_revision_receipts_do_not_rewind_live_ui(ui_telemetry_service):
    from viewer.requests import update_worker_status

    service,clock = ui_telemetry_service
    service.worker.current_scope = ("run","bus","new")
    initial = ui_packet("new",83,sequence=100,with_sample=True)
    initial["status"].update(status_revision=10,output_owners=["web"],targets=[1])
    service.telemetry.put(initial)
    service.consume_worker_updates()
    assert service.last_update == 100

    clock.now = 100.5
    reply = dict(initial["status"],status_revision=11,cycle_seq=110,output_owners=["locked"],targets=[0])
    update_worker_status(service,reply)
    assert service.last_update == 100 and service.status["cycle_seq"] == 110
    update_worker_status(service,dict(reply,cycle_seq=100,wkc=None,targets=[1]))
    update_worker_status(service,dict(reply,output_owners=["web"],targets=[1]))
    update_worker_status(service,dict(reply,session=0,status_revision=12,targets=[1]))
    assert service.status["cycle_seq"] == 110 and service.status["wkc"] == 10
    assert service.status["targets"] == [0] and service.status["output_owners"] == ["locked"]

    earlier = ui_packet("new",83,sequence=101,with_sample=True)
    earlier["status"].update(status_revision=10,output_owners=["web"],targets=[1])
    service.telemetry.put(earlier)
    service.consume_worker_updates()
    assert service.status["targets"] == [0] and service.status["cycle_seq"] == 110
    assert service.last_update == 100.5 and service.recent[-1]["cycle_seq"] == 101

    clock.now = 101.2
    service.telemetry.put(dict(status=dict(reply,status_revision=13),samples=earlier["samples"]))
    service.consume_worker_updates()
    assert service.status["status_revision"] == 13 and service.last_update == 100.5
    clock.now = 101.51
    service.consume_worker_updates()
    assert service.status["connection"] == "STALE"
    update_worker_status(service,dict(reply,status_revision=13))
    assert service.status["connection"] == "STALE"

    advancing = ui_packet("new",84,sequence=111,with_sample=True)
    service.telemetry.put(dict(status=dict(reply,status_revision=13),samples=advancing["samples"]))
    service.consume_worker_updates()
    assert service.status["connection"] == "OP" and service.last_ui_cycle == 111


def test_consuming_queued_source_rechecks_native_terminal_capture(ui_telemetry_service):
    from viewer.native.service_runtime import NativeRuntime

    service,_ = ui_telemetry_service
    runtime = NativeRuntime("run",service.settings.data)
    service.worker, service.source = runtime, runtime.source
    old = ui_packet("run",83,sequence=100,with_sample=True)
    old["status"].update(status_revision=10,health="NORMAL",hardware_details=[],
                         output_confirmation={"state":"acknowledged"})
    runtime.view.adopt_status(old["status"])
    pdo = ui_packet("run",83,sequence=110,with_sample=True)["samples"][0]
    pdo.update(health="NORMAL",scheduled_seq=110,missed_slots=0,output_confirmation={"state":"acknowledged"},
               ordinary_output_confirmation={},last_exchange_confirmation={},safety_receipt=None)
    runtime._publish_source(runtime.current_scope,[pdo])
    assert service.consume_source() and service.bridge.status()["source"]["cycle_seq"] == 110
    runtime._publish_source(runtime.current_scope,[])
    assert not service.consume_source() and service.bridge.status()["source"]["cycle_seq"] == 110

    runtime._publish_source(runtime.current_scope,old["samples"])

    terminal = dict(old["status"],status_revision=11,cycle_seq=111,connection="FAULT",ready=False,wkc=None,
                    output_confirmation={"state":"unknown"})
    runtime.view.adopt_status(terminal)
    assert service.consume_source()
    observed = service.bridge.status()["source"]
    assert observed["connection"] == "FAULT" and observed["cycle_seq"] == 111
    assert not observed["live"] and observed["wkc"] is None and not observed["ready"]
    assert service.status["connection"] == "DISCONNECTED" and service.last_update == 0


def test_restarting_the_worker_does_not_relabel_the_old_status_watermark(tmp_path, monkeypatch):
    from viewer.native.service_runtime import NativeRuntime
    from viewer.requests import update_worker_status
    from viewer.settings import bus_defaults

    monkeypatch.setattr(NativeRuntime,"start",lambda _worker:None)
    monkeypatch.setattr("viewer.server.data_root",lambda:tmp_path)
    settings = SimpleNamespace(data=bus_defaults("bus"))
    service = Service(settings,SimpleNamespace(log=lambda *args,**kwargs:None))
    old_run = service.worker.current_scope[0]
    service.status.update(session=5,status_revision=500,cycle_seq=50)
    service.start_worker()
    run,bus,epoch = service.worker.current_scope
    assert old_run != run and service.status.get("status_revision") is None
    update_worker_status(service,dict(run_id=run,bus_id=bus,connection_epoch=epoch,session=0,status_revision=1,
                                      connection="DISCONNECTED",cycle_seq=0))
    assert service.status["status_revision"] == 1 and service.status["session"] == 0


@pytest.mark.parametrize("connecting_packet",[False,True])
def test_first_op_receipt_waits_for_current_ui_samples_even_when_bridge_is_live(ui_telemetry_service,connecting_packet):
    service,clock = ui_telemetry_service
    service.telemetry.put(ui_packet("old",12,session=0,sequence=40,with_sample=True))
    service.consume_worker_updates()
    assert [sample["seq"] for sample in service.recent] == [40]
    assert service.timing_summary["update_hz"] == 100
    service.worker.current_scope = ("run","bus","new")
    if connecting_packet:
        service.telemetry.put(ui_packet("new",18,connection="CONNECTING",session=0))
        service.consume_worker_updates()
    clock.now += 2
    op = ui_packet("new",20)
    service.operation = dict(state=connect_outcome(service,op["status"])[0])
    service.source.put(ui_packet("new",21,sequence=5,with_sample=True))
    assert service.consume_source()
    service.consume_worker_updates()

    assert service.operation["state"] == "done"
    assert service.status["connection"] == "OP" and service.status["cycle_seq"] == 0
    assert service.status["wkc"] is None and not service.status["ready"] and not service.recent
    assert service.timing_summary["update_hz"] is None
    source = service.bridge.status()["source"]
    assert source["live"] and source["cycle_seq"] == 5 and source["wkc"] == 10

    clock.now = 102.75
    service.telemetry.put(ui_packet("new",19,connection="CONNECTING",session=0))
    service.telemetry.put(ui_packet("old",100,session=0,sequence=99,with_sample=True))
    assert connect_outcome(service,ui_packet("old",101)["status"])[0] == "failed"
    assert connect_outcome(service,op["status"])[0] == "done"
    service.consume_worker_updates()
    assert service.status["connection"] == "OP" and not service.recent

    clock.now = 102.95
    service.telemetry.put(ui_packet("new",22))
    service.consume_worker_updates()
    assert service.status["connection"] == "OP"

    clock.now = 103.01
    service.source.put(ui_packet("new",23,sequence=85,with_sample=True))
    assert service.consume_source() and service.bridge.status()["source"]["live"]
    service.consume_worker_updates()
    assert service.status["connection"] == "STALE" and service.status["cycle_seq"] == 0


def test_only_an_advancing_ui_pdo_extends_the_op_telemetry_deadline(ui_telemetry_service):
    from viewer.buses import BusManager
    from viewer.requests import update_worker_status

    service,clock = ui_telemetry_service
    service.worker.current_scope = ("run","bus","new")
    service.telemetry.put(ui_packet("new",10))  # Automatic connection has no foreground connect receipt.
    service.consume_worker_updates()
    clock.now = 100.75
    service.telemetry.put(ui_packet("new",11,sequence=13,with_sample=True))
    service.consume_worker_updates()
    clock.now = 101.25
    service.consume_worker_updates()
    assert service.status["connection"] == "OP" and service.status["cycle_seq"] == 13

    clock.now = 101.5
    duplicate = ui_packet("new",12,sequence=13,with_sample=True)
    duplicate["samples"].extend(ui_packet("old",12,sequence=999,with_sample=True)["samples"])
    duplicate["samples"].extend(ui_packet("new",12,session=0,sequence=1000,with_sample=True)["samples"])
    service.telemetry.put(duplicate)
    service.consume_worker_updates()
    clock.now = 101.76
    service.operation = dict(state="running")
    hub = BusManager.__new__(BusManager)
    hub.runtimes = {"bus":service}
    service.hub = hub
    assert service.status_for("")["connection"] == "STALE"

    update_worker_status(service,ui_packet("new",12,sequence=13)["status"])
    assert service.status["connection"] == "STALE"
    snapshot = service.status_for("")
    assert snapshot["connection"] == "STALE" and not snapshot["ready"] and snapshot["wkc"] is None
    assert snapshot["buses"][0]["connection"] == "STALE" and snapshot["buses"][0]["wkc"] is None
    assert snapshot["operation"]["state"] == "running"

    service.telemetry.put(ui_packet("new",13,sequence=14,with_sample=True))
    service.consume_worker_updates()
    assert service.status["connection"] == "OP" and service.status["cycle_seq"] == 14


def http_service():
    from fastapi import Request
    from viewer.requests import RequestLedger
    service,_ = authority()
    service.clients = {"page": None}
    service.controller = "page"
    service.http_requests = RequestLedger()
    service.status = {"connection_epoch":"epoch"}
    service.status_for = lambda _token: dict(service.status)
    service.journal.log = lambda *_args,**_kw: None
    service.known_sessions = {"page"}
    service.config_lock = asyncio.Lock()
    req = Request(dict(type="http", app=SimpleNamespace(state=SimpleNamespace(service=service)),
                       headers=[(b"host",b"localhost"),(b"origin",b"http://localhost"),(b"x-viewer-session",b"page")]))
    return service,req


def test_http_route_rejects_private_commands_before_admission_and_routes_public_bridge_actions(monkeypatch):
    import json
    from viewer.server import app
    async def scenario():
        service,_=http_service()
        monkeypatch.setattr(app.state,"service",service,raising=False)
        native=[]
        async def unexpected(*args):
            native.append(args)
            raise AssertionError("private native operation was reached")
        monkeypatch.setattr("viewer.server.worker_request",unexpected)
        public=[]
        async def authorize(card):
            public.append(card)
        service.bridge=SimpleNamespace(authorize=authorize)
        async def post(action,args):
            messages=[]
            body=json.dumps(dict(id="ui-request",sequence=1,action=action,args=args)).encode()
            sent=False
            async def receive():
                nonlocal sent
                if sent:
                    await asyncio.Event().wait()
                sent=True
                return dict(type="http.request",body=body,more_body=False)
            async def send(message):
                messages.append(message)
            await app(dict(type="http",http_version="1.1",method="POST",scheme="http",path="/api/commands",
                           root_path="",query_string=b"",server=("127.0.0.1",80),client=("127.0.0.1",1234),
                           headers=[(b"host",b"127.0.0.1"),(b"origin",b"http://127.0.0.1"),
                                    (b"x-viewer-session",b"page"),(b"content-type",b"application/json")]),receive,send)
            return messages[0]["status"]
        private=("configure","runtime_config","bridge_setup","bridge_add","bridge_claim","bridge_release",
                 "bridge_disable","bridge_remove","bridge_output","bridge_table","bridge_rate","runtime_fault",
                 "link_fault","web_presence","command_result","counter_clear","counter_preset","other")
        for action in private:
            assert await post(action,{"connection_epoch":"epoch"})==403
        assert await post("zero",{"internal":True})==403
        assert not native and not service.http_requests.entries and service.emergency_seq==0
        assert await post("bridge_authorize",{"connection_epoch":"epoch","card":"A"})==200
        assert public==["A"] and not native
    asyncio.run(scenario())


def test_http_authorization_cannot_cross_a_second_zero_while_waiting_for_the_first(monkeypatch):
    from fastapi import HTTPException
    from viewer.server import Command, commands
    async def scenario():
        service,request = http_service()
        sent = []
        async def deliver(_service,action,_args,gen):
            sent.append((action,gen))
            return dict(ok=True,result={})
        monkeypatch.setattr("viewer.server.worker_request",deliver)
        service.critical_zero()
        def arm(n):
            return Command(id=f"arm{n}",sequence=n,action="arm",args={"connection_epoch":"epoch"})
        old = asyncio.create_task(commands(arm(1),request))
        while not service.authorization_lock.locked():
            await asyncio.sleep(0)
        service.critical_zero()
        service.worker.output_generation_floor=7
        service.worker.emergency_acknowledged=2
        with pytest.raises(HTTPException) as rejected:
            await old
        assert rejected.value.status_code==409 and not sent and service.generation==7
        assert (await commands(arm(2),request))["ok"]
        assert sent==[("arm",8)] and not service.manual_lock
    asyncio.run(scenario())


def test_first_http_admission_precedes_the_scheduled_operation():
    from fastapi import HTTPException
    from viewer.server import Command, commands
    async def scenario():
        service,request=http_service()
        old=asyncio.create_task(commands(Command(id="queued",sequence=1,action="arm",
            args={"connection_epoch":"epoch"}),request))
        # The ledger schedules execute_command after this already-enqueued callback.
        asyncio.get_running_loop().call_soon(service.critical_zero)
        with pytest.raises(HTTPException) as rejected:
            await old
        assert rejected.value.status_code==409 and service.generation==7
        assert service.http_requests.query("page","queued")["state"]=="failed"
    asyncio.run(scenario())


@pytest.mark.parametrize("multi_step",[False,True])
def test_completed_native_receipt_survives_a_later_zero_without_replaying(multi_step):
    from viewer.server import Command, commands
    async def scenario():
        service,request=http_service()
        service.run_id="run"
        service.command_seq=0
        service.commands=Queue()
        service.pending={}
        service.late_receipts=OrderedDict()
        service.settings=SimpleNamespace(data={"id":"bus"})
        if multi_step:
            async def edit(_changes,_approved):
                await service.bridge_request("runtime_config",{})
                await service.bridge_request("configure",{})
                pytest.fail("a later write continued after the zero")
            service.apply_settings=edit
        action="apply_settings" if multi_step else "encoder_preset"
        args={"changes":[]} if multi_step else {"channel_id":"CNT","value":81}
        command=Command(id="known",sequence=1,action=action,args=dict(args,connection_epoch="epoch"))
        handling=asyncio.create_task(commands(command,request))
        while service.commands.empty():
            await asyncio.sleep(0)
        native=service.commands.get_nowait()
        service.critical_zero()
        receipt=dict(id=native["id"],run_id="run",connection_epoch="epoch",command_id=native["command_id"],
                     ok=True,outcome="completed",result={"counter":{"actual":81}} if not multi_step else {"applied":True})
        service.pending[native["id"]].set_result(receipt)
        result=await handling
        assert result["receipt"]==receipt and result["confirmed_action"]==native["action"]
        assert result["outcome"]==("partial" if multi_step else "superseded")
        assert service.manual_lock and service.commands.empty()
        queried=service.http_requests.query("page","known")
        assert queried["response"]==result and queried["state"]==("partial" if multi_step else "complete")
        assert await commands(command,request)==result and service.commands.empty()
    asyncio.run(scenario())


@pytest.mark.parametrize("action",["apply_settings","bridge_authorize"])
def test_user_write_waiting_on_a_lock_keeps_the_original_worker_epoch(action):
    from fastapi import HTTPException
    from viewer.server import Command, commands
    async def scenario():
        service,request=http_service()
        gate = service.config_lock if action=="apply_settings" else service.authorization_lock
        entered=asyncio.Event()
        if action=="apply_settings":
            apply=service.apply_settings
            async def edit(*args):
                entered.set()
                return await apply(*args)
            service.apply_settings=edit
            args={"changes":[],"approved":[]}
        else:
            async def authorize(ident):
                entered.set()
                return await service.bridge_request("bridge_authorize",dict(card=ident))
            service.bridge=SimpleNamespace(authorize=authorize)
            args={"card":"card"}
        async with gate:
            old=asyncio.create_task(commands(Command(id="old",sequence=1,action=action,
                args=dict(args,connection_epoch="epoch")),request))
            await entered.wait()
            service.worker.current_scope=("run","bus","replacement")
            # A cached status may still advertise the old ring.
            assert service.status["connection_epoch"]=="epoch"
        with pytest.raises(HTTPException) as rejected:
            await old
        assert rejected.value.status_code==409
    asyncio.run(scenario())


def test_late_status_cannot_replace_the_current_scope_and_connect_advances_only_its_own_intent():
    from viewer.requests import WriteIntent, bind_write, check_write, update_worker_status
    from viewer.server import worker_request
    async def scenario():
        service,_ = http_service()
        service.worker.is_alive=lambda:True
        service.run_id="run"
        service.settings=SimpleNamespace(data={"id":"bus"})
        service.commands=Queue()
        service.command_seq=0
        service.pending={}
        service.late_receipts=OrderedDict()
        async def receiver():
            while service.commands.empty():
                await asyncio.sleep(0)
            req=service.commands.get_nowait()
            service.worker.current_scope=("run","bus","replacement")
            status=dict(run_id="run",bus_id="bus",connection_epoch="replacement",connection="OP")
            assert req["connection_epoch"]=="epoch"
            service.pending[req["id"]].set_result(dict(ok=True,result=status,run_id="run",
                connection_epoch="epoch",command_id=req["command_id"]))
        with bind_write(WriteIntent.capture(service)):
            recv=asyncio.create_task(receiver())
            answer=await worker_request(service,"connect",{},7)
            await recv
            assert check_write(service).scope==("run","bus","replacement")
            update_worker_status(service,answer["result"])
        old_status=dict(run_id="run",bus_id="bus",connection_epoch="epoch",connection="FAULT")
        update_worker_status(service,old_status)
        assert service.status["connection_epoch"]=="replacement" and service.status["connection"]=="OP"
        service.status.update(event_seq=7,cycle_seq=12)
        update_worker_status(service,dict(answer["result"],event_seq=7,cycle_seq=10,connection="REVIEW"))
        assert service.status["connection"]=="OP" and service.status["cycle_seq"]==12
        wait=asyncio.create_task(worker_request(service,"web_presence",{"present":True},7))
        while service.commands.empty():
            await asyncio.sleep(0)
        req=service.commands.get_nowait()
        service.worker.current_scope=("run","bus","third")
        service.status.update(connection_epoch="third",connection="CONNECTING")
        service.pending[req["id"]].set_result(dict(ok=True,result=answer["result"]))
        assert (await wait)["result"]["connection_epoch"]=="replacement"
        assert service.status["connection_epoch"]=="third" and service.status["connection"]=="CONNECTING"
    asyncio.run(scenario())


def test_tcp_session_task_does_not_inherit_listener_creation_authority():
    from viewer.requests import WriteIntent, bind_write, check_write
    async def scenario():
        service,_=http_service()
        resume=asyncio.Event()
        async def session():
            await resume.wait()
            assert check_write(service) is None
            await service.prepare_authorization()
        with bind_write(WriteIntent.capture(service,"page")):
            task=asyncio.create_task(session())
        service.critical_zero()
        service.controller="next-page"
        service.worker.emergency_acknowledged=service.emergency_seq
        service.worker.output_generation_floor=7
        resume.set()
        await task
        assert service.generation==8
    asyncio.run(scenario())


@pytest.mark.parametrize(("connection","issues","outcome","message"),[
    ("OP",[],"done","已进入 OP"),
    ("REVIEW",[],"review","核对并确认拓扑"),
    ("REVIEW",["从站 5 EL3104：SDO 0x1A04:02 size/WKC mismatch"],"failed","0x1A04:02"),
    ("FAULT",[],"failed","链路超时"),
])
def test_connect_operation_uses_native_state_and_scan_evidence(monkeypatch,connection,issues,outcome,message):
    from viewer.server import BootCard
    async def scenario():
        service,_=http_service()
        service.connection_scope,service.connection_session = service.worker.current_scope,None
        service.op_telemetry_scope = None
        service.operation_task=None
        service.bridge=SimpleNamespace(active=False)
        service.status.update(connection="DISCONNECTED")
        service.stopping=False
        config={"revision":3,"hardware":{"interface":"adapter"},
                "startup":{"auto_connect":True},"faults":{"auto_reconnect":True}}
        service.settings=SimpleNamespace(data=config,save=lambda value,revision:value)
        service.spawn_task=lambda aw,name:asyncio.create_task(aw,name=name)
        monkeypatch.setattr("viewer.server.check_adapter",lambda _:None)
        actions=[]
        async def request(action,args):
            actions.append(action)
            if action=="connect":
                return dict(run_id="run",bus_id="bus",connection_epoch="epoch",connection=connection,
                            reason="链路超时" if connection=="FAULT" else "",
                            topology={"issues":issues},ready=False,event_seq=5)
        service.bridge_request=request
        service.publish_intent = {"card":BootCard({"id":"card"})}
        service.boot_scope = None
        await service.begin_connect("adapter",boot_cards=service.publish_intent)
        await service.operation_task
        assert actions==["disconnect","configure","connect"]
        assert service.status["connection"]==connection and not service.status["ready"]
        assert service.operation["state"]==outcome and message in service.operation["message"]
        if connection=="OP":
            assert list(service.publish_intent)==["card"] and service.boot_scope.scope==service.worker.current_scope
            assert 29 < service.boot_scope.submit_before - time.monotonic() <= 30
        else:
            assert not service.publish_intent and service.boot_scope is None
        if issues:
            assert "重新扫描" in service.operation["message"] and service.status["topology"]["issues"]==issues
    asyncio.run(scenario())


@pytest.mark.parametrize("finish",["new_samples","complete","missing","unknown","worker_exit","same_fault","same_disconnect"])
def test_recording_flushes_retired_tail_even_if_new_scope_never_produces_samples(tmp_path,monkeypatch,finish):
    import csv
    from viewer.settings import bus_defaults
    def fake_start(self):
        self.worker=SimpleNamespace(current_scope=("run","bus","old"),is_alive=lambda:True)
        self.events,self.results,self.telemetry=Queue(),Queue(),Queue()
    monkeypatch.setattr(Service,"start_worker",fake_start)
    monkeypatch.setattr("viewer.server.data_root",lambda:tmp_path)
    logged=[]
    service=Service(SimpleNamespace(data=bus_defaults("bus")),
                    SimpleNamespace(log=lambda *args,**kwargs:logged.append((args,kwargs))))
    service.status.update(connection="OP",channels={"ai":[],"ao":[]},ao=[])
    service.record_start()
    path=service.recording
    same=finish in ("same_fault","same_disconnect")
    service.worker.current_scope=("run","bus","old" if same else "new")
    def packet(epoch,connection,numbers):
        identity=dict(run_id="run",bus_id="bus",connection_epoch=epoch)
        state=dict(identity,session=1,connection=connection,period_ms=1,devices=[],wkc=3,expected_wkc=3,zero="unknown",
                   channels={"ai":[],"ao":[],"typed":[]})
        rows=[dict(identity,cycle_seq=n,seq=n,time_ns=time.perf_counter_ns(),session=1,mode="LIVE",wkc=None,
                   expected_wkc=3,raw=[],ai=[],valid=[],flags=[],ao=[],ao_valid=False,period_ms=1,
                   interval_ms=None,roundtrip_ms=None) for n in numbers]
        return dict(status=state,samples=rows,retired=epoch!=service.worker.current_scope[2])
    try:
        if finish=="same_disconnect":
            from fastapi import Request
            from viewer.server import Command,commands
            service.heartbeat=lambda:None
            service.worker.emergency=lambda:service.emergency_seq+1
            service.clients={"page":asyncio.Queue(maxsize=16)}
            service.controller="page"
            service.status_for=lambda _token,**_options:dict(service.status)
            async def complete(_service,action,_args,_generation):
                assert action=="disconnect" and service.recording==path
                return dict(ok=True,outcome="completed",result=packet("old","DISCONNECTED",[])["status"])
            monkeypatch.setattr("viewer.server.worker_request",complete)
            request=Request(dict(type="http",app=SimpleNamespace(state=SimpleNamespace(service=service)),
                                 headers=[(b"host",b"127.0.0.1"),(b"origin",b"http://127.0.0.1"),(b"x-viewer-session",b"page")]))
            answer=asyncio.run(commands(Command(id="disconnect",sequence=1,action="disconnect"),request))
            assert answer["ok"] and service.recording==path
        service.telemetry.put(packet(service.worker.current_scope[2],"FAULT" if finish=="same_fault" else "DISCONNECTED",[]))
        service.consume_worker_updates()
        assert service.recording==path
        tail=packet("old","DISCONNECTED",[20,21])
        if same or finish in ("complete","missing","unknown"):
            tail["retired_scope_drained"]="complete" if same else finish
        service.telemetry.put(tail)
        if finish=="new_samples":
            service.telemetry.put(packet("new","OP",[1,2]))
        elif not same:
            service.telemetry.put(packet("new","FAULT" if finish=="worker_exit" else "REVIEW",[]))
        if finish=="worker_exit":
            service.worker.is_alive=lambda:False
        service.consume_worker_updates()
        assert service.recording is None and service.record_stop_reason
        assert any(kw.get("new_scope")==service.worker.current_scope for _,kw in logged)
        assert logged[-1][1]["drain_state"]==("complete" if same else "unknown" if finish=="worker_exit" else finish)
    finally:
        service.csv_writer.close(2)
    assert service.recording_status()=="complete"
    with path.open(encoding="utf-8-sig",newline="") as stream:
        assert [(r["connection_epoch"],r["seq"]) for r in csv.DictReader(stream)]==[("old","20"),("old","21")]
