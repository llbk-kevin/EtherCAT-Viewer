"""多个独立 EtherCAT 主站的生命周期、会话与显式命令路由。"""
import asyncio
from copy import deepcopy
import secrets
import time

from .diagnostics import Journal
from .paths import data_root
from .settings import Settings, BusSettings, bus_defaults
from .settings import validate
from .system import set_login
from .console import console_message, log_stop


class BusJournal:
    """共享日志文件的总线来源标签。"""
    def __init__(self, journal, settings):
        self.journal, self.settings = journal, settings

    def __getattr__(self, name):
        return getattr(self.journal,name)

    def log(self, category, message, severity="info", **details):
        data = self.settings.data
        details.update(bus_id=data["id"],bus_name=data["name"])
        return self.journal.log(category,message,severity,**details)


class BusManager:
    def __init__(self, runtime_type):
        self.settings = Settings()
        self.runtime_type = runtime_type
        self.runtimes = {}
        self.tasks = {}
        self.clients, self.viewer_drops = {}, {}
        self.known_sessions, self.page_hiding = set(), set()
        self.controller = None
        self.journal = Journal(data_root()/"logs"/"diagnostics")
        self.results = {}
        self.lock = asyncio.Lock()
        for bus in self.settings.data["buses"]:
            self.add_runtime(bus["id"])

    def add_runtime(self, bus_id):
        settings = BusSettings(self.settings,bus_id)
        runtime = self.runtime_type(settings,BusJournal(self.journal,settings),self)
        runtime.clients, runtime.viewer_drops = self.clients, self.viewer_drops
        runtime.controller = self.controller
        self.runtimes[bus_id] = runtime
        return runtime

    def start_runtime(self, runtime):
        self.tasks[runtime.settings.data["id"]] = [
            asyncio.create_task(task()) for task in (runtime.pump,runtime.source_pump,runtime.supervise)
        ]

    def start(self):
        for runtime in self.runtimes.values():
            self.start_runtime(runtime)

    def runtime(self, bus_id=None):
        if bus_id is None:
            return next(iter(self.runtimes.values()))
        if bus_id not in self.runtimes:
            from fastapi import HTTPException
            raise HTTPException(404,"指定的总线不存在")
        return self.runtimes[bus_id]

    def summaries(self):
        return [dict(id=ident,name=runtime.settings.data["name"],
                     interface=runtime.settings.data["hardware"]["interface"],
                     connection=runtime.status.get("connection"),reason=runtime.status.get("reason",""),
                     period_ms=runtime.status.get("period_ms"),wkc=runtime.status.get("wkc"),
                     expected_wkc=runtime.status.get("expected_wkc"),
                     station_count=len(runtime.status.get("topology",{}).get("stations",[])))
                for ident,runtime in self.runtimes.items()]

    def claim(self, token):
        self.controller = token
        for runtime in self.runtimes.values():
            runtime.controller = token

    def status_for(self, token):
        return self.runtime().status_for(token)

    @property
    def recent(self):
        return self.runtime().recent

    async def presence(self, present):
        await asyncio.gather(*(r.presence(present) for r in self.runtimes.values()))

    def detach(self, token, queue=None):
        if queue is not None and self.clients.get(token) is not queue:
            return
        self.clients.pop(token,None)
        self.viewer_drops.pop(token,None)
        if self.controller == token:
            self.claim(None)
        if not self.clients:
            asyncio.create_task(self.presence(False))

    def check_interface(self, bus_id, interface):
        for ident,runtime in self.runtimes.items():
            if ident != bus_id and runtime.settings.data["hardware"]["interface"].upper() == interface.upper():
                raise ValueError("该物理网卡已绑定到另一条总线")

    async def manage_command(self, action, args, token):
        if action == "zero":
            # 先同时撤销全部租约，之后独立等待每条总线的回执。
            for runtime in self.runtimes.values():
                runtime.critical_zero()
            async def zero(ident,runtime):
                try:
                    await runtime.bridge.stop("全部总线清零并锁定")
                    answer = await runtime.bridge_request("zero",{})
                    runtime.status.update(answer or {})
                    return dict(bus_id=ident,ok=True,zero=runtime.status.get("zero"))
                except Exception as exc:
                    return dict(bus_id=ident,ok=False,error=str(exc),zero="输出状态无法确认")
            results = await asyncio.gather(*(zero(i,r) for i,r in self.runtimes.items()))
            return dict(bus_results=results)
        async with self.lock:
            if action == "bus_add":
                data = deepcopy(self.settings.data)
                bus = bus_defaults(secrets.token_hex(12),args.get("name") or f"总线 {len(data['buses'])+1}")
                data["buses"].append(bus)
                await asyncio.to_thread(self.settings.save,data,data["revision"])
                self.start_runtime(self.add_runtime(bus["id"]))
                return dict(selected_bus_id=bus["id"])
            runtime = self.runtime(args.get("bus_id"))
            bus_id = runtime.settings.data["id"]
            if action == "bus_remove":
                if len(self.runtimes) == 1:
                    raise ValueError("至少保留一条总线")
                if runtime.status.get("connection") not in ("DISCONNECTED","FAULT") or runtime.bridge.active:
                    raise ValueError("请先停止该总线的虚拟卡并断开接口")
                await self.close_runtime(bus_id)
                data = deepcopy(self.settings.data)
                data["buses"] = [b for b in data["buses"] if b["id"] != bus_id]
                await asyncio.to_thread(self.settings.save,data,data["revision"])
                self.runtimes.pop(bus_id)
                return dict(selected_bus_id=next(iter(self.runtimes)))
            if action == "bus_rename":
                data = deepcopy(runtime.settings.data)
                data["name"] = args["name"]
                await asyncio.to_thread(runtime.settings.save,data,data["revision"])
                return {}
            if action == "scan":
                interface = args["interface"]
                self.check_interface(bus_id,interface)
                if runtime.status.get("connection") == "OP":
                    raise ValueError("请先断开当前总线再重新发现")
                await runtime.bridge_request("disconnect",{})
                await runtime.bridge_request("configure",dict(config=runtime.settings.data))
                result = await runtime.bridge_request("scan",dict(interface=interface))
                runtime.status.update(result or {})
                return dict(discovered=runtime.status.get("topology"))
            if action == "confirm_topology":
                async with runtime.config_lock:
                    result = await runtime.bridge_request("confirm_topology",dict(fingerprint=args["fingerprint"]))
                    candidate = result.pop("bus_config")
                    current = runtime.settings.data
                    for ident, profile in candidate["channels"].items():
                        if ident in current["channels"]:
                            profile["name"] = current["channels"][ident]["name"]
                    saved = await asyncio.to_thread(runtime.settings.save,candidate,current["revision"])
                    runtime.status.update(result)
                    return dict(config=saved)
        raise ValueError("未知总线操作")

    async def import_configuration(self, document, revision):
        checked = validate(document)
        if not checked["buses"]:
            raise ValueError("配置至少包含一条总线")
        async with self.lock:
            if revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取")
            await self.manage_command("zero",{},self.controller)
            await asyncio.gather(*(r.bridge_request("disconnect",{}) for r in self.runtimes.values()))
            before = deepcopy(self.settings.data)
            await asyncio.gather(*(self.close_runtime(i) for i in self.runtimes))
            try:
                if checked["startup"]["login"] != before["startup"]["login"]:
                    await asyncio.to_thread(set_login,checked["startup"]["login"])
                await asyncio.to_thread(self.settings.save,checked,revision)
            except Exception:
                if checked["startup"]["login"] != before["startup"]["login"]:
                    await asyncio.to_thread(set_login,before["startup"]["login"])
                raise
            finally:
                self.runtimes.clear()
                for bus in self.settings.data["buses"]:
                    runtime = self.add_runtime(bus["id"])
                    runtime.manual_lock = True
                    self.start_runtime(runtime)
            return self.settings.data

    async def close_runtime(self, bus_id):
        runtime = self.runtimes[bus_id]
        runtime.stop.set()
        if runtime.operation_task:
            runtime.operation_task.cancel()
        await runtime.bridge.stop("服务退出",shutdown=True)
        await asyncio.to_thread(runtime.worker.join,2.5)
        tasks = self.tasks.pop(bus_id,[])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        if runtime.worker.is_alive():
            log_stop("worker_stop_timeout",bus_id=bus_id,worker_pid=runtime.worker.pid,zero="unknown")
            runtime.worker.terminate()
            await asyncio.to_thread(runtime.worker.join,.25)
        for stamp,ident,generation in runtime.fault_clips:
            self.journal.update(ident,generation,fragment_state="incomplete",
                                after=runtime.history.query(stamp-5000,time.time()*1000,2000))

    async def close(self):
        console_message("正在停止各条 EtherCAT 总线并确认零输出…")
        await asyncio.gather(*(self.close_runtime(i) for i in self.runtimes))
        await asyncio.to_thread(self.journal.close)
