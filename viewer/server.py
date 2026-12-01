import asyncio
from collections import deque, OrderedDict
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime
import csv
import io
import json
import multiprocessing as mp
from pathlib import Path
from queue import Empty, Full
import secrets
import time
import uuid
import zipfile

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .bridge.runtime import Bridge
from .bridge.config import local_addresses, validate_config
from .calibration import two_point, engineering_voltage
from .console import BusConsole, console_message, log_stop
from .diagnostics import History, Journal, ClipTracker, BoundedCSVWriter
from .alarms import ChannelAlarms
from .supervision import TaskHealth, try_shared_write
from .requests import RequestLedger
from .signals import process_event
from .hardware import adapters
from .paths import data_root
from .settings import Settings, BusSettings, validate_bus as validate
from .configuration import SettingError, get_value, make_plan, merge_cards
from .system import login_status, set_login, open_config_directory
from .timing import TimingWindow
from .worker import run_worker

STATIC = Path(__file__).resolve().parent/"static"


class Command(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    action: str
    args: dict = Field(default_factory=dict)
    sequence: int = Field(default=0,ge=0,strict=True)


def csv_rows(samples):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    for s in samples:
        writer.writerow([s["seq"],s["time_ns"],s["mode"],s["wkc"],s["expected_wkc"],*s["raw"],*s["ai"],
                         *s["valid"],*(json.dumps(f) for f in s["flags"]),*s["ao"],s["ao_valid"],s["period_ms"],
                         s["interval_ms"],s["roundtrip_ms"],s.get("host_send_ns"),s.get("host_return_ns"),
                         *s.get("engineering",[]),*s.get("ao_engineering",[]),s.get("bus_id",""),json.dumps(s.get("typed",[]),ensure_ascii=False),
                         s.get("run_id"),s.get("connection_epoch"),s.get("cycle_seq",s.get("seq")),
                         json.dumps(s.get("output_confirmation"),ensure_ascii=False),s.get("planned_ns"),s.get("finished_ns"),
                         s.get("published_ns"),s.get("consumed_ns"),s.get("scheduled_seq"),s.get("missed_slots",0)])
    return stream.getvalue()


class Service:
    def __init__(self, settings=None, journal=None, hub=None):
        self.hub = hub
        self.ctx = mp.get_context("spawn")
        self.lease,self.stop = self.ctx.Array("q",2),process_event(self.ctx)
        self.emergency,self.cleanup_done = self.ctx.Value("q",0),process_event(self.ctx)
        self.health_lease = self.ctx.Value("q",time.perf_counter_ns())
        self.emergency_seq = 0
        self.stopping = False
        self.task_health = TaskHealth()
        self.background_tasks = set()
        self.service_error = ""
        self.settings = settings if settings is not None else Settings()
        self.config_lock = asyncio.Lock()
        self.status = dict(mode="LIVE",connection="DISCONNECTED",health="NORMAL",period_ms=10)
        self.console = BusConsole(self.status)
        self.timing = TimingWindow()
        self.timing_summary = self.timing.summarize()
        self.last_summary = self.connection_session = self.last_update = 0
        self.last_broadcast = 0
        self.clients,self.viewer_drops,self.known_sessions = {},{},set()
        self.controller = None
        self.page_hiding = set()
        self.generation,self.backend_lease = 1,True
        self.pending = {}
        self.late_receipts = OrderedDict()
        self.recording = self.last_recording = self.record_error = None
        self.csv_writer = None
        self.adapter_cache = None
        self.recent = deque(maxlen=3000)
        self.history = History()
        self.journal = journal if journal is not None else Journal(data_root()/"logs"/"diagnostics")
        self.bridge = Bridge(self.bridge_request,self.critical_zero,bus_id=self.settings.data.get("id",""))
        self.bridge.config = deepcopy(self.settings.data["bridge"])
        self.bridge.persist_callback = self.persist_bridge
        self.bridge.event_callback = self.journal.log
        self.bridge.fault_callback = self.source_fault
        self.bridge.authorization_guard = self.can_authorize
        self.operation,self.operation_task = None,None
        self.publish_intent = False
        self.manual_lock = False
        self.nic = {}
        self.last_nic = 0
        self.fault_clips = ClipTracker(self.history,self.journal)
        self.channel_alarms = ChannelAlarms()
        self.clip_task = None
        self.alarm_key = None
        self.alarm_started = 0
        self.alarm_samples = 0
        self.command_results = {}
        self.http_requests = hub.http_requests if hub is not None else RequestLedger()
        self.start_worker()

    def start_worker(self):
        previous = getattr(self,"worker",None)
        if previous is not None:
            if previous.is_alive():
                raise RuntimeError("旧通信进程仍在运行，禁止重建相同网卡所有者")
            for name in ("commands","events","telemetry","source","results"):
                queue = getattr(self,name,None)
                if queue is not None:
                    queue.cancel_join_thread()
                    queue.close()
            # 新进程使用全新同步对象，不能复用被强杀者可能遗留的信号量。
            self.lease,self.stop = self.ctx.Array("q",2),process_event(self.ctx)
            self.emergency,self.cleanup_done = self.ctx.Value("q",self.emergency_seq),process_event(self.ctx)
            self.health_lease = self.ctx.Value("q",time.perf_counter_ns())
        self.commands,self.events,self.telemetry,self.source = (self.ctx.Queue(n) for n in (8,64,16,64))
        self.results = self.ctx.Queue(64)
        self.run_id = uuid.uuid4().hex
        self.command_seq = 0
        self.status.update(run_id=self.run_id,connection_epoch=self.run_id)
        self.cleanup_done.clear()
        self.worker = self.ctx.Process(target=run_worker,args=(self.commands,self.events,self.telemetry,self.lease,
                                      self.stop,self.cleanup_done,self.source,self.emergency,self.health_lease,
                                      self.results,self.run_id,self.settings.data["id"],self.run_id))
        self.worker.start()

    def heartbeat(self):
        health = getattr(self,"task_health",None)
        healthy = health is None or health.healthy()
        if hasattr(self,"health_lease"):
            try_shared_write(self.health_lease,time.perf_counter_ns() if healthy else 0)
        try_shared_write(self.lease,[self.generation,time.perf_counter_ns()] if healthy and (getattr(self,"backend_lease",False) or self.controller or self.bridge.active) and getattr(self,"status",{}).get("connection") != "STALE" else [0,0])
        if hasattr(self,"emergency_seq"):
            try_shared_write(self.emergency,self.emergency_seq)

    def can_authorize(self):
        return not self.service_error and self.task_health.healthy() and not self.journal.persistence_error

    def spawn_task(self, coroutine, name, critical=False):
        task = asyncio.create_task(coroutine,name=name)
        self.background_tasks.add(task)
        def done(completed):
            self.background_tasks.discard(completed)
            if self.task_health.closing:
                return
            error = "任务意外取消" if completed.cancelled() else completed.exception()
            if error is None and critical:
                error = "常驻任务意外结束"
            if error is not None:
                if critical:
                    self.task_health.fail(name,error)
                    self.service_error = f"关键任务 {name} 失去进展：{error}"
                    self.publish_intent = False
                    self.manual_lock = True
                    self.heartbeat()
                self.journal.log("runtime",f"后台任务 {name} 异常","error",reason=str(error))
        task.add_done_callback(done)
        return task

    def critical_zero(self):
        self.generation += 1
        self.manual_lock = True
        self.publish_intent = False
        if hasattr(self.emergency,"get_obj"):
            self.emergency_seq += 1
            try_shared_write(self.emergency,self.emergency_seq)
        else:
            self.emergency.set()
        self.heartbeat()

    async def bridge_request(self,action,args):
        answer = await worker_request(self,action,dict(args,internal=True),self.generation)
        if not answer["ok"]:
            if answer.get("outcome")=="unknown":
                raise HTTPException(504,dict(message=answer.get("error"),outcome="unknown",receipt=answer))
            raise ValueError(answer["error"])
        return answer.get("result")

    async def source_fault(self,reason):
        try:
            await self.bridge_request("runtime_fault",dict(reason=reason))
        except Exception as exc:
            self.journal.log("runtime",f"无法请求通信故障策略：{exc}","error")

    def set_bridge_configuration(self, data):
        self.bridge.config = deepcopy(data)
        by_id = {card["id"]:card for card in self.bridge.config["cards"]}
        for ident,card in self.bridge.cards.items():
            if ident in by_id:
                card.config = by_id[ident]

    async def persist_bridge(self, data, updates=None):
        async with self.config_lock:
            config = deepcopy(self.settings.data)
            if updates is None:
                config["bridge"] = deepcopy(data)
            else:
                for card in config["bridge"]["cards"]:
                    for key,value in updates.get(card["id"],{}).items():
                        if key not in ("saved_range","saved_divider"):
                            raise ValueError("TCP 不允许保存该配置字段")
                        card[key] = value
            saved = await asyncio.to_thread(self.settings.save,config,config["revision"])
            self.set_bridge_configuration(saved["bridge"])

    async def save_bridge(self,data,base=None,revision=None):
        async with self.config_lock:
            if base is not None:
                data = merge_cards(self.settings.data["bridge"],base,data)
            elif revision is not None and revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取后保存")
            topology = self.status if self.status.get("fingerprint") else self.settings.data["topology"]
            checked = validate_config(data,topology["channels"],topology["fingerprint"],
                                      await asyncio.to_thread(local_addresses))
            active = {c["id"]:c for c in checked["cards"]}
            if any(active.get(ident) != card.config for ident,card in self.bridge.cards.items()):
                raise ValueError("请先停止受影响的虚拟卡再修改配置")
            config = deepcopy(self.settings.data)
            config["bridge"] = checked
            saved = await asyncio.to_thread(self.settings.save,config,config["revision"])
            self.set_bridge_configuration(saved["bridge"])
            return deepcopy(saved["bridge"])


    def settings_plan(self, changes):
        status = dict(self.status,bridge=self.bridge.status())
        return make_plan(self.settings.data,changes,status)

    async def apply_settings(self, changes, approved):
        async with self.config_lock:
            plan = self.settings_plan(changes)
            wanted = [(c["path"],c["value"]) for c in plan["changes"]]
            if not isinstance(approved,list) or any(not isinstance(c,dict) or not isinstance(c.get("path"),list) for c in approved):
                raise SettingError("应用方案格式无效")
            accepted = [(c.get("path"),c.get("value")) for c in approved]
            if wanted != accepted:
                raise SettingError("关联变化已更新，请重新查看应用方案", [c["path"] for c in plan["changes"]])
            for change in approved:
                actual = get_value(self.settings.data,change["path"])
                if actual != change.get("base") and actual != change["value"]:
                    raise SettingError("关联字段已被更新，请重新查看", [change["path"]])
            if plan["noop"]:
                return dict(config=deepcopy(self.settings.data),noop=True)
            if self.operation and self.operation.get("state")=="running":
                raise SettingError("请等待当前连接或参数操作完成", [c["path"] for c in changes])
            config, before = plan["config"],deepcopy(self.settings.data)
            generation = self.generation
            touched_worker = False
            login_changed = config["startup"]["login"] != before["startup"]["login"]
            operation = dict(id=secrets.token_hex(8),state="running",message="正在应用所选参数",
                             paths=[c["path"] for c in plan["changes"]])
            # 普通字段仅由调用行显示进度，避免启动开关触发全局连接提示。
            if plan["mode"] == "reconnect":
                self.operation = operation
            persistence_only = all(path[0] == "startup" or path[:2] == ["bridge", "cards"]
                                   or len(path) == 3 and path[0] == "channels" and path[2] == "name"
                                   for path in operation["paths"])
            try:
                if plan["mode"]=="reconnect":
                    self.critical_zero()
                    generation = self.generation
                    operation["message"] = "停止发布，确认全路零输出"
                    await self.bridge.stop("参数应用：清零并重连")
                    await self.bridge_request("zero",{})
                    if generation != self.generation:
                        raise ValueError("人工清零已优先执行，本次参数应用取消")
                    await self.bridge_request("disconnect",{})
                    self.record_stop()
                    operation["message"] = "应用硬件参数并重新建立零输出连接"
                    touched_worker = True
                    await self.bridge_request("configure",dict(config=config))
                    result = await self.bridge_request("connect",dict(interface=config["hardware"]["interface"]))
                    self.status.update(result or {})
                elif persistence_only:
                    pass
                elif plan["mode"]=="live":
                    touched_worker = True
                    result = await self.bridge_request("runtime_config",dict(config=config))
                    self.status.update(result or {})
                else:
                    touched_worker = True
                    result = await self.bridge_request("configure",dict(config=config))
                    self.status.update(result or {})
                if generation != self.generation:
                    raise ValueError("人工清零已优先执行，本次参数未保存")
                if login_changed:
                    await asyncio.to_thread(set_login,config["startup"]["login"])
                saved = await asyncio.to_thread(self.settings.save,config,before["revision"])
                if saved["bridge"] != before["bridge"]:
                    self.set_bridge_configuration(saved["bridge"])
                operation.update(state="done",message="参数已应用并回读" if plan["mode"]=="reconnect" else "参数已保存")
                self.journal.log("control","逐项应用参数",paths=operation["paths"],mode=plan["mode"],config_revision=saved["revision"])
                return dict(config=saved,noop=False,mode=plan["mode"])
            except Exception as exc:
                if touched_worker:
                    try:
                        if plan["mode"]=="reconnect":
                            await self.bridge_request("disconnect",{})
                            await self.bridge_request("configure",dict(config=before))
                        elif generation==self.generation:
                            await self.bridge_request("runtime_config" if self.status.get("connection")=="OP" else "configure",dict(config=before))
                    except Exception as rollback:
                        self.journal.log("runtime","参数回退无法确认","error",reason=str(rollback))
                if login_changed:
                    try:
                        await asyncio.to_thread(set_login,before["startup"]["login"])
                    except Exception as rollback:
                        self.journal.log("control","登录启动项回退无法确认","error",reason=str(rollback))
                operation.update(state="failed",message=str(exc))
                self.journal.log("control","参数应用失败","error",paths=operation["paths"],reason=str(exc))
                raise SettingError(str(exc),operation["paths"]) from exc

    async def save_config(self,data,revision):
        async with self.config_lock:
            config = validate(data)
            if revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取后保存")
            if config == self.settings.data:
                return deepcopy(self.settings.data)
            topology = config["topology"]
            if config["bridge"].get("cards"):
                config["bridge"] = validate_config(config["bridge"],topology["channels"],topology["fingerprint"],
                                                   await asyncio.to_thread(local_addresses))
            if self.bridge.active:
                by_id = {c["id"]:c for c in config["bridge"]["cards"]}
                if any(by_id.get(i) != c.config for i,c in self.bridge.cards.items()):
                    raise ValueError("请先停止受影响的虚拟卡再保存")
            hardware_changed = any(config[k] != self.settings.data[k] for k in ("hardware","modules","faults","channels"))
            if hardware_changed:
                if self.status.get("connection") not in ("DISCONNECTED","FAULT") or self.status.get("desired_connected"):
                    raise ValueError("硬件、校准或故障配置已改变，请先断开接口再保存应用")
                await self.bridge_request("configure",dict(config=config))
            old_login = self.settings.data["startup"]["login"]
            if config["startup"]["login"] != old_login:
                await asyncio.to_thread(set_login,config["startup"]["login"])
            try:
                saved = await asyncio.to_thread(self.settings.save,config,revision)
            except Exception:
                if hardware_changed:
                    await self.bridge_request("configure",dict(config=self.settings.data))
                if config["startup"]["login"] != old_login:
                    await asyncio.to_thread(set_login,old_login)
                raise
            self.set_bridge_configuration(saved["bridge"])
            self.journal.log("control","配置已保存",revision=saved["revision"])
            return saved

    def detach(self,token,queue=None):
        if queue is not None and self.clients.get(token) is not queue:
            return
        self.clients.pop(token,None)
        self.viewer_drops.pop(token,None)
        if self.controller == token:
            self.controller = None
            self.heartbeat()
        if not self.clients and hasattr(self,"settings"):
            self.spawn_task(self.presence(False),"web-presence")

    async def presence(self,present):
        try:
            await self.bridge_request("web_presence",dict(present=present))
        except (ValueError,HTTPException):
            pass

    def record_start(self):
        if self.recording:
            raise ValueError("正在记录")
        if self.csv_writer and not self.csv_writer.finished.is_set():
            raise ValueError("上一段记录仍在写入，请稍后重试")
        folder = data_root()/"recordings"
        folder.mkdir(parents=True,exist_ok=True)
        target = folder/f"{self.settings.data.get('id','bus')}-live-{datetime.now():%Y%m%d-%H%M%S-%f}.csv"
        nai = len(self.status.get("channels",{}).get("ai",[0]*4))
        nao = len(self.status.get("ao",[0]*4))
        header = ["seq","monotonic_ns","mode","wkc","expected_wkc",
                *[f"{field}{i}" for field in ("raw","ai_v","valid","flags") for i in range(1,nai+1)],
                *[f"ao_v{i}" for i in range(1,nao+1)],"ao_valid","target_period_ms","interval_ms","roundtrip_ms",
                "host_send_ns","host_return_ns",*[f"ai_engineering{i}" for i in range(1,nai+1)],
                *[f"ao_engineering{i}" for i in range(1,nao+1)],"bus_id","typed_channels_json",
                "run_id","connection_epoch","cycle_seq","output_confirmation_json","planned_ns","finished_ns","published_ns","consumed_ns","scheduled_seq","missed_slots"]
        self.csv_writer = BoundedCSVWriter(target,header,csv_rows)
        self.recording,self.record_error = target,None

    def record_stop(self):
        if self.csv_writer:
            self.csv_writer.stop()
        self.recording = None

    def recording_status(self):
        if not self.csv_writer:
            return "idle"
        if self.csv_writer.finished.is_set():
            if not self.csv_writer.error:
                self.last_recording = self.csv_writer.path
                return "complete"
            return "failed"
        return "recording" if self.recording else "flushing"

    def invalidate_worker_state(self, reason):
        confirmation = dict(self.status.get("output_confirmation") or {})
        confirmation.update(state="unknown",reason=reason)
        self.status.update(health="FAULT",armed=False,ready=False,ao_valid=False,wkc=None,
                           output_confirmation=confirmation,reason=reason,zero="输出状态无法确认",
                           output_owners=["locked"]*len(self.status.get("output_owners",[])))

    def status_for(self,token):
        config = self.settings.data
        record_state = self.recording_status() if hasattr(self,"csv_writer") else "idle"
        return dict(self.status,bus_id=config.get("id"),bus_name=config.get("name"),buses=self.hub.summaries() if self.hub else [],app_version=__version__,controller=self.controller==token,controller_busy=bool(self.controller),
                    recording=self.recording is not None,recording_state=record_state,export=self.last_recording is not None,record_error=self.record_error,
                    timing=self.timing_summary,viewer_drops=self.viewer_drops.get(token,0),bridge=self.bridge.status(),
                    config_revision=config["revision"],config_error=self.settings.error,
                    channel_profiles=config["channels"],operation=self.operation,nic=self.nic,
                    events=[{k:e[k] for k in ("id","time_ms","time","category","severity","message")} for e in self.journal.list()[-30:]],journal_error=self.journal.error,manual_lock=self.manual_lock,
                    service_error=self.service_error,task_health=self.task_health.snapshot(),
                    authorization_available=self.can_authorize())

    async def begin_connect(self,interface,recover=False):
        if self.operation_task and not self.operation_task.done():
            raise ValueError("接口操作正在进行，请等待完成")
        if self.status.get("connection") == "OP" and self.status.get("interface") == interface:
            return
        ident = secrets.token_hex(8)
        self.operation = dict(id=ident,state="running",message="正在搜索从站、应用配置并建立零输出连接")
        self.status.update(connection="CONNECTING",reason=self.operation["message"])
        async def run():
            try:
                if self.bridge.active and not recover:
                    await self.bridge.stop("更换接口")
                await self.bridge_request("disconnect",{})
                await self.bridge_request("configure",dict(config=self.settings.data))
                async with self.config_lock:
                    config = deepcopy(self.settings.data)
                    config["hardware"]["interface"] = interface
                    await asyncio.to_thread(self.settings.save,config,config["revision"])
                await self.bridge_request("connect",dict(interface=interface))
                self.operation.update(state="done",message="连接已建立，等待通信稳定")
            except Exception as exc:
                self.operation.update(state="failed",message=str(getattr(exc,"detail",None) or str(exc) or type(exc).__name__))
        self.operation_task = self.spawn_task(run(),"connect-operation")

    async def source_pump(self):
        updated = time.monotonic()
        while True:
            self.task_health.progress("source_pump")
            self.heartbeat()
            for _ in range(64):
                try:
                    packet = self.source.get_nowait()
                except Empty:
                    break
                updated = time.monotonic()
                consumed_ns = time.perf_counter_ns()
                for sample in packet["samples"]:
                    sample["consumed_ns"] = consumed_ns
                    sample["source_published_ns"] = packet.get("published_ns",sample.get("published_ns"))
                    sample["published_ns"] = sample["source_published_ns"]
                packet["status"]["channel_profiles"] = self.settings.data["channels"]
                self.bridge.feed(packet["status"],packet["samples"])
            if self.bridge.active and self.worker.is_alive() and time.monotonic()-updated > 1:
                self.bridge.fault("通信进程原始数据过期")
            await asyncio.sleep(.005)

    async def supervise(self):
        self.task_health.wait("supervise","初始化通信进程",20)
        self.heartbeat()
        await self.bridge_request("configure",dict(config=self.settings.data))
        if self.settings.data["startup"]["auto_connect"] and not self.settings.error and not self.manual_lock:
            interface = self.settings.data["hardware"]["interface"]
            if interface:
                self.publish_intent = [c["id"] for c in self.settings.data["bridge"]["cards"] if c["enabled"] and c.get("start_on_boot")]
                await self.begin_connect(interface)
        retry_at = 0
        while True:
            self.task_health.progress("supervise")
            if self.service_error:
                await asyncio.sleep(.25)
                continue
            if not self.worker.is_alive() and not self.stopping:
                if not retry_at:
                    retry_at = time.monotonic()+1
                    self.journal.log("runtime","通信进程退出，等待重新启动","error",exitcode=self.worker.exitcode)
                if time.monotonic() >= retry_at:
                    self.bridge.suspend("通信进程重启，旧授权已撤销")
                    desired = self.status.get("desired_connected",False)
                    for future in [*self.pending.values(),*self.late_receipts.values()]:
                        if not future.done():
                            future.set_result(dict(ok=False,error="通信进程重启，旧动作结果无法确认；不会重放",outcome="unknown"))
                    self.pending.clear()
                    self.late_receipts.clear()
                    self.start_worker()
                    self.heartbeat()
                    self.task_health.wait("supervise","重建通信进程",20)
                    await self.bridge_request("configure",dict(config=self.settings.data))
                    if desired and not self.manual_lock:
                        await self.begin_connect(self.settings.data["hardware"]["interface"],recover=True)
                    retry_at = 0
            if self.status.get("ready") and not self.manual_lock:
                try:
                    self.task_health.wait("supervise","恢复监听与已配置启动任务",30)
                    if self.bridge.suspended:
                        await self.bridge.resume(self.status)
                    elif self.publish_intent:
                        selected,self.publish_intent = list(self.publish_intent),False
                        generation = self.generation
                        for ident in selected:
                            if self.manual_lock or generation != self.generation:
                                break
                            source = next((c for c in self.settings.data["bridge"]["cards"] if c["id"]==ident),None)
                            try:
                                await self.bridge.start(self.status,ident)
                                if source and source.get("authorize_on_boot") and not self.manual_lock:
                                    await self.bridge.authorize(ident)
                            except (ValueError,OSError,HTTPException) as exc:
                                self.bridge.last_error = str(exc)
                                self.journal.log("connection",f"虚拟卡 {ident} 冷启动失败：{exc}","error")
                except (ValueError,OSError,HTTPException) as exc:
                    self.publish_intent = False
                    self.bridge.last_error = str(exc)
                    self.journal.log("connection",f"桥接自动恢复失败：{exc}","error")
            if self.status.get("connection") == "OP" and self.status.get("topology",{}).get("confirmed") and self.settings.data["topology"]["fingerprint"] != self.status["fingerprint"]:
                async with self.config_lock:
                    config = deepcopy(self.settings.data)
                    config["topology"] = self.status.get("topology",config["topology"])
                    await asyncio.to_thread(self.settings.save,config,config["revision"])
            if time.monotonic()-self.last_nic > 5:
                self.last_nic = time.monotonic()
                try:
                    self.task_health.wait("supervise","读取网卡链路",6)
                    self.adapter_cache = await asyncio.to_thread(adapters)
                    self.nic = dict(time_ms=time.time()*1000,items=self.adapter_cache["items"],error=self.adapter_cache.get("error"))
                    interface = self.status.get("interface")
                    item = next((i for i in self.adapter_cache["items"] if i.get("interface")==interface),None)
                    if item and item.get("status") != "Up" and self.status.get("connection") == "OP":
                        await self.bridge_request("link_fault",dict(reason="网卡链路已断开"))
                except Exception as exc:
                    self.nic = dict(time_ms=time.time()*1000,error=str(exc))
            await asyncio.sleep(.25)

    async def pump(self):
        while True:
            self.task_health.progress("pump")
            for _ in range(64):
                try:
                    answer = self.results.get_nowait()
                except Empty:
                    break
                future = self.pending.pop(answer["id"],None) or self.late_receipts.pop(answer["id"],None)
                if future is not None and not future.done():
                    future.set_result(answer)
            for _ in range(64):
                try:
                    answer = self.events.get_nowait()
                except Empty:
                    break
                if answer.get("kind") == "diagnostic":
                    details = dict(answer.get("details",{}))
                    details["received_ns"] = time.perf_counter_ns()
                    details["published_ns"] = answer.get("published_ns")
                    fault = answer["severity"] in ("warning","error")
                    record = self.journal.log(answer["category"],answer["message"],answer["severity"],nic=self.nic,
                                              fragment_state="collecting" if fault else "none",**details)
                    if fault:
                        self.fault_clips.track(record["event_id"],record["journal_generation"],details)
                    continue
                future = self.pending.pop(answer["id"],None) or self.late_receipts.pop(answer["id"],None)
                if future is not None and not future.done():
                    future.set_result(answer)
            batches = []
            for _ in range(16):
                try:
                    batches.append(self.telemetry.get_nowait())
                except Empty:
                    break
            collected = []
            for packet in batches:
                self.status = packet["status"]
                if self.status["session"] != self.connection_session:
                    self.connection_session = self.status["session"]
                    self.recent.clear()
                    self.timing = TimingWindow()
                    self.last_summary = 0
                for sample in packet["samples"]:
                    sample["telemetry_published_ns"] = packet.get("published_ns",sample.get("published_ns"))
                    sample["published_ns"] = sample["telemetry_published_ns"]
                collected.extend(packet["samples"])
            now = time.monotonic()
            if batches:
                self.last_update = now
            if collected:
                consumed_ns = time.perf_counter_ns()
                for sample in collected:
                    sample["consumed_ns"] = consumed_ns
                self.timing.add(s for s in collected if s["session"]==self.connection_session)
                self.history.add(collected)
                if now-self.last_summary >= .25:
                    self.timing_summary = self.timing.summarize()
                    self.last_summary = now
                self.recent.extend(collected)
                for sample in collected:
                    for alarm in self.channel_alarms.observe(sample,self.status.get("channels",{})):
                        restored = alarm["restored"]
                        record = self.journal.log("alarm","通道报警已恢复" if restored else "通道报警状态变化",
                                                  "info" if restored else "warning",
                                                  fragment_state="none" if restored else "collecting",**alarm)
                        if not restored:
                            self.fault_clips.track(record["event_id"],record["journal_generation"],alarm)
                if self.recording:
                    if not self.csv_writer.submit(collected):
                        self.record_error = self.csv_writer.error or "记录队列已满"
                        self.record_stop()
            if self.csv_writer and self.csv_writer.error:
                self.record_error = self.csv_writer.error
                self.record_stop()
            if not self.worker.is_alive():
                self.status["connection"]="FAULT"
                self.invalidate_worker_state("EtherCAT 工作进程已退出")
            elif self.status["connection"]=="OP" and self.last_update and now-self.last_update > 1 and not (self.operation and self.operation["state"]=="running"):
                self.status["connection"]="STALE"
                self.invalidate_worker_state("等待通信进程更新")
            self.console.update(self.status)
            if self.status["connection"] not in ("OP","CONNECTING") and self.recording:
                self.record_stop()
            if self.fault_clips.ready and (self.clip_task is None or self.clip_task.done()):
                self.clip_task = self.spawn_task(asyncio.to_thread(self.fault_clips.advance),"fault-fragments")
            if batches or now-self.last_broadcast >= .25:
                self.last_broadcast = now
                for token,queue in tuple(self.clients.items()):
                    if queue.full():
                        self.viewer_drops[token] += len(queue.get_nowait()["samples"])
                    queue.put_nowait(dict(kind="samples",bus_id=self.settings.data.get("id"),status=self.status_for(token),samples=collected))
            await asyncio.sleep(.01)


def append_recording(path,content):
    with path.open("a",encoding="utf-8",newline="") as stream:
        stream.write(content)


@asynccontextmanager
async def lifespan(app):
    from .buses import BusManager
    manager = app.state.service = BusManager(Service)
    manager.start()
    try:
        yield
    finally:
        await manager.close()


app = FastAPI(lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware,allowed_hosts=["127.0.0.1"])
app.mount("/static",StaticFiles(directory=STATIC),name="static")

@app.middleware("http")
async def revalidate_ui(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

@app.get("/")
async def index():
    return FileResponse(STATIC/"index.html")

@app.get("/api/status")
async def status(request:Request):
    return request.app.state.service.runtime(request.query_params.get("bus_id")).status_for(request.headers.get("x-viewer-session",""))

async def worker_request(service,action,args,generation=0):
    if not service.worker.is_alive():
        raise HTTPException(503,"工作进程已退出")
    limit = 256 if action in ("zero","disconnect","command_result") else 248
    if len(service.pending) >= limit:
        if action in ("zero","disconnect"):
            service.critical_zero()
        raise HTTPException(503,"待确认通信命令达到上限；请查询已有结果或清零停止")
    ident = secrets.token_hex(12)
    service.command_seq += 1
    sequence = service.command_seq
    epoch = service.status.get("connection_epoch",service.run_id)
    future = service.pending[ident] = asyncio.get_running_loop().create_future()
    retain = False
    try:
        emergency_seq = service.emergency_seq
        service.commands.put_nowait(dict(id=ident,action=action,args=args,owner=generation,
                                         run_id=service.run_id,bus_id=service.settings.data["id"],
                                         connection_epoch=epoch,command_id=sequence,write_generation=generation,
                                         emergency_seq=emergency_seq,deadline_ns=time.perf_counter_ns()+15_000_000_000))
        answer = await asyncio.wait_for(asyncio.shield(future),timeout=15)
        result = answer.get("result")
        if isinstance(result,dict) and "connection_epoch" in result:
            service.status["connection_epoch"] = result["connection_epoch"]
        return answer
    except Full:
        raise HTTPException(503,"工作进程繁忙")
    except TimeoutError:
        retain = True
        if action != "command_result" and service.worker.is_alive():
            try:
                query = await worker_request(service,"command_result",dict(command_id=sequence,connection_epoch=epoch),generation)
                result = query.get("result") or {}
                if query.get("ok") and result.get("response"):
                    future.set_result(result["response"]) if not future.done() else None
                    return result["response"]
            except HTTPException:
                pass
        error = HTTPException(504,dict(message="等待通信进程回执超时；执行结果尚未确认，未重发动作",run_id=service.run_id,
                                       connection_epoch=epoch,command_id=sequence))
        error.receipt_future,error.worker_action = future,action
        raise error
    finally:
        service.pending.pop(ident,None)
        if retain and not future.done() and action != "command_result":
            service.late_receipts[ident] = future
            while len(service.late_receipts)>256:
                _,expired = service.late_receipts.popitem(last=False)
                if not expired.done():
                    expired.set_result(dict(ok=False,outcome="unknown",error="迟到回执保留容量已达上限，结果未确认；不会重放"))

@app.get("/api/adapters")
async def get_adapters(request:Request):
    service = request.app.state.service.runtime(request.query_params.get("bus_id"))
    service.adapter_cache = await asyncio.to_thread(adapters)
    return service.adapter_cache

@app.get("/api/bridge/network")
async def bridge_network():
    return {"addresses":await asyncio.to_thread(local_addresses)}

@app.get("/api/config")
async def config(request:Request):
    service = request.app.state.service.runtime(request.query_params.get("bus_id"))
    return dict(document=request.app.state.service.settings.data,buses=request.app.state.service.summaries(),selected_bus_id=service.settings.data["id"],config=service.settings.data,error=service.settings.error,login=await asyncio.to_thread(login_status),
                path=str(service.settings.path),backup=str(service.settings.path.with_suffix(".backup.json")),
                readback=service.status.get("parameter_readback",{}),capabilities=service.status.get("hardware_details",[]))

@app.get("/api/diagnostics/history")
async def history(request:Request,start:float|None=None,end:float|None=None,limit:int=4000):
    return await asyncio.to_thread(request.app.state.service.runtime(request.query_params.get("bus_id")).history.query,start,end,limit)

@app.get("/api/events")
async def events(request:Request,category:str="",after:int=0):
    journal = request.app.state.service.journal
    selected_bus = request.query_params.get("bus_id")
    rows = [event for event in journal.list(category,after) if not selected_bus or event.get("bus_id") == selected_bus]
    return dict(events=rows,generation=journal.generation,error=journal.error,dropped=journal.dropped)

@app.get("/api/events/{event_id}")
async def event_detail(event_id:str,request:Request,generation:str|None=None):
    journal = request.app.state.service.journal
    generation = generation or journal.generation
    try:
        detail = await asyncio.to_thread(journal.detail,event_id,generation)
        return dict(event=detail,generation=generation)
    except KeyError as exc:
        raise HTTPException(404,str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503,str(exc)) from exc

@app.get("/api/diagnostics/export")
async def export_diagnostics(request:Request):
    service = request.app.state.service.runtime(request.query_params.get("bus_id"))
    output = io.BytesIO()
    def build():
        with zipfile.ZipFile(output,"w",zipfile.ZIP_DEFLATED) as z:
            z.writestr("诊断状态.json",json.dumps(service.status_for(""),ensure_ascii=False,indent=2))
            z.writestr("诊断历史.json",json.dumps(service.history.query(time.time()*1000-1800000,limit=20000),ensure_ascii=False))
            with service.journal.disk_lock:
                for p in service.journal.folder.glob("events*.jsonl"):
                    z.write(p,"日志/"+p.name)
        return output.getvalue()
    return Response(await asyncio.to_thread(build),media_type="application/zip",headers={"Content-Disposition":"attachment; filename=ethercat-diagnostics.zip"})

@app.post("/api/commands")
async def commands(command:Command,request:Request):
    manager = request.app.state.service
    token = request.headers.get("x-viewer-session")
    service = manager.runtime(command.args.get("bus_id")) if hasattr(manager,"runtime") else manager
    if request.headers.get("origin") != f"http://{request.headers.get('host')}" or token not in service.clients:
        raise HTTPException(403,"请求需要同源浏览器会话")
    if command.action != "claim" and service.controller != token:
        raise HTTPException(403,"本页为只读，请先切换管理到本页")
    def urgent():
        for runtime in getattr(manager,"runtimes",{"current":service}).values():
            if command.action == "zero" or runtime is service:
                runtime.critical_zero()
    if command.action in ("arm","bridge_authorize") and not service.can_authorize():
        raise HTTPException(503,"服务任务或关键日志持久化异常，暂停新增输出授权；清零和停止仍可用")
    if not hasattr(service,"http_requests"):
        service.http_requests = RequestLedger()
    return await service.http_requests.execute(token,command,lambda:execute_command(command,request),
                                              getattr(manager,"known_sessions",set(service.clients)),
                                              urgent=urgent if command.action in ("zero","disconnect") else None)


@app.get("/api/commands/{command_id}")
async def command_result(command_id:str,request:Request):
    manager = request.app.state.service
    token = request.headers.get("x-viewer-session")
    service = manager.runtime(request.query_params.get("bus_id"))
    if token not in service.clients:
        raise HTTPException(403,"需要有效的管理页面会话")
    return service.http_requests.query(token,command_id)


async def execute_command(command:Command,request:Request):
    manager = request.app.state.service
    token = request.headers.get("x-viewer-session")
    service = manager.runtime(command.args.get("bus_id")) if hasattr(manager,"runtime") else manager
    if request.headers.get("origin") != f"http://{request.headers.get('host')}" or token not in service.clients:
        raise HTTPException(403,"请求需要同源浏览器会话")
    action,args = command.action,dict(command.args)
    if hasattr(manager,"runtime") and action != "claim" and not args.get("bus_id"):
        raise HTTPException(400,"命令必须明确指定总线 ID")
    if "internal" in args:
        raise HTTPException(403,"内部通信标识不允许由网页提交")
    if action == "claim":
        if service.controller not in (None,token) and not args.get("takeover"):
            raise HTTPException(409,"另一页面正在管理，可显式切换到本页")
        if hasattr(manager,"claim"):
            manager.claim(token)
        else:
            service.controller = token
        return dict(id=command.id,ok=True,result=service.status_for(token))
    if service.controller != token:
        raise HTTPException(403,"本页为只读，请先切换管理到本页")
    current_epoch = service.status.get("connection_epoch") if hasattr(service,"status") else None
    if current_epoch is not None and action not in ("zero","disconnect","clear_diagnostics","open_config_directory","preview_settings","calibration_two_point"):
        if args.get("connection_epoch") != current_epoch:
            raise HTTPException(409,"连接代次已经改变，请刷新状态后重新提交；旧操作未执行")
    service.heartbeat()
    try:
        extra = {}
        if hasattr(manager,"manage_command") and action in ("bus_add","bus_remove","bus_rename","scan","confirm_topology","zero"):
            extra.update(await manager.manage_command(action,args,token))
            service = manager.runtime(extra.get("selected_bus_id") or args.get("bus_id"))
        elif action == "preview_settings":
            plan = service.settings_plan(args["changes"])
            return dict(id=command.id,ok=True,plan={k:v for k,v in plan.items() if k!="config"})
        elif action == "apply_settings":
            extra.update(await service.apply_settings(args["changes"],args.get("approved")))
        elif action == "open_config_directory":
            await asyncio.to_thread(open_config_directory)
        elif action == "clear_diagnostics":
            # 不接收路径参数，也不清空连续诊断历史、CSV 或退出日志。
            extra["diagnostics"] = await asyncio.to_thread(service.journal.clear)
            for runtime in getattr(manager,"runtimes",{"current":service}).values():
                runtime.fault_clips.clear()
        elif action == "maintenance_read":
            if args.get("connection_epoch") != service.status.get("connection_epoch"):
                raise ValueError("连接代次已变化，请刷新后再进入维护读取")
            if args.get("target") not in ("parameter","diagnostic"):
                raise ValueError("请选择参数或诊断维护读取")
            service.critical_zero()
            await service.bridge.stop("显式维护读取：停止发布并清零锁定")
            await service.bridge_request("zero",{})
            extra["maintenance"] = await service.bridge_request("maintenance_read",args)
        elif action == "set_period":
            changes = [dict(path=["hardware","period_ms"],base=service.settings.data["hardware"]["period_ms"],value=args["period_ms"])]
            plan = service.settings_plan(changes)
            if plan["mode"]=="reconnect":
                raise ValueError("该修改需要清零重连，请使用逐项应用入口")
            extra.update(await service.apply_settings(changes,plan["changes"]))
        elif action == "config_save":
            if hasattr(manager,"import_configuration") and "buses" in args["config"]:
                extra["document"] = await manager.import_configuration(args["config"],args["revision"])
                service = manager.runtime()
                extra.update(config=service.settings.data,selected_bus_id=service.settings.data["id"])
            else:
                extra["config"] = await service.save_config(args["config"],args["revision"])
        elif action == "calibration_two_point":
            extra["calibration"] = two_point(*(args[k] for k in ("x1","y1","x2","y2")))
        elif action == "connect":
            service.manual_lock = False
            if hasattr(manager,"check_interface"):
                manager.check_interface(service.settings.data["id"],args["interface"])
            await service.begin_connect(args["interface"])
        elif action == "bridge_preset":
            extra["config"] = service.bridge.make_preset(args["profile"],service.status)
        elif action == "bridge_save":
            extra["config"] = await service.save_bridge(args["config"],args.get("base_config"),args.get("revision"))
        elif action == "bridge_start":
            service.manual_lock = False
            await service.bridge.start(service.status,args.get("card"))
        elif action == "bridge_authorize":
            service.manual_lock = False
            await service.bridge.authorize(args["card"])
        elif action == "bridge_stop":
            if args.get("card"):
                await service.bridge.stop_card(args["card"])
            else:
                await service.bridge.stop()
                service.publish_intent = False
        else:
            if action in ("zero","disconnect"):
                service.critical_zero()
                await service.bridge.stop("全部清零并锁定")
            if action in ("record_start","record_stop"):
                if action=="record_start" and service.status.get("connection")!="OP":
                    raise ValueError("请先连接实机")
                getattr(service,action)()
            else:
                if action=="disconnect":
                    service.record_stop()
                    if service.operation_task:
                        service.operation_task.cancel()
                if action=="set_output" and "engineering" in args:
                    rows = service.status.get("channels",{}).get("ao",[])
                    ident = args.get("channel_id")
                    source = next((row for row in rows if row["id"]==ident),None)
                    if source is None:
                        raise ValueError("通道无效")
                    if "channel" in args and args["channel"] != rows.index(source)+1:
                        raise ValueError("通道标识与下标不一致")
                    args["voltage"] = engineering_voltage(args["engineering"],service.settings.data["channels"].get(ident,{}))
                answer = await worker_request(service,action,args,service.generation)
                if not answer["ok"]:
                    if answer.get("outcome")=="unknown":
                        raise HTTPException(504,dict(message=answer.get("error"),outcome="unknown",receipt=answer))
                    raise ValueError(answer["error"])
                service.status.update(answer.get("result") or {})
                if action=="set_period":
                    async with service.config_lock:
                        data = deepcopy(service.settings.data)
                        data["hardware"]["period_ms"] = service.status["period_ms"]
                        await asyncio.to_thread(service.settings.save,data,data["revision"])
                if action=="arm":
                    service.manual_lock = False
        if action not in ("claim","calibration_two_point","clear_diagnostics","apply_settings"):
            labels = {"connect":"连接接口","disconnect":"断开接口","zero":"全部清零并锁定","arm":"允许网页控制","lock_channel":"清零并锁定通道","set_output":"应用输出目标","wave":"启动波形","stop_wave":"停波清零","record_start":"开始记录","record_stop":"停止记录","bridge_save":"保存虚拟卡配置","bridge_start":"开始监听虚拟卡","bridge_stop":"停止虚拟卡","bridge_authorize":"授权 TCP 控制","apply_settings":"应用参数","config_save":"保存配置","open_config_directory":"打开配置文件夹"}
            service.journal.log("control",labels.get(action,"管理操作"),operation=action,channels=args.get("channels"))
        result = dict(id=command.id,ok=True,result=service.status_for(token),**extra)
        return result
    except SettingError as exc:
        raise HTTPException(409,dict(message=str(exc),paths=exc.paths)) from exc
    except (ValueError,OSError,KeyError) as exc:
        raise HTTPException(409,str(exc)) from exc

@app.get("/api/recording")
async def recording(request:Request):
    runtime = request.app.state.service.runtime(request.query_params.get("bus_id"))
    runtime.recording_status()
    path = runtime.last_recording
    if not path or not path.is_file():
        raise HTTPException(404,"尚无已完成的记录")
    return FileResponse(path,filename=path.name,media_type="text/csv")

def session_token(resume, known, clients, hiding):
    return resume if resume in known and (resume not in clients or resume in hiding) else secrets.token_urlsafe(24)


@app.websocket("/ws")
async def websocket(ws:WebSocket):
    if ws.headers.get("origin") != f"http://{ws.headers.get('host')}":
        await ws.close(code=1008)
        return
    service = ws.app.state.service
    await ws.accept()
    resume = ws.query_params.get("resume")
    token = session_token(resume, service.known_sessions, service.clients, service.page_hiding)
    service.page_hiding.discard(token)
    service.known_sessions.add(token)
    if len(service.known_sessions)>128:
        service.known_sessions.intersection_update(set(service.clients)|{token})
    queue = service.clients[token] = asyncio.Queue(maxsize=2)
    service.viewer_drops[token] = 0
    if service.controller is None:
        service.controller = token
    if hasattr(service,"spawn_task"):
        service.spawn_task(service.presence(True),"web-presence")
    else:
        service.runtime().spawn_task(service.presence(True),"web-presence")
    async def receive():
        while True:
            message = await ws.receive_text()
            if message == "pagehide":
                service.page_hiding.add(token)
    async def send():
        while service.clients.get(token) is queue:
            await ws.send_json(await queue.get())
    tasks = []
    try:
        await ws.send_json(dict(kind="hello",token=token,status=service.status_for(token),samples=list(service.recent)))
        tasks = [asyncio.create_task(receive()),asyncio.create_task(send())]
        await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect,RuntimeError):
        pass
    finally:
        service.detach(token,queue)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
