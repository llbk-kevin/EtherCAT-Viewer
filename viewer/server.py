import asyncio
from collections import deque, OrderedDict
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass
from tempfile import SpooledTemporaryFile
import json
from pathlib import Path
from queue import Empty, Full
import secrets
from subprocess import SubprocessError
import time
import uuid
import zipfile
from itertools import count, islice
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import __version__
from .bridge.runtime import Bridge
from .bridge.config import local_addresses, validate_config
from .calibration import two_point, engineering_voltage, reviewed_output
from .console import BusConsole, console_message, log_stop
from .diagnostics import History, Journal, ClipTracker
from .recording import RecordingSession, csv_rows
from .releases import update_command
from .alarms import ChannelAlarms
from .supervision import TaskHealth
from .requests import (SINGLE_STEP_DEVICE_ACTIONS, RequestLedger, StaleWrite, SupersededWrite, WriteIntent, advance_write_scope,
                       bind_write, check_write, owned_zero, remember_write_receipt, update_worker_status)
from .contracts.state import status_order
from .adapters import adapters, check_adapter
from .paths import data_root
from .settings import Settings, BusSettings, display_settings, validate_bus as validate, defaults as settings_defaults
from .configuration import SettingError, changed_impact, get_value, make_plan, merge_cards
from .system import login_status, set_login, open_config_directory
from .timing import TimingWindow

STATIC = Path(__file__).resolve().parent/"static"
# Assigned during synchronous observation on the management loop, before queuing or
# off-thread serialization. All buses in this service process share the same clock.
_page_revisions = count(1)
HELLO_MAX_BYTES = 1024 * 1024
HELLO_MAX_SAMPLES = 128
STATUS_MAX_BYTES = 32 * HELLO_MAX_BYTES
_worker_scope_fields = ("run_id", "bus_id", "connection_epoch")
_ui_sample_scope_fields = (*_worker_scope_fields, "session")
_UI_TELEMETRY_TIMEOUT = 1.0
_BOOT_RETRY_DELAYS = (.25, .5, 1, 2, 4)
_BOOT_ATTEMPTS = 8
_BOOT_WINDOW = 30
_PRIORITY_ACTIONS = frozenset({"zero", "disconnect", "bridge_release", "bridge_remove",
                               "bridge_disable", "bridge_stop", "runtime_fault", "link_fault",
                               "web_presence", "lock_channel", "stop_wave"})
# These native guards run before control.command changes any card or output.
_BOOT_ADMISSION_ERRORS = {"等待通信连续正常 1 秒", "等待输出看门狗回读确认", "已有控制命令正在等待回执"}
_web_device_actions = frozenset({"arm", "lock_channel", "set_output", "wave", "stop_wave",
                                 "encoder_preset", "zero", "disconnect"})
_update_actions = {"check_update","download_update","show_update"}
_web_actions = _web_device_actions | _update_actions | {
    "claim", "bus_add", "bus_remove", "bus_rename", "scan", "confirm_topology", "connect",
    "preview_settings", "apply_settings", "config_save", "recovery_preview", "set_period", "calibration_two_point",
    "open_config_directory", "clear_diagnostics", "maintenance_read", "record_start", "record_stop",
    "bridge_preset", "bridge_save", "bridge_start", "bridge_authorize", "bridge_stop",
}
_unscoped_actions = _update_actions | {"claim", "zero", "disconnect", "clear_diagnostics", "open_config_directory",
                     "preview_settings", "calibration_two_point"}



class Command(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    action: str
    args: dict = Field(default_factory=dict)
    sequence: int = Field(default=0,ge=0,strict=True)


class BootAdmissionDeferred(ValueError):
    pass


@dataclass
class BootCard:
    config: dict
    listening: bool = False
    attempts: int = 0
    retry_at: float = 0
    last_rejection: str = ""


def connect_outcome(service, result):
    status = result or {}
    if status.get("connection_epoch") is not None:
        if tuple(status.get(key) for key in _worker_scope_fields) != service.worker.current_scope:
            return "failed","连接操作的回执已过期，请核对当前总线状态。"
        update_worker_status(service,status)
        status = service.status
        service._observe_op_telemetry(time.monotonic())
    state = status.get("connection")
    if state == "OP":
        return "done","已进入 OP，等待通信稳定"
    if state == "REVIEW":
        issues = (status.get("topology") or {}).get("issues") or []
        if issues:
            return "failed",f"拓扑核验未通过，输出保持锁定。{issues[0]}。请排查后重新扫描。"
        return "review","扫描完成，输出保持锁定。请核对并确认拓扑后重新连接。"
    reason = status.get("reason") or state or "缺少连接状态回执"
    return "failed",f"连接未进入 OP。{reason}"


class Service(RecordingSession):
    def __init__(self, settings=None, journal=None, hub=None):
        self.hub = hub
        self.data_dir = getattr(hub, "data_dir", None) or data_root()
        self.emergency_seq = 0
        self.authorization_lock = asyncio.Lock()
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
        self.connection_scope = None
        self.op_telemetry_scope = None
        self.last_ui_cycle = 0
        self.last_broadcast = 0
        self.last_full_broadcast = 0
        self.last_page_scope = None
        self.clients,self.viewer_drops,self.known_sessions = {},{},set()
        self.controller = None
        self.page_hiding = set()
        self.generation,self.backend_lease = 1,True
        self.pending = {}
        self.late_receipts = OrderedDict()
        self.recording = self.last_recording = self.record_error = None
        self.record_stop_reason = None
        self.csv_writer = None
        self.adapter_cache = None
        self.recent = deque(maxlen=3000)
        self.history = History()
        self.journal = journal if journal is not None else Journal(self.data_dir/"logs"/"diagnostics")
        self.bridge = Bridge(self.bridge_request,self.critical_zero,bus_id=self.settings.data.get("id",""))
        self.bridge.config = deepcopy(self.settings.data["bridge"])
        self.bridge.persist_callback = self.persist_bridge
        self.bridge.event_callback = self.journal.log
        self.bridge.fault_callback = self.source_fault
        self.bridge.authorization_guard = self.can_authorize
        self.operation,self.operation_task = None,None
        self.publish_intent = {}
        self.boot_scope = None
        self.manual_lock = False
        self.presence_revision = 0
        self.protection_error = ""
        self.nic = {}
        self.last_nic = 0
        self.fault_clips = ClipTracker(self.history,self.journal)
        self.alarm_scopes = OrderedDict()
        self.clip_task = None
        self.alarm_key = None
        self.alarm_started = 0
        self.alarm_samples = 0
        self.command_results = {}
        self.http_requests = hub.http_requests if hub is not None else RequestLedger()
        self.start_worker()

    def start_worker(self):
        from .native.service_runtime import NativeRuntime
        previous = getattr(self,"worker",None)
        if previous is not None:
            if previous.is_alive():
                raise RuntimeError("旧通信进程仍在运行，禁止重建相同网卡所有者")
            previous.join(.25)
        self.run_id = uuid.uuid4().hex
        self.publish_intent = {}
        self.boot_scope = None
        self.command_seq = 0
        self.emergency_seq = 0
        self.worker = NativeRuntime(self.run_id,self.settings.data,
                                    shutdown_log=self.data_dir/"logs"/"backend-shutdown.jsonl")
        self.status = self.worker.view.status()
        self._select_telemetry_scope(self.worker.current_scope,self.status["session"])
        self.protections = getattr(self.worker, "protections", self.worker.commands)
        for name in ("commands","events","telemetry","source","results"):
            setattr(self,name,getattr(self.worker,name))
        self.heartbeat()
        self.worker.start()

    def heartbeat(self):
        health = getattr(self,"task_health",None)
        healthy = health is None or health.healthy()
        self.worker.heartbeat(self.generation,time.perf_counter_ns() if healthy else None)

    def can_authorize(self):
        return not (self.service_error or getattr(self, "protection_error", "") or
                    getattr(getattr(self, "settings", None), "error", "")) and self.task_health.healthy() and not self.journal.persistence_error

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
                    self.publish_intent = {}
                    self.manual_lock = True
                    self.heartbeat()
                self.journal.log("runtime",f"后台任务 {name} 异常","error",reason=str(error))
        task.add_done_callback(done)
        return task

    def critical_zero(self):
        self.manual_lock = True
        self.publish_intent = {}
        if (getattr(self, "operation", None) or {}).get("state") == "retrying" and self.operation_task:
            self.operation_task.cancel()
            self.operation.update(state="cancelled",message="人工操作已停止自动连接")
        # 保持当前代次直到原生端观察紧急屏障。新代次仅由后续明确授权产生。
        self.emergency_seq = self.worker.emergency()
        self.heartbeat()

    async def prepare_authorization(self, outputs=True):
        intent = check_write(self) or WriteIntent.capture(self)
        async with self.authorization_lock:
            intent.check(self)
            deadline = time.monotonic()+2
            while self.worker.emergency_acknowledged < self.emergency_seq:
                if not self.worker.is_alive() or time.monotonic() >= deadline:
                    raise ValueError("尚未确认清零屏障，不能重新授权；请检查通信进程")
                self.heartbeat()
                await asyncio.sleep(.005)
                intent.check(self)
            if getattr(self, "protection_error", "") or getattr(getattr(self,"settings",None), "error", ""):
                raise ValueError("保护结果待确认或配置需恢复，暂不接受授权")
            if self.service_error or not self.task_health.healthy() or (outputs and self.journal.persistence_error):
                raise ValueError("管理服务或关键日志异常，不能新增输出授权")
            intent.check_submission(time.monotonic())
            floor = self.worker.output_generation_floor
            self.generation = max(self.generation,floor+1)
            self.heartbeat()

    async def bridge_request(self,action,args):
        check_write(self)
        if action in ("bridge_setup","bridge_add","bridge_authorize","bridge_claim"):
            outputs = True
            if action=="bridge_setup":
                outputs = any(card.get("outputs") for card in args.get("cards",[]))
            elif action=="bridge_add":
                outputs = bool(args.get("definition",{}).get("outputs"))
            await self.prepare_authorization(outputs)
        answer = await worker_request(self,action,dict(args,internal=True),self.generation)
        if not answer["ok"]:
            if answer.get("outcome")=="unknown":
                raise HTTPException(504,dict(message=answer.get("error"),outcome="unknown",receipt=answer))
            if (action in ("bridge_setup", "bridge_add", "bridge_authorize") and answer.get("outcome") == "rejected"
                    and answer.get("error") in _BOOT_ADMISSION_ERRORS
                    and (answer.get("run_id"), self.settings.data["id"], answer.get("connection_epoch")) == self.worker.current_scope):
                check_write(self)
                raise BootAdmissionDeferred(answer["error"])
            if answer.get("setup_evidence"):
                raise HTTPException(409,dict(message=answer["error"],receipt=answer))
            raise ValueError(answer["error"])
        check_write(self)
        return answer.get("result")

    async def source_fault(self,reason):
        try:
            await self.bridge_request("runtime_fault",dict(reason=reason))
        except Exception as exc:
            self.unconfirmed_protection(f"无法请求通信故障策略：{exc}")

    def unconfirmed_protection(self, message):
        self.protection_error = message or "失联保护回执未知"
        self.critical_zero()
        self.bridge.suspend(self.protection_error)
        self.journal.log("runtime", self.protection_error + "，已请求独立清零，等待人工确认", "error")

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
            check_write(self)
            if base is not None:
                data = merge_cards(self.settings.data["bridge"],base,data)
            elif revision is not None and revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取后保存")
            topology = self.status if self.status.get("fingerprint") else self.settings.data["topology"]
            checked = validate_config(data,topology["channels"],topology["fingerprint"],
                                      await asyncio.to_thread(local_addresses))
            check_write(self)
            active = {c["id"]:c for c in checked["cards"]}
            if any(active.get(ident) != card.config for ident,card in self.bridge.cards.items()):
                raise ValueError("请先停止受影响的虚拟卡再修改配置")
            config = deepcopy(self.settings.data)
            config["bridge"] = checked
            saved = await asyncio.to_thread(self.settings.save,config,config["revision"])
            self.set_bridge_configuration(saved["bridge"])
            return deepcopy(saved["bridge"])


    def settings_plan(self, changes):
        status = dict(self.status, bridge=self.bridge.status(),
                      recording_id=self.recording_id if getattr(self,"recording",None) else None)
        return make_plan(self.settings.data,changes,status)

    async def apply_settings(self, changes, approved, *, impact=None):
        async with self.config_lock:
            intent = check_write(self)
            plan = self.settings_plan(changes)
            if plan["mode"]=="reconnect" and impact is None and intent and intent.controller is not None:
                raise SettingError("需要重新预览清零重连的影响范围")
            wanted = [(c["path"],c["value"]) for c in plan["changes"]]
            if not isinstance(approved,list) or any(not isinstance(c,dict) or not isinstance(c.get("path"),list) for c in approved):
                raise SettingError("应用方案格式无效")
            accepted = [(c.get("path"),c.get("value")) for c in approved]
            if wanted != accepted:
                raise SettingError("关联变化已更新，请重新查看应用方案", [c["path"] for c in plan["changes"]])
            if impact is not None and changed_impact(plan, impact):
                raise SettingError("重连的任务影响已变化，请重新核对输出通道和监听卡", [c["path"] for c in plan["changes"]])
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
            emergency_seq = self.emergency_seq
            touched_worker = False
            login_changed = config["startup"]["login"] != before["startup"]["login"]
            operation = dict(id=secrets.token_hex(8),state="running",message="正在应用所选参数",
                             paths=[c["path"] for c in plan["changes"]])
            # 普通字段仅由调用行显示进度，避免启动开关触发全局连接提示。
            persistence_only = all(path[0] == "startup" or path[:2] == ["bridge", "cards"]
                                   or len(path) == 3 and path[0] == "channels" and path[2] == "name"
                                   for path in operation["paths"])
            period_change = before["hardware"]["period_ms"] != config["hardware"]["period_ms"]
            try:
                if period_change and getattr(self.bridge, "active", False):
                    self.bridge.check_period(config["hardware"]["period_ms"])
                if plan["mode"]=="reconnect":
                    self.operation = operation
                    owned_zero(self)
                    generation = self.generation
                    emergency_seq = self.emergency_seq
                    operation["message"] = "停止发布，确认全路零输出"
                    await self.bridge.stop("参数应用：清零并重连",emergency=True)
                    await self.bridge_request("zero",{})
                    if generation != self.generation or emergency_seq != self.emergency_seq:
                        raise ValueError("人工清零已优先执行，本次参数应用取消")
                    await self.bridge_request("disconnect",{})
                    operation["message"] = "应用硬件参数并重新建立零输出连接"
                    touched_worker = True
                    await self.bridge_request("configure",dict(config=config))
                    result = await self.bridge_request("connect",dict(interface=config["hardware"]["interface"]))
                    state,message = connect_outcome(self,result)
                    if state != "done":
                        raise ValueError(message)
                elif persistence_only:
                    pass
                elif plan["mode"]=="live":
                    touched_worker = True
                    result = await self.bridge_request("runtime_config",dict(config=config))
                    update_worker_status(self,result)
                else:
                    touched_worker = True
                    result = await self.bridge_request("configure",dict(config=config))
                    update_worker_status(self,result)
                if generation != self.generation or emergency_seq != self.emergency_seq:
                    raise ValueError("人工清零已优先执行，本次参数未保存")
                if login_changed:
                    await asyncio.to_thread(set_login,config["startup"]["login"])
                check_write(self)
                saved = await asyncio.to_thread(self.settings.save,config,before["revision"])
                if saved["bridge"] != before["bridge"]:
                    self.set_bridge_configuration(saved["bridge"])
                if period_change and hasattr(self.bridge,"source_status"):
                    self.bridge.source_status = dict(self.bridge.source_status,period_ms=saved["hardware"]["period_ms"])
                operation.update(state="done",message="参数已应用并回读" if plan["mode"]=="reconnect" else "参数已保存")
                self.journal.log("control","逐项应用参数",paths=operation["paths"],mode=plan["mode"],config_revision=saved["revision"])
                return dict(config=saved,noop=False,mode=plan["mode"])
            except StaleWrite as exc:
                operation.update(state="failed",message=str(exc))
                raise
            except Exception as exc:
                detail = exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,dict) else {}
                receipt = detail.get("receipt")
                setup_failed = isinstance(receipt,dict) and receipt.get("setup_evidence")
                message = detail["message"] if setup_failed else str(exc)
                if touched_worker:
                    try:
                        check_write(self)
                        if plan["mode"]=="reconnect":
                            await self.bridge_request("disconnect",{})
                            await self.bridge_request("configure",dict(config=before))
                        elif generation==self.generation and emergency_seq==self.emergency_seq:
                            await self.bridge_request("runtime_config" if self.status.get("connection")=="OP" else "configure",dict(config=before))
                    except Exception as rollback:
                        self.journal.log("runtime","参数回退无法确认","error",reason=str(rollback))
                if login_changed:
                    try:
                        await asyncio.to_thread(set_login,before["startup"]["login"])
                    except Exception as rollback:
                        self.journal.log("control","登录启动项回退无法确认","error",reason=str(rollback))
                operation.update(state="failed",message=message)
                self.journal.log("control","参数应用失败","error",paths=operation["paths"],reason=message)
                if setup_failed:
                    raise HTTPException(exc.status_code,dict(detail,paths=operation["paths"])) from exc
                raise SettingError(str(exc),operation["paths"]) from exc
            finally:
                if period_change and hasattr(self.bridge, "pending_period"):
                    self.bridge.pending_period = None

    async def save_config(self,data,revision):
        async with self.config_lock:
            check_write(self)
            config = validate(data)
            if revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取后保存")
            if config == self.settings.data:
                return deepcopy(self.settings.data)
            topology = config["topology"]
            if config["bridge"].get("cards"):
                config["bridge"] = validate_config(config["bridge"],topology["channels"],topology["fingerprint"],
                                                   await asyncio.to_thread(local_addresses))
                check_write(self)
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
                check_write(self)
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
            if hasattr(self,"settings"):
                self.spawn_task(self.presence(False),"web-presence")

    async def presence(self,present):
        self.presence_revision = revision = getattr(self, "presence_revision", 0) + 1
        for delay in (0, .02, .05, .10):
            if delay:
                await asyncio.sleep(delay)
            if revision != self.presence_revision or getattr(self, "stopping", False):
                return
            try:
                await self.bridge_request("web_presence",dict(present=present))
                return
            except (ValueError, HTTPException) as exc:
                reason = str(exc)
        if revision == self.presence_revision and not present and self.status.get("connection") in ("OP","STALE"):
            self.unconfirmed_protection("网页失联保护未确认：" + reason)

    def record_start(self):
        self.begin_recording(self.data_dir / "recordings")

    def invalidate_worker_state(self, reason):
        confirmation = dict(self.status.get("output_confirmation") or {})
        confirmation.update(state="unknown",reason=reason)
        self.status.update(health="FAULT",armed=False,ready=False,ao_valid=False,wkc=None,
                           output_confirmation=confirmation,reason=reason,zero="输出状态无法确认",
                           output_owners=["locked"]*len(self.status.get("output_owners",[])))

    def _select_telemetry_scope(self, scope, session):
        if (scope,session) == (self.connection_scope,self.connection_session):
            return False
        self.connection_scope, self.connection_session = scope, session
        self.recent.clear()
        self.timing = TimingWindow()
        self.timing_summary = self.timing.summarize()
        self.last_summary = 0
        return True

    def _observe_op_telemetry(self, now, samples=()):
        phase = self.status.get("connection")
        if phase not in ("OP","STALE"):
            return
        identity = tuple(self.status.get(key) for key in _ui_sample_scope_fields)
        if identity[:3] != self.worker.current_scope:
            return
        if identity != self.op_telemetry_scope:
            if phase != "OP":
                return
            # 首个 OP 回执开启一次等待期。之后只有本代网页样本能续期。
            self._select_telemetry_scope(identity[:3],identity[3])
            self.op_telemetry_scope = identity
            self.last_update, self.last_ui_cycle = now, 0
        latest = max((sample.get("cycle_seq",sample.get("seq",0)) for sample in samples
                      if tuple(sample.get(key) for key in _ui_sample_scope_fields) == identity), default=0)
        if latest > self.last_ui_cycle:
            self.last_ui_cycle, self.last_update = latest, now

    def check_ui_telemetry_timeout(self, now=None):
        identity = getattr(self,"op_telemetry_scope",None)
        if (self.status.get("connection")=="OP" and identity is not None
                and tuple(self.status.get(key) for key in _ui_sample_scope_fields)==identity
                and identity[:3]==self.worker.current_scope
                and (time.monotonic() if now is None else now)-self.last_update > _UI_TELEMETRY_TIMEOUT):
            self.status["connection"] = "STALE"
            self.invalidate_worker_state("等待通信进程更新")

    def status_for(self,token,*,incremental=False):
        self.check_ui_telemetry_timeout()
        config = display_settings(self.settings)
        recording = self.recording_fields()
        snapshot = dict(self.status,bus_id=config.get("id"),bus_name=config.get("name"),app_version=__version__,controller=self.controller==token,controller_busy=bool(self.controller),
                    **recording,
                    viewer_drops=self.viewer_drops.get(token,0),config_revision=config["revision"],operation=deepcopy(self.operation),
                    journal_error=self.journal.error,manual_lock=self.manual_lock,service_error=self.service_error,
                    protection_error=getattr(self,"protection_error",""),
                    authorization_available=self.can_authorize(),page_revision=next(_page_revisions))
        for field in ("output_owners", "targets", "output_confirmation", "ordinary_output_confirmation",
                      "last_exchange_confirmation", "safety_receipt"):
            if field in snapshot:
                snapshot[field] = deepcopy(snapshot[field])
        snapshot["output_permissions"] = [
            dict(owner_type=owner if owner in ("web","locked") else "tcp",
                 card_id=None if owner in ("web","locked") else owner)
            for owner in snapshot.get("output_owners", [])]
        if incremental:
            return page_status_fields(snapshot, _page_live_fields)
        return dict(snapshot,buses=self.hub.summaries() if self.hub else [],timing=self.timing_summary,bridge=self.bridge.status(),
                    config_error=self.settings.error,channel_profiles=config["channels"],nic=self.nic,
                    events=[{k:e[k] for k in ("id","time_ms","time","category","severity","message") if k in e}
                            for e in self.journal.list(bus_id=config.get("id"),limit=30)],
                    task_health=self.task_health.snapshot())

    async def wait_for_adapter(self, interface, *, automatic=False, boot=False):
        """Only retry adapter readiness. Never retry identity/configuration failures here."""
        def still_requested(retry):
            check_write(self)
            if not automatic:
                return
            current = self.settings.data
            if (self.manual_lock or self.stopping or current["hardware"]["interface"] != interface
                    or boot and not current["startup"]["auto_connect"]
                    or (retry or not boot) and not current["faults"]["auto_reconnect"]):
                raise ValueError("自动连接已取消或固定网卡配置已改变")

        for n, delay in enumerate((0, 1, 2, 5, 10, 30, 30)):
            if delay:
                self.operation.update(state="retrying",retry_s=delay,
                    message=f"等待已保存的专用网卡 · {delay} 秒后第 {n} 次重试 · {reason}")
                await asyncio.sleep(delay)
            still_requested(n)
            try:
                await asyncio.to_thread(check_adapter,interface)
            except (ValueError, OSError, RuntimeError, SubprocessError) as exc:
                if not automatic or not self.settings.data["faults"]["auto_reconnect"] or n == 6:
                    raise
                reason = str(exc) or type(exc).__name__
                if n == 0:
                    self.journal.log("connection","等待固定网卡建立链路","warning",reason=reason)
            else:
                still_requested(n)
                self.operation.update(state="running",retry_s=0,message="网卡就绪，正在核对从站")
                return lambda: still_requested(n)

    async def begin_connect(self,interface,recover=False,*,boot_cards=None):
        if self.operation_task and not self.operation_task.done():
            raise ValueError("接口操作正在进行，请等待完成")
        if self.status.get("connection") == "OP" and self.status.get("interface") == interface:
            return
        ident = secrets.token_hex(8)
        self.operation = dict(id=ident,state="running",message="正在搜索从站、应用配置并建立零输出连接")
        self.status.update(connection="CONNECTING",reason=self.operation["message"])
        intent = check_write(self) or WriteIntent.capture(self)
        async def run():
            try:
                with bind_write(intent):
                    check_write(self)
                    if self.bridge.active and not recover:
                        await self.bridge.stop("更换接口")
                    verify_target = await self.wait_for_adapter(interface, automatic=recover or boot_cards is not None,
                                                               boot=boot_cards is not None)
                    await self.bridge_request("disconnect",{})
                    async with self.config_lock:
                        verify_target()
                        config = deepcopy(self.settings.data)
                        config["hardware"]["interface"] = interface
                        await self.bridge_request("configure",dict(config=config))
                        verify_target()
                        await asyncio.to_thread(self.settings.save,config,config["revision"])
                        verify_target()
                        result = await self.bridge_request("connect",dict(interface=interface))
                    state,message = connect_outcome(self,result)
                    self.operation.update(state=state,message=message)
                    if boot_cards and self.publish_intent is boot_cards and not self.manual_lock:
                        if state == "done":
                            check_write(self)
                            self.boot_scope = WriteIntent.capture(self, submit_before=time.monotonic() + _BOOT_WINDOW)
                        else:
                            boot_cards.clear()
            except asyncio.CancelledError:
                self.operation.update(state="cancelled",message="连接操作已取消")
                if self.status.get("connection") == "CONNECTING":
                    self.status.update(connection="DISCONNECTED", reason=self.operation["message"])
                raise
            except Exception as exc:
                if boot_cards is not None:
                    boot_cards.clear()
                detail = getattr(exc,"detail",None)
                message = detail.get("message") if isinstance(detail,dict) else detail
                self.operation.update(state="failed",message=str(message or str(exc) or type(exc).__name__))
                if self.status.get("connection") == "CONNECTING":
                    self.status.update(connection="DISCONNECTED",reason=self.operation["message"])
                self.journal.log("connection",self.operation["message"],"error")
        self.operation_task = self.spawn_task(run(),"connect-operation")

    def consume_source(self):
        progressed = False
        refresh = getattr(self.worker,"refresh_source_status",None)
        for _ in range(64):
            try:
                packet = self.source.get_nowait()
            except Empty:
                break
            packet_scope = tuple(packet["status"].get(key) for key in ("run_id","bus_id","connection_epoch"))
            if packet.get("retired") or packet_scope!=self.worker.current_scope:
                continue
            state, samples = packet["status"], packet["samples"]
            if refresh is not None:
                latest = samples[-1] if samples else self.bridge.latest_sample
                state = refresh(packet_scope,state,latest)
                if state is None:
                    continue
            if samples and state.get("session") is not None and state.get("connection") == "OP":
                samples = [sample for sample in samples if sample.get("session") == state["session"]]
            progressed |= bool(samples) or state.get("connection") != "OP"
            consumed_ns = time.perf_counter_ns()
            for sample in samples:
                sample["consumed_ns"] = consumed_ns
                sample["source_published_ns"] = packet.get("published_ns",sample.get("published_ns"))
                sample["published_ns"] = sample["source_published_ns"]
            state["channel_profiles"] = self.settings.channel_profiles
            state["sample_profiles"] = packet.get("sample_profiles")
            self.bridge.feed(state,samples)
        return progressed

    async def source_pump(self):
        updated = time.monotonic()
        while True:
            self.task_health.progress("source_pump")
            self.heartbeat()
            if self.consume_source():
                updated = time.monotonic()
            if self.bridge.active and self.worker.is_alive() and time.monotonic()-updated > 1:
                self.bridge.fault("通信进程原始数据过期")
            await asyncio.sleep(.005)

    async def publish_boot_cards(self):
        pending = self.publish_intent
        if not pending or self.boot_scope is None:
            return
        for ident, card in tuple(pending.items()):
            if self.publish_intent is not pending or self.manual_lock or self.stopping:
                return
            if pending.get(ident) is not card:
                continue
            try:
                async with self.config_lock:
                    if self.publish_intent is not pending or pending.get(ident) is not card:
                        continue
                    with bind_write(self.boot_scope):
                        check_write(self)
                        current = next((c for c in self.settings.data["bridge"]["cards"] if c["id"] == ident), None)
                        if current != card.config:
                            raise ValueError("卡配置已改变，原冷启动请求已取消")
                        now = time.monotonic()
                        if now >= self.boot_scope.submit_before or card.attempts >= _BOOT_ATTEMPTS:
                            raise ValueError(f"冷启动等待已结束（共 {card.attempts} 次尝试）：{card.last_rejection or '通信尚未就绪'}")
                        if now < card.retry_at or not self.status.get("ready") or self.bridge.suspended:
                            continue
                        card.attempts += 1
                        if card.listening:
                            await self.bridge.authorize(ident)
                        else:
                            await self.bridge.start(self.status, ident)
                            card.listening = True
                            if card.config.get("authorize_on_boot"):
                                continue
            except BootAdmissionDeferred as exc:
                if self.publish_intent is not pending or pending.get(ident) is not card:
                    continue
                if not card.last_rejection:
                    self.journal.log("connection", f"虚拟卡 {ident} 冷启动等待准入：{exc}", "warning")
                card.last_rejection = str(exc)
                delay = _BOOT_RETRY_DELAYS[min(card.attempts - 1, len(_BOOT_RETRY_DELAYS) - 1)]
                card.retry_at = time.monotonic() + delay
                continue
            except (ValueError, OSError, HTTPException) as exc:
                self.bridge.last_error = str(exc)
                phase = "授权" if card.listening else "监听"
                self.journal.log("connection", f"虚拟卡 {ident} 冷启动{phase}失败：{exc}", "error")
            else:
                if card.last_rejection:
                    self.journal.log("connection", f"虚拟卡 {ident} 冷启动已恢复")
            pending.pop(ident, None)

    async def supervise(self):
        self.task_health.wait("supervise","初始化通信进程",20)
        self.heartbeat()
        await self.bridge_request("configure",dict(config=self.settings.data))
        if self.settings.data["startup"]["auto_connect"] and not self.settings.error and not self.manual_lock:
            interface = self.settings.data["hardware"]["interface"]
            if interface:
                self.publish_intent = {c["id"]: BootCard(deepcopy(c)) for c in self.settings.data["bridge"]["cards"]
                                       if c["enabled"] and c.get("start_on_boot")}
                await self.begin_connect(interface, boot_cards=self.publish_intent)
        retry_at = 0
        while True:
            self.task_health.progress("supervise")
            if self.service_error:
                await asyncio.sleep(.25)
                continue
            if not self.worker.is_alive() and not self.stopping:
                if not retry_at:
                    retry_at = time.monotonic()+1
                    self.journal.log("runtime","通信进程退出，等待重新启动","error",exitcode=self.worker.exitcode,
                                     reason=self.worker.fatal_error,shutdown=self.worker.shutdown_record)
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
                    if desired and not self.manual_lock and self.settings.data["faults"]["auto_reconnect"]:
                        await self.begin_connect(self.settings.data["hardware"]["interface"],recover=True)
                    retry_at = 0
            if self.status.get("ready") and not self.manual_lock:
                try:
                    self.task_health.wait("supervise","恢复监听与已配置启动任务",30)
                    if self.bridge.suspended:
                        with bind_write(WriteIntent.capture(self)):
                            await self.bridge.resume(self.status)
                except (ValueError,OSError,HTTPException) as exc:
                    self.bridge.last_error = str(exc)
                    self.journal.log("connection",f"桥接自动恢复失败：{exc}","error")
            if self.publish_intent:
                self.task_health.wait("supervise","执行逐卡冷启动",30)
                await self.publish_boot_cards()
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
                    if item and item.get("status") != "Up" and self.status.get("connection") in ("OP","STALE"):
                        try:
                            await self.bridge_request("link_fault",dict(reason="网卡链路已断开"))
                        except (ValueError,HTTPException) as fault_error:
                            self.unconfirmed_protection("网卡断链保护未确认：" + str(fault_error))
                except Exception as exc:
                    self.nic = dict(time_ms=time.time()*1000,error=str(exc))
            await asyncio.sleep(.25)

    def consume_worker_updates(self):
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
        collected, current, alarm_batches = [], [], []
        now = time.monotonic()
        recording_drain = None
        for packet in batches:
            state = packet["status"]
            packet_scope = tuple(state.get(key) for key in _worker_scope_fields)
            if self.recording and packet_scope == self.recording_scope and "retired_scope_drained" in packet:
                recording_drain = packet["retired_scope_drained"]
            retired = packet.get("retired") or packet_scope!=self.worker.current_scope
            if not retired:
                current_scope = tuple(self.status.get(key) for key in _worker_scope_fields)
                capture, known = status_order(state), status_order(self.status)
                if packet_scope != current_scope or capture > known or capture == known and not capture[1]:
                    self.status = state
                session = self.status.get("session")
                if self._select_telemetry_scope(packet_scope,session):
                    current.clear()
                identity = (*packet_scope,session)
                ui_samples = [sample for sample in packet["samples"]
                              if tuple(sample.get(key) for key in _ui_sample_scope_fields) == identity]
                if (capture == known and self.status["connection"] == "STALE" and state["connection"] == "OP"
                        and any(sample["cycle_seq"] > self.last_ui_cycle for sample in ui_samples)):
                    self.status = state
                current.extend(ui_samples)
                self._observe_op_telemetry(now,ui_samples)
            for sample in packet["samples"]:
                sample["telemetry_published_ns"] = packet.get("published_ns",sample.get("published_ns"))
                sample["published_ns"] = sample["telemetry_published_ns"]
            collected.extend(packet["samples"])
            alarm_batches.append((packet_scope,packet["status"].get("channels",{}),packet["samples"]))
        if collected:
            consumed_ns = time.perf_counter_ns()
            for sample in collected:
                sample["consumed_ns"] = consumed_ns
            self.timing.add(s for s in current if s["session"]==self.connection_session)
            self.history.add(collected)
            if now-self.last_summary >= .25:
                self.timing_summary = self.timing.summarize()
                self.last_summary = now
            self.recent.extend(current)
            for scope,catalog,rows in alarm_batches:
                tracker = self.alarm_scopes.setdefault(scope,ChannelAlarms())
                for sample in rows:
                    for alarm in tracker.observe(sample,catalog):
                        restored = alarm["restored"]
                        message = "通道报警已恢复" if restored else "通道报警状态变化"
                        record = self.journal.log("alarm",alarm["channel_name"]+" · "+message,
                                                  "info" if restored else "warning",
                                                  fragment_state="none" if restored else "collecting",**alarm)
                        if not restored:
                            self.fault_clips.track(record["event_id"],record["journal_generation"],alarm)
            while len(self.alarm_scopes)>8:
                self.alarm_scopes.popitem(last=False)
            if self.recording:
                identity = ("run_id","bus_id","connection_epoch")
                new_scope = tuple(current[-1][k] for k in identity) if current else self.recording_scope
                recording_rows = [row for row in collected if tuple(row.get(k) for k in identity)==self.recording_scope]
                if recording_rows and not self.csv_writer.submit(recording_rows):
                    self.record_error = self.csv_writer.error or "记录队列已满"
                    self.record_stop()
                elif new_scope != self.recording_scope:
                    # The sample reader emits the retired ring's tail before
                    # samples from its replacement. A status-only HELLO can precede both.
                    recording_drain = recording_drain or "new_samples"
        if self.recording:
            # A FAULT status or disconnect receipt can arrive before the final
            # PDO from the same ring. Keep writing until the sample reader's
            # ordered tail marker or until the finished producer's FIFO is empty.
            if recording_drain is None and not self.worker.is_alive() and self.telemetry.empty():
                recording_drain = "unknown"
            if recording_drain is not None:
                descriptions = {"complete":"该代采样环已排空","missing":"该代尾部有采样缺失",
                                "unknown":"该代尾部完整性无法确认","new_samples":"已收到新代采样"}
                self.record_stop_reason = f"已结束该连接代次的 CSV 记录，{descriptions[recording_drain]}"
                self.record_tail = recording_drain if recording_drain in ("complete","missing") else "unknown"
                self.record_stop()
                severity = "warning" if recording_drain in ("unknown","missing") else "info"
                self.journal.log("control",self.record_stop_reason,severity,recording_scope=self.recording_scope,
                                 new_scope=self.worker.current_scope,drain_state=recording_drain)
        if self.csv_writer and self.csv_writer.error:
            self.record_error = self.csv_writer.error
            self.record_stop()
        if not self.worker.is_alive() and not self.stopping:
            self.status["connection"]="FAULT"
            self.invalidate_worker_state("EtherCAT 工作进程已退出")
        else:
            self.check_ui_telemetry_timeout(now)
        self.console.update(self.status)
        if self.fault_clips.ready and (self.clip_task is None or self.clip_task.done()):
            self.clip_task = self.spawn_task(asyncio.to_thread(self.fault_clips.advance),"fault-fragments")
        if batches or now-self.last_broadcast >= .25:
            self.last_broadcast = now
            page_scope = (*status_scope(self.status), display_settings(self.settings)["revision"])
            incremental = now-self.last_full_broadcast < .25 and self.last_page_scope == page_scope
            if not incremental:
                self.last_full_broadcast, self.last_page_scope = now, page_scope
            common = self.status_for(None, incremental=incremental) if self.clients else None
            for token,queue in tuple(self.clients.items()):
                if queue.full():
                    self.viewer_drops[token] += len(queue.get_nowait()["samples"])
                snapshot = dict(common, controller=self.controller==token, viewer_drops=self.viewer_drops.get(token,0))
                queue.put_nowait(dict(status=snapshot, samples=current, incremental=incremental))

    def drain_tail(self):
        # 原生子进程及接收线程已结束，最后批次仍需进入历史和记录。
        self.consume_source()
        self.consume_worker_updates()

    async def pump(self):
        while True:
            self.consume_worker_updates()
            await asyncio.sleep(.01)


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
from .paths import frontend_root
app.mount("/static/ui",StaticFiles(directory=frontend_root(),check_dir=False),name="frontend")
app.mount("/static",StaticFiles(directory=STATIC),name="static")

@app.middleware("http")
async def revalidate_ui(request, call_next):
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response

@app.get("/")
async def index():
    entry = frontend_root()/"index.html"
    if not entry.is_file():
        raise HTTPException(503,"网页资源尚未构建，请通过 start.ps1 启动或运行 python -m viewer.frontend.build --ensure")
    return FileResponse(entry)

@app.get("/api/status")
async def status(request:Request):
    manager = request.app.state.service
    bus_id = request.query_params.get("bus_id")
    runtime = manager.runtime(bus_id)
    token = request.headers.get("x-viewer-session", "")
    async with _status_serializers:
        snapshot = runtime.status_for(token)
        scope = status_scope(snapshot)
        for field in _scope_fields:
            expected = request.query_params.get(field)
            if expected is not None and str(snapshot.get(field)) != expected:
                raise HTTPException(409, "总线连接代次已改变")
        wire = await asyncio.to_thread(bounded_json, snapshot, STATUS_MAX_BYTES)
    if manager.runtime(bus_id) is not runtime or status_scope(runtime.status) != scope:
        raise HTTPException(409, "总线连接代次已改变")
    if wire is None:
        raise HTTPException(413, "总线状态超过网页读取上限")
    return Response(wire, media_type="application/json", headers={"Cache-Control":"no-store"})

async def worker_request(service,action,args,generation=0):
    intent = None if action == "command_result" else check_write(service)
    if not service.worker.is_alive():
        raise HTTPException(503,"工作进程已退出")
    priority = action in _PRIORITY_ACTIONS
    limit = 256 if priority or action == "command_result" else 224
    if len(service.pending) >= limit:
        if action in ("zero","disconnect") and not getattr(service,"manual_lock", False):
            service.critical_zero()
        raise HTTPException(503,"待确认通信命令达到上限；请查询已有结果或清零停止")
    ident = secrets.token_hex(12)
    service.command_seq += 1
    sequence = service.command_seq
    submitted_scope = service.worker.current_scope
    epoch = submitted_scope[2]
    future = service.pending[ident] = asyncio.get_running_loop().create_future()
    retain = False
    try:
        emergency_seq = service.emergency_seq
        # Admission ends at enqueue. A receipt for a command submitted on time
        # remains meaningful after that deadline.
        if intent is not None:
            intent.check_submission(time.monotonic())
        queue = getattr(service,"protections",service.commands) if priority else service.commands
        queue.put_nowait(dict(id=ident,action=action,args=args,owner=generation,
                                         run_id=service.run_id,bus_id=service.settings.data["id"],
                                         connection_epoch=epoch,command_id=sequence,write_generation=generation,
                                         emergency_seq=emergency_seq,deadline_ns=time.perf_counter_ns()+15_000_000_000))
        answer = await asyncio.wait_for(asyncio.shield(future),timeout=15)
    except Full:
        raise HTTPException(503,"工作进程繁忙")
    except TimeoutError:
        retain = True
        if action != "command_result" and service.worker.is_alive():
            try:
                query = await worker_request(service,"command_result",dict(command_id=sequence,connection_epoch=epoch),generation)
                result = query.get("result") or {}
                if query.get("ok") and result.get("response"):
                    if not future.done():
                        future.set_result(dict(result["response"], run_id=submitted_scope[0],
                                               connection_epoch=epoch, command_id=sequence))
            except HTTPException:
                pass
        if future.done():
            answer = future.result()
        else:
            error = HTTPException(504,dict(message="等待通信进程回执超时；执行结果尚未确认，未重发动作",run_id=submitted_scope[0],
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
    if intent and answer.get("ok") and answer.get("outcome") == "completed":
        intent = remember_write_receipt(intent,action,answer)
    if intent and action in ("scan", "connect") and answer.get("ok"):
        status = answer.get("result") or {}
        new_scope = tuple(status.get(k) for k in ("run_id","bus_id","connection_epoch"))
        # Only this command's matching receipt can advance its own operation.
        if (answer.get("run_id") != submitted_scope[0] or answer.get("connection_epoch") != epoch
                or answer.get("command_id") != sequence or new_scope[:2] != submitted_scope[:2]):
            raise StaleWrite("连接操作回执与原始命令不匹配")
        advance_write_scope(intent,new_scope)
    return answer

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
    from .drivers.catalog import module_catalog
    service = request.app.state.service.runtime(request.query_params.get("bus_id"))
    return dict(document=request.app.state.service.settings.data,buses=request.app.state.service.summaries(),selected_bus_id=service.settings.data["id"],config=service.settings.data,error=service.settings.error,login=await asyncio.to_thread(login_status),
                path=str(service.settings.path),backup=str(service.settings.path.with_suffix(".backup.json")),
                readback=service.status.get("parameter_readback",{}),capabilities=service.status.get("hardware_details",[]),module_catalog=module_catalog())

@app.get("/api/diagnostics/history")
async def history(request:Request,start:float|None=None,end:float|None=None,limit:int=4000):
    samples = request.app.state.service.runtime(request.query_params.get("bus_id")).history
    try:
        return await asyncio.to_thread(samples.query,start,end,limit)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(422, "诊断时间范围无效") from exc


def event_scope(request):
    scope = request.query_params.get("scope", "bus")
    if scope not in ("bus", "all"):
        raise HTTPException(400, "请选择本总线或所有总线")
    return request.query_params.get("bus_id") if scope == "bus" else None


@app.get("/api/events")
async def events(request:Request,category:str="",after:int=0,offset:int=0,limit:int=2000,version:str=""):
    journal = request.app.state.service.journal
    selected_bus = event_scope(request)
    with journal.lock:
        stamp = f"{journal.generation}/{journal.summary_revision}/{selected_bus}/{category}/{after}/{offset}/{limit}"
        if stamp == version:
            return dict(events=None,version=stamp,all_count=len(journal.events),generation=journal.generation,
                        error=journal.error,dropped=journal.dropped)
        rows = journal.list(category,after,bus_id=selected_bus)
        end = max(0,len(rows)-max(0,offset))
        return dict(events=rows[max(0,end-min(2000,max(1,limit))):end],total=len(rows),all_count=len(journal.events),version=stamp,
                    generation=journal.generation,error=journal.error,dropped=journal.dropped)

@app.get("/api/events/{event_id}")
async def event_detail(event_id:str,request:Request,generation:str|None=None):
    journal = request.app.state.service.journal
    generation = generation or journal.generation
    selected_bus = event_scope(request)
    try:
        detail = await asyncio.to_thread(journal.detail,event_id,generation)
        if selected_bus and detail.get("bus_id") != selected_bus:
            raise KeyError("当前总线下没有此事件")
        return dict(event=detail,generation=generation)
    except KeyError as exc:
        raise HTTPException(404,str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409,str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503,str(exc)) from exc

_export_lock = asyncio.Lock()


@app.get("/api/diagnostics/export")
async def export_diagnostics(request:Request, scope:str="bus"):
    manager = request.app.state.service
    if scope not in ("bus", "all"):
        raise HTTPException(400,"请选择本总线或所有总线")
    if _export_lock.locked():
        raise HTTPException(409,"已有诊断导出正在执行，请稍后再试")
    selected = manager.runtime(request.query_params.get("bus_id"))
    bus = display_settings(selected.settings)["id"] if scope=="bus" else None
    # 只在管理循环取得一次状态。压缩、抽稀和读盘都由后台任务完成。
    snapshots = []
    for runtime in ([selected] if bus else list(manager.runtimes.values())):
        snapshot = runtime.status_for("")
        if bus:
            snapshot["buses"] = [item for item in snapshot.get("buses",[]) if item["id"]==bus]
        snapshots.append((snapshot, runtime.history))
    def build():
        output = SpooledTemporaryFile(max_size=4*1024*1024)
        try:
            end = time.time()*1000
            with zipfile.ZipFile(output,"w",zipfile.ZIP_DEFLATED) as z:
                for snapshot, samples in snapshots:
                    prefix = "" if bus else snapshot["bus_id"]+"/"
                    z.writestr(prefix+"诊断状态.json", json.dumps(snapshot, ensure_ascii=False, indent=2))
                    data = samples.query(end-1800000, end, limit=20000)
                    z.writestr(prefix+"诊断历史.json", json.dumps(dict(data,bus_id=snapshot["bus_id"]),ensure_ascii=False))
                manager.journal.export_logs(z, bus)
            output.seek(0)
            return output
        except BaseException:
            output.close()
            raise
    async with _export_lock:
        output = await asyncio.to_thread(build)
    return StreamingResponse(iter(lambda: output.read(256*1024),b""), media_type="application/zip",
            headers={"Content-Disposition":f"attachment; filename=ethercat-diagnostics-{scope}.zip","Cache-Control":"no-store"},
            background=BackgroundTask(output.close))

@app.post("/api/commands")
async def commands(command:Command,request:Request):
    manager = request.app.state.service
    token = request.headers.get("x-viewer-session")
    service = manager.runtime(None if command.action == "zero" else command.args.get("bus_id")) if hasattr(manager,"runtime") else manager
    if request.headers.get("origin") != f"http://{request.headers.get('host')}" or token not in service.clients:
        raise HTTPException(403,"请求需要同源浏览器会话")
    if command.action not in _web_actions or "internal" in command.args:
        raise HTTPException(403,"该操作不属于网页命令接口")
    if command.action != "claim" and service.controller != token:
        raise HTTPException(403,"本页为只读，请先切换管理到本页")
    revoked = set()
    def urgent():
        for runtime in getattr(manager,"runtimes",{"current":service}).values():
            if command.action == "zero" or runtime is service:
                runtime.critical_zero()
                revoked.add(id(runtime))
    if not hasattr(service,"http_requests"):
        service.http_requests = RequestLedger()
    # Capture before the ledger schedules its Task. A retry resolves the original
    # task and never consumes this newly captured intent.
    intent = None if command.action in _unscoped_actions else WriteIntent.capture(service,token)
    async def admitted():
        if command.action in ("arm","bridge_authorize") and not service.can_authorize():
            raise HTTPException(503,"服务任务或关键日志持久化异常，暂停新增输出授权；清零和停止仍可用")
        if intent is None:
            return await execute_command(command,request,revoked=revoked)
        with bind_write(intent):
            try:
                return await execute_command(command,request)
            except SupersededWrite as exc:
                complete = exc.action == command.action and command.action in SINGLE_STEP_DEVICE_ACTIONS
                return dict(id=command.id,ok=complete,outcome="superseded" if complete else "partial",
                            confirmed_action=exc.action,receipt=exc.receipt,
                            error=None if complete else "已有步骤收到执行回执，后续步骤已停止；请核对当前状态")
            except StaleWrite as exc:
                raise HTTPException(409,str(exc)) from exc
    return await service.http_requests.execute(token,command,admitted,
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


async def execute_command(command:Command,request:Request,*,revoked=()):
    manager = request.app.state.service
    token = request.headers.get("x-viewer-session")
    service = manager.runtime(None if command.action == "zero" else command.args.get("bus_id")) if hasattr(manager,"runtime") else manager
    if request.headers.get("origin") != f"http://{request.headers.get('host')}" or token not in service.clients:
        raise HTTPException(403,"请求需要同源浏览器会话")
    action,args = command.action,dict(command.args)
    if hasattr(manager,"runtime") and action != "claim" and not args.get("bus_id"):
        raise HTTPException(400,"命令必须明确指定总线 ID")
    if action == "claim":
        if service.controller not in (None,token) and not args.get("takeover"):
            raise HTTPException(409,"另一页面正在管理，可显式切换到本页")
        if hasattr(manager,"claim"):
            manager.claim(token)
        else:
            service.controller = token
        if hasattr(manager, "presence"):
            await manager.presence(True)
        return dict(id=command.id,ok=True,result=service.status_for(token))
    if service.controller != token:
        raise HTTPException(403,"本页为只读，请先切换管理到本页")
    if getattr(getattr(service,"settings",None), "error", "") and action not in _update_actions | {
            "recovery_preview", "config_save", "zero", "disconnect", "open_config_directory",
            "record_stop", "bridge_stop", "clear_diagnostics"}:
        raise HTTPException(409,"本机配置无法读取，请先在系统设置中恢复备份或重建配置")
    if action not in _unscoped_actions:
        check_write(service)
        if args.get("connection_epoch") != service.worker.current_scope[2]:
            raise HTTPException(409,"连接代次已经改变，请刷新状态后重新提交；旧操作未执行")
    service.heartbeat()
    try:
        extra = {}
        if hasattr(manager,"manage_command") and action in ("bus_add","bus_remove","bus_rename","scan","confirm_topology","zero"):
            if action == "zero":
                extra.update(await manager.manage_command(action,args,token,revoked=revoked))
                service = manager.runtimes.get(args.get("bus_id")) or manager.runtime()
            else:
                extra.update(await manager.manage_command(action,args,token))
                service = manager.runtime(extra.get("selected_bus_id") or args.get("bus_id"))
        elif action == "preview_settings":
            plan = service.settings_plan(args["changes"])
            return dict(id=command.id,ok=True,plan={k:v for k,v in plan.items() if k!="config"})
        elif action == "apply_settings":
            if "review" in args and not isinstance(args["review"],dict):
                raise ValueError("重连影响预览格式无效")
            review = {"impact":args["review"]} if "review" in args else {}
            extra.update(await service.apply_settings(args["changes"],args.get("approved"),**review))
        elif action == "recovery_preview":
            if not manager.settings.error:
                raise ValueError("当前配置正常，无需恢复")
            if args.get("source") == "backup":
                extra["proposed"] = await asyncio.to_thread(manager.settings.backup)
            elif args.get("source") == "defaults":
                extra["proposed"] = settings_defaults()
            else:
                raise ValueError("请选择有效备份或默认配置")
        elif action in _update_actions:
            # No user-supplied path, URL or executable can reach the downloader.
            allowed = {"bus_id","connection_epoch"}
            if action=="download_update":
                allowed.add("version")
            if args.keys()-allowed:
                raise ValueError("更新入口只允许使用项目正式版本")
            extra["update"] = await asyncio.to_thread(update_command,action,args.get("version"))
        elif action == "open_config_directory":
            await asyncio.to_thread(open_config_directory)
        elif action == "clear_diagnostics":
            # 不接收路径参数，也不清空连续诊断历史、CSV 或退出日志。
            scope = args.get("scope", "bus" if hasattr(manager,"runtime") else "all")
            if scope not in ("bus","all"):
                raise ValueError("清理范围无效")
            affected = args.get("bus_id") if scope=="bus" else None
            extra["diagnostics"] = await asyncio.to_thread(service.journal.clear, affected)
            for runtime in getattr(manager,"runtimes",{"current":service}).values():
                if not affected or runtime is service:
                    runtime.fault_clips.clear()
        elif action == "maintenance_read":
            if args.get("target") not in ("parameter","diagnostic"):
                raise ValueError("请选择参数或诊断维护读取")
            owned_zero(service)
            await service.bridge.stop("显式维护读取：停止发布并清零锁定",emergency=True)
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
                before = getattr(manager, "last_import_stop", None)
                try:
                    extra["document"] = await manager.import_configuration(args["config"], args["revision"])
                except (OSError, ValueError, RuntimeError) as exc:
                    evidence = getattr(manager, "last_import_stop", None)
                    if evidence is before or not evidence:
                        raise
                    raise HTTPException(409, dict(message=f"导入未完成，请核对配置与各总线状态。{exc}",
                                                  bus_results=evidence)) from exc
                extra["bus_results"] = manager.last_import_stop
                service = manager.runtime()
                extra.update(config=service.settings.data,selected_bus_id=service.settings.data["id"])
            else:
                extra["config"] = await service.save_config(args["config"],args["revision"])
        elif action == "calibration_two_point":
            extra["calibration"] = two_point(*(args[k] for k in ("x1","y1","x2","y2")))
        elif action == "connect":
            if hasattr(manager,"check_interface"):
                manager.check_interface(service.settings.data["id"],args["interface"])
            await service.begin_connect(args["interface"])
            check_write(service)
            service.manual_lock = False
        elif action == "bridge_preset":
            extra["config"] = service.bridge.make_preset(args["profile"],service.status)
        elif action == "bridge_save":
            extra["config"] = await service.save_bridge(args["config"],args.get("base_config"),args.get("revision"))
        elif action == "bridge_start":
            await service.bridge.start(service.status,args.get("card"))
            check_write(service)
            service.manual_lock = False
        elif action == "bridge_authorize":
            await service.bridge.authorize(args["card"])
            check_write(service)
            service.manual_lock = False
        elif action == "bridge_stop":
            if args.get("card"):
                cancelled_boot = service.publish_intent.pop(args["card"],None)
            else:
                cancelled_boot = service.publish_intent
                service.publish_intent = {}
            if cancelled_boot:
                # A just-registered listener must be visible to this explicit stop.
                async with service.config_lock:
                    check_write(service)
            if args.get("card"):
                extra["card_stop"] = await service.bridge.stop_card(args["card"])
            else:
                extra["card_stops"] = await service.bridge.stop()
        elif action in ("record_start","record_stop"):
            if action=="record_start" and service.status.get("connection")!="OP":
                raise ValueError("请先连接实机")
            getattr(service,action)()
        elif action in _web_device_actions:
            if action in ("zero","disconnect"):
                if id(service) not in revoked:
                    service.critical_zero()
                await service.bridge.stop("全部清零并锁定",emergency=True)
            if action=="disconnect":
                if service.operation_task:
                    service.operation_task.cancel()
            if action in ("set_output","wave"):
                profile = reviewed_output(service.settings.data,service.status,args)
                if action=="set_output" and "engineering" in args:
                    if "voltage" in args:
                        raise ValueError("目标只能使用一种输入单位")
                    args["voltage"] = engineering_voltage(args.pop("engineering"),profile)
            if action in ("arm","encoder_preset"):
                await service.prepare_authorization()
            answer = await worker_request(service,action,args,service.generation)
            if not answer["ok"]:
                if answer.get("outcome")=="unknown":
                    raise HTTPException(504,dict(message=answer.get("error"),outcome="unknown",receipt=answer))
                raise ValueError(answer["error"])
            check_write(service)
            update_worker_status(service,answer.get("result"))
            if action == "disconnect":
                closed = (answer.get("result") or {}).get("safety_receipt") or {}
                extra["close_receipt"] = closed
                if closed.get("kind") == "close_zero":
                    service.unconfirmed_close = closed.get("state") != "acknowledged"
                    service.journal.log("control","断开接口 · "+("输出状态无法确认" if service.unconfirmed_close else "零目标已确认"),
                                        "warning" if service.unconfirmed_close else "info",safety_receipt=closed)
            if action=="arm":
                service.manual_lock = False
        else:
            raise HTTPException(400,"当前管理服务不支持此网页操作")
        if (action not in _update_actions and action not in ("claim","calibration_two_point","clear_diagnostics","apply_settings")
                and not (action == "zero" and "bus_results" in extra)):
            labels = {"connect":"连接接口","disconnect":"断开接口","zero":"全部清零并锁定","arm":"允许网页控制","lock_channel":"清零并锁定通道","set_output":"应用输出目标","wave":"启动波形","stop_wave":"停波清零","record_start":"开始记录","record_stop":"停止记录","bridge_save":"保存虚拟卡配置","bridge_start":"开始监听虚拟卡","bridge_stop":"停止虚拟卡","bridge_authorize":"授权 TCP 控制","apply_settings":"应用参数","config_save":"保存配置","open_config_directory":"打开配置文件夹"}
            service.journal.log("control",labels.get(action,"管理操作"),operation=action,channels=args.get("channels"))
        result = dict(id=command.id,ok=True,result=service.status_for(token),**extra)
        return result
    except StaleWrite:
        raise
    except SettingError as exc:
        raise HTTPException(409,dict(message=str(exc),paths=exc.paths)) from exc
    except (ValueError,OSError,KeyError) as exc:
        raise HTTPException(409,str(exc)) from exc

@app.get("/api/recording")
async def recording(request:Request):
    runtime = request.app.state.service.runtime(request.query_params.get("bus_id"))
    fmt = request.query_params.get("format", "csv")
    try:
        path = runtime.recorded_file(request.query_params.get("recording_id"), fmt)
    except KeyError as exc:
        raise HTTPException(404, exc.args[0]) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not path.is_file():
        raise HTTPException(404, "记录文件已移走")
    return FileResponse(path, filename=path.name, media_type="text/csv" if fmt=="csv" else "application/json",
                        headers={"Cache-Control":"no-store"})

def session_token(resume, known, clients, hiding):
    return resume if resume in known and (resume not in clients or resume in hiding) else secrets.token_urlsafe(24)


class PageQueue(asyncio.Queue):
    def __init__(self):
        super().__init__(maxsize=2)
        self.releasing = asyncio.Event()


_status_serializers = asyncio.Semaphore(2)
_page_serializers = asyncio.Semaphore(2)
_page_json = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)
_scope_fields = ("run_id", "connection_epoch", "session")
_page_minimal_fields = (*_scope_fields, "bus_id", "page_revision", "config_revision", "controller", "controller_busy",
                        "connection", "health", "ready", "armed", "ao_valid")
_page_live_fields = (*_page_minimal_fields, "bus_name", "app_version", "interface", "fingerprint", "period_ms",
                     "wkc", "expected_wkc", "reason", "zero", "errors", "missed", "source_drops", "dropped",
                     "output_owners", "targets", "wave_tasks", "output_confirmation", "manual_lock",
                     "authorization_available", "operation", "recording", "recording_state", "export",
                     "record_error", "record_stop_reason", "recording_id", "recording_info", "record_tail",
                     "previous_recording", "service_error", "journal_error", "protection_error",
                     "manual_zero_channels", "zero_interlock_pending", "close_receipt", "output_permissions")
_page_status_fields = (*_page_live_fields, "timing", "bridge", "buses")


def status_scope(status):
    return tuple(status.get(field) for field in _scope_fields)


def page_status_fields(status, keys):
    return {key:status[key] for key in keys if key in status}


def json_size_bounds(value, limit):
    """Estimate UTF-8 encoder work before allocating a large serialized value."""
    pending = [value]
    lower = upper = 0
    while pending:
        item = pending.pop()
        kind = type(item)
        if kind is dict or kind is OrderedDict:
            size = len(item)
            if lower + 4 * size > limit:
                return limit + 1, limit + 1
            try:
                keys = sum(map(len, item))
            except TypeError:
                keys = sum(len(str(key)) for key in item)
            lower += 1 + 4 * size + keys
            upper += 2 + 5 * size + 6 * keys
            pending.extend(item.values())
        elif kind in (list, tuple):
            size = len(item)
            if lower + size > limit:
                return limit + 1, limit + 1
            lower += size + 1
            upper += size + 2
            pending.extend(item)
        elif kind is str:
            lower += 2 + len(item)
            upper += 2 + 6 * len(item)
        else:
            lower += 1
            upper += max(32, item.bit_length() + 1) if kind is int else 32
        if lower > limit:
            break
    return lower, upper


def bounded_json(value, limit):
    """Reject an over-budget value and bound intermediate JSON allocations."""
    if limit < 0:
        return None
    lower, upper = json_size_bounds(value, limit)
    if lower > limit:
        return None
    if upper <= max(limit, 2 * HELLO_MAX_BYTES):
        wire = _page_json.encode(value)
        return wire if utf8_size(wire) <= limit else None

    parts = []
    for part in _page_json.iterencode(value):
        limit -= utf8_size(part)
        if limit < 0:
            return None
        parts.append(part)
    return "".join(parts)


def utf8_size(value):
    return len(value) if value.isascii() else len(value.encode("utf-8"))


def page_message(kind, status, latest_first, available, *, token=None, viewer_drops=0, incremental=False):
    """Fit the newest complete samples and a full or scoped status in one text frame."""
    hello = kind == "hello"
    identity = {key:status[key] for key in ("bus_id", *_scope_fields) if key in status}
    query = {key:value for key, value in identity.items() if value is not None}
    url = "/api/status" + ("?" + urlencode(query) if query else "")
    metadata = dict(kind=kind, bus_id=identity.get("bus_id"), status_url=url)
    if hello:
        metadata["token"] = token

    def suffix(count):
        if hello:
            replay = dict(available=available, returned=count, max_samples=HELLO_MAX_SAMPLES,
                          max_message_bytes=HELLO_MAX_BYTES)
            return ',"replay":' + _page_json.encode(replay) + ',"samples":['
        return f',"viewer_drops":{viewer_drops + available - count},"samples":['

    def header(snapshot, complete, patch=False):
        fields = _page_json.encode(dict(metadata, status_complete=complete, status_incremental=patch))[:-1] + ',"status":'
        remaining = HELLO_MAX_BYTES - utf8_size(fields) - len(suffix(0)) - 2
        encoded = bounded_json(snapshot, remaining)
        return None if encoded is None else fields + encoded

    prefix = header(status, not incremental, incremental)
    if prefix is None:
        compact = page_status_fields(status, _page_status_fields)
        prefix = header(compact, False)
    if prefix is None:
        minimal = page_status_fields(status, _page_minimal_fields)
        prefix = header(minimal, False)
    used = utf8_size(prefix) + 2  # closing array and object
    rows = []
    for sample in islice(latest_first, HELLO_MAX_SAMPLES):
        remaining = HELLO_MAX_BYTES - used - bool(rows) - len(suffix(len(rows) + 1))
        row = bounded_json(sample, remaining)
        if row is None:
            break
        rows.append(row)
        used += utf8_size(row) + (len(rows) > 1)
    return prefix + suffix(len(rows)) + ",".join(reversed(rows)) + "]}", available - len(rows)


def hello_message(token, status, latest_first, available):
    return page_message("hello", status, latest_first, available, token=token)[0]


@app.websocket("/ws")
async def websocket(ws:WebSocket):
    if ws.headers.get("origin") != f"http://{ws.headers.get('host')}":
        await ws.close(code=1008)
        return
    service = ws.app.state.service
    await ws.accept()
    resume = ws.query_params.get("resume")
    previous = service.clients.get(resume)
    if previous is not None and resume not in service.page_hiding:
        # On reload the new handshake can precede the old socket's pagehide
        # or close. A genuinely live tab keeps its own token after this wait.
        try:
            await asyncio.wait_for(previous.releasing.wait(), .25)
        except TimeoutError:
            pass
    token = session_token(resume, service.known_sessions, service.clients, service.page_hiding)
    service.page_hiding.discard(token)
    service.known_sessions.add(token)
    if len(service.known_sessions)>128:
        service.known_sessions.intersection_update(set(service.clients)|{token})
    queue = service.clients[token] = PageQueue()
    service.viewer_drops[token] = 0
    if service.controller is None:
        if hasattr(service,"claim"):
            service.claim(token)
        else:
            service.controller = token
    requested_bus = ws.query_params.get("bus_id")
    if hasattr(service, "runtime"):
        try:
            runtime = service.runtime(requested_bus)
        except HTTPException:
            runtime = service.runtime()
    else:
        runtime = service
    if token == service.controller:
        runtime.spawn_task(service.presence(True),"web-presence")
    async def receive():
        while True:
            message = await ws.receive_text()
            if message == "pagehide" and service.clients.get(token) is queue:
                service.page_hiding.add(token)
                queue.releasing.set()
    async def send():
        while service.clients.get(token) is queue:
            packet = await queue.get()
            async with _page_serializers:
                if service.clients.get(token) is not queue:
                    return
                samples = packet["samples"]
                wire, omitted = await asyncio.to_thread(page_message, "samples", packet["status"], reversed(samples),
                                                       len(samples), viewer_drops=service.viewer_drops[token],
                                                       incremental=packet.get("incremental", False))
            if service.clients.get(token) is queue:
                service.viewer_drops[token] += omitted
                await ws.send_text(wire)
    tasks = []
    try:
        async with _page_serializers:
            snapshot = runtime.status_for(token)
            if hasattr(service, "runtimes") and not snapshot.get("bus_id"):
                bus_id = next(ident for ident, value in service.runtimes.items() if value is runtime)
                snapshot = dict(snapshot, bus_id=bus_id)
            recent = runtime.recent
            tail = tuple(islice(reversed(recent), HELLO_MAX_SAMPLES))
            hello = await asyncio.to_thread(hello_message, token, snapshot, tail, len(recent))
        await ws.send_text(hello)
        tasks = [asyncio.create_task(receive()),asyncio.create_task(send())]
        await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
    except (WebSocketDisconnect,RuntimeError):
        pass
    finally:
        queue.releasing.set()
        service.detach(token,queue)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
