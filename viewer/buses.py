"""多个独立 EtherCAT 主站的生命周期、会话与显式命令路由。"""
import asyncio
from copy import deepcopy
from fastapi import HTTPException
import secrets
import time

from .diagnostics import Journal
from .paths import data_root
from .settings import Settings, BusSettings, bus_defaults, display_settings, validate, validate_bus
from .topology import confirm
from .adapters import check_adapter
from .system import set_login
from .console import console_message, log_stop
from .requests import RequestLedger, check_write, owned_zero, update_worker_status


def reconcile_cards(candidate, current, reviewed, reset_modules):
    """Keep stable mappings; an absent physical output must never follow an ordinal."""
    bridge, top = candidate["bridge"], candidate["topology"]
    if (bridge["fingerprint"] == top["fingerprint"] and
            current["topology"]["fingerprint"] == top["fingerprint"]):
        return
    if bridge["cards"] and reviewed is not True:
        raise ValueError("拓扑已变化，请先核对虚拟卡映射和受影响的输出")
    known = {kind: {c["id"] for c in group if c.get("module_id") not in reset_modules}
             for kind,group in top["channels"].items()}
    for card in bridge["cards"]:
        affected = False
        for side in ("ai","ao"):
            for index, ident in enumerate(card[side]):
                if ident is not None and ident not in known[side]:
                    affected = True
                    card[side][index] = None
                    if side == "ao":
                        card["ao_writable"][index] = False
        retained = [ident for ident in card["typed"] if ident in known["typed"]]
        if affected or retained != card["typed"]:
            card.update(typed=retained,enabled=False,authorize_on_boot=False,start_on_boot=False)
            if not retained and not card["ai"]:
                card["ai"] = [None]
    bridge["fingerprint"] = top["fingerprint"]


class BusJournal:
    """共享日志文件的总线来源标签。"""
    def __init__(self, journal, settings):
        self.journal, self.settings = journal, settings

    def __getattr__(self, name):
        return getattr(self.journal,name)

    def log(self, category, message, severity="info", **details):
        data = display_settings(self.settings)
        details.update(bus_id=data["id"],bus_name=data["name"])
        return self.journal.log(category,message,severity,**details)


def confirmed_zero(runtime, ident, status):
    """仅接受当前主站给出的整组物理零目标回执。单独的成功文本和旧保护动作都不足够。"""
    if (not isinstance(status, dict) or status.get("bus_id") != ident or status.get("connection") != "OP"
            or status.get("zero_interlock_pending") is not False):
        return False
    scope = tuple(status.get(k) for k in ("run_id", "bus_id", "connection_epoch"))
    if scope != runtime.worker.current_scope:
        return False
    receipt = status.get("safety_receipt") or {}
    expected = status.get("expected_wkc")
    if (receipt.get("kind") != "zero_request" or receipt.get("state") != "acknowledged"
            or type(expected) is not int or expected <= 0 or receipt.get("wkc") != expected
            or status.get("wkc") != expected):
        return False
    channels = (status.get("channels") or {}).get("ao")
    if not isinstance(channels, list):
        return False
    ids = [channel["id"] for channel in channels]
    if status.get("output_owners") != ["locked"] * len(ids) or status.get("manual_zero_channels") != ids:
        return False
    fields = [status.get("targets"), receipt.get("requested")]
    return all(isinstance(values, list) and len(values) == len(ids)
               and all(type(x) in (int, float) and x == 0 for x in values) for values in fields)


class BusManager:
    def __init__(self, runtime_type, *, settings=None, data_dir=None):
        # 专项实验可传入独立配置和日志目录，生产 HTTP 接口不接收文件路径。
        self.settings = Settings() if settings is None else settings
        self.data_dir = data_root() if data_dir is None else data_dir
        self.runtime_type = runtime_type
        self.runtimes = {}
        self.tasks = {}
        self.clients, self.viewer_drops = {}, {}
        self.known_sessions, self.page_hiding = set(), set()
        self.controller = None
        self.journal = Journal(self.data_dir/"logs"/"diagnostics")
        self.results = {}
        self.http_requests = RequestLedger()
        self.closing = False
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
        if self.closing:
            raise RuntimeError("管理服务正在退出，不能创建新的总线任务")
        self.tasks[runtime.settings.data["id"]] = [
            runtime.spawn_task(task(),task.__name__,critical=True) for task in (runtime.pump,runtime.source_pump,runtime.supervise)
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
        return [dict(id=ident,name=config["name"],
                     interface=config["hardware"]["interface"],
                     health=runtime.status.get("health"),
                     protection_error=getattr(runtime, "protection_error", ""),
                     service_error=getattr(runtime, "service_error", ""),
                     connection=runtime.status.get("connection"),reason=runtime.status.get("reason",""),
                     period_ms=runtime.status.get("period_ms"),wkc=runtime.status.get("wkc"),
                     expected_wkc=runtime.status.get("expected_wkc"),
                     station_count=len(runtime.status.get("topology",{}).get("stations",[])))
                 for ident,runtime in self.runtimes.items() for config in [display_settings(runtime.settings)]]

    def claim(self, token):
        old = self.controller
        if old is not None and old != token and hasattr(self, "http_requests"):
            self.http_requests.end_authority(old)
        self.controller = token
        for runtime in self.runtimes.values():
            runtime.controller = token

    def status_for(self, token):
        return self.runtime().status_for(token)

    @property
    def recent(self):
        return self.runtime().recent

    async def presence(self, present):
        if (self.controller is not None) != present:
            return
        await asyncio.gather(*(r.presence(present) for r in self.runtimes.values()))

    def detach(self, token, queue=None):
        if queue is not None and self.clients.get(token) is not queue:
            return
        self.clients.pop(token,None)
        self.viewer_drops.pop(token,None)
        if self.controller == token:
            self.claim(None)
            self.runtime().spawn_task(self.presence(False),"web-presence")

    def check_interface(self, bus_id, interface):
        for ident,runtime in self.runtimes.items():
            if ident != bus_id and runtime.settings.data["hardware"]["interface"].upper() == interface.upper():
                raise ValueError("该物理网卡已绑定到另一条总线")

    def check_write_runtime(self):
        intent = check_write()
        if intent:
            intent.check(self.runtime(intent.scope[1]))

    async def manage_command(self, action, args, token, *, revoked=()):
        if action == "zero":
            # 先同时撤销全部租约，之后独立等待每条总线的回执。
            for runtime in self.runtimes.values():
                if id(runtime) not in revoked:
                    owned_zero(runtime)
            async def zero(ident,runtime):
                try:
                    await runtime.bridge.stop("全部总线清零并锁定",emergency=True)
                    answer = await runtime.bridge_request("zero",{})
                    checked = confirmed_zero(runtime, ident, answer)
                    update_worker_status(runtime,answer)
                    if checked:
                        runtime.protection_error = ""
                    row = dict(bus_id=ident, ok=checked, zero="零目标已收到 WKC 确认" if checked else "输出状态无法确认",
                               safety_receipt=answer.get("safety_receipt"))
                except Exception as exc:
                    row = dict(bus_id=ident,ok=False,error=str(exc) or type(exc).__name__,zero="输出状态无法确认")
                if hasattr(runtime, "journal"):
                    runtime.journal.log("control", "人工锁零 · " + row["zero"], "info" if row["ok"] else "warning",
                                        action="zero", safety_receipt=row.get("safety_receipt"), reason=row.get("error"))
                return row
            results = await asyncio.gather(*(zero(i,r) for i,r in self.runtimes.items()))
            return dict(bus_results=results)
        async with self.lock:
            self.check_write_runtime()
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
                try:
                    check_write(runtime)
                    await asyncio.to_thread(self.settings.save,data,data["revision"])
                except Exception:
                    replacement = self.add_runtime(bus_id)
                    replacement.manual_lock = True
                    self.start_runtime(replacement)
                    raise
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
                await asyncio.to_thread(check_adapter,interface)
                check_write(runtime)
                await runtime.bridge_request("disconnect",{})
                candidate = deepcopy(runtime.settings.data)
                candidate["hardware"]["interface"] = interface
                await runtime.bridge_request("configure",dict(config=candidate))
                result = await runtime.bridge_request("scan",dict(interface=interface))
                update_worker_status(runtime,result)
                response = dict(discovered=runtime.status.get("topology"))
                intent = check_write(runtime)
                if intent and intent.confirmed_action == action and intent.receipt.get("setup_evidence"):
                    response["receipt"] = intent.receipt
                return response
            if action == "confirm_topology":
                async with runtime.config_lock:
                    check_write(runtime)
                    discovered = runtime.status.get("topology",{})
                    if not args.get("fingerprint") or args["fingerprint"]!=discovered.get("fingerprint"):
                        raise ValueError("发现结果已更新，请重新核对拓扑")
                    current = runtime.settings.data
                    if "review_revision" in args and args["review_revision"] != current["revision"]:
                        raise ValueError("扫描后配置已经变化，请刷新并重新核对通道映射")
                    # 扫描只拥有拓扑/接口，不能覆盖扫描期间新保存的卡、启动项或参数。
                    candidate = deepcopy(current)
                    candidate["topology"] = confirm(discovered)
                    reset = {m["id"] for m in discovered["modules"] if m.get("requires_new_parameters")}
                    reconcile_cards(candidate, current, args.get("review_mappings"),reset)
                    candidate["hardware"]["interface"] = runtime.status["interface"]
                    valid_channels = {row["id"] for rows in candidate["topology"]["channels"].values()
                                      for row in rows if row.get("module_id") not in reset}
                    valid_modules = {row["id"] for row in candidate["topology"]["modules"]} - reset
                    valid_outputs = {row["id"] for row in candidate["topology"]["channels"]["ao"]} & valid_channels
                    candidate["channels"] = {ident:profile for ident,profile in current["channels"].items() if ident in valid_channels}
                    candidate["modules"] = {ident:profile for ident,profile in current["modules"].items() if ident in valid_modules}
                    for kind,rules in candidate["faults"]["policies"].items():
                        candidate["faults"]["policies"][kind] = {ident:rule for ident,rule in rules.items() if ident in valid_outputs}
                    candidate = validate_bus(candidate)
                    result = await runtime.bridge_request("confirm_topology",dict(config=candidate,fingerprint=args["fingerprint"]))
                    check_write(runtime)
                    result.pop("bus_config",None)
                    saved = await asyncio.to_thread(runtime.settings.save,candidate,current["revision"])
                    runtime.set_bridge_configuration(saved["bridge"])
                    update_worker_status(runtime,result)
                    return dict(config=saved)
        raise ValueError("未知总线操作")

    async def stop_for_import(self):
        previous = {i:deepcopy(getattr(r,"status",{})) for i,r in self.runtimes.items()}
        result = await self.manage_command("zero",{},self.controller)
        zeros = {row["bus_id"]:row for row in (result or {}).get("bus_results",[])}
        check_write()
        closed = await asyncio.gather(*(r.bridge_request("disconnect",{}) for r in self.runtimes.values()),
                                      return_exceptions=True)
        evidence = []
        for (ident, runtime), reply in zip(self.runtimes.items(), closed):
            old, zero = previous[ident], zeros.get(ident,{})
            name = old.get("bus_name") or (runtime.settings.data["name"] if hasattr(runtime,"settings") else ident)
            latest = old.get("safety_receipt") or {}
            prior_zero = latest.get("kind") == "close_zero" and latest.get("state") == "acknowledged"
            operated = (old.get("connection") in ("OP","STALE") or bool(getattr(runtime,"unconfirmed_close",False))
                        or (bool(old.get("session")) and not prior_zero))
            clean = not isinstance(reply, BaseException)
            closing = (reply.get("safety_receipt") or {}) if isinstance(reply,dict) else {}
            if clean and reply:
                update_worker_status(runtime,reply)
            ack = closing.get("kind") == "close_zero" and closing.get("state") == "acknowledged"
            ok = clean and (not operated or ack)
            runtime.unconfirmed_close = not ok
            row = dict(bus_id=ident,bus_name=name,ok=ok,zero=zero,disconnected=clean,
                       close_receipt=closing,previous_session=old.get("session"),
                       result="已确认零目标" if ack or prior_zero else "此前未运行" if ok else "输出状态无法确认")
            if not clean:
                row["error"] = str(reply) or type(reply).__name__
            evidence.append(row)
            if hasattr(runtime,"journal"):
                runtime.journal.log("control","导入前断开核对 · "+row["result"],
                                    "info" if ok else "error",import_stop=row)
        self.last_import_stop = evidence
        failed = [r["bus_name"] for r in evidence if not r["ok"]]
        if failed:
            raise HTTPException(409,dict(message="、".join(failed)+" 零输出或断开无法确认，已保留原配置。请核对实机并重新确认清零",
                                         bus_results=evidence))

    async def import_configuration(self, document, revision):
        checked = validate(document)
        if not checked["buses"]:
            raise ValueError("配置至少包含一条总线")
        async with self.lock:
            self.check_write_runtime()
            if revision != self.settings.data["revision"]:
                raise ValueError("配置已更新，请重新读取")
            await self.stop_for_import()
            check_write()
            before = deepcopy(self.settings.data)
            await asyncio.gather(*(self.close_runtime(i) for i in self.runtimes))
            try:
                check_write()
                if checked["startup"]["login"] != before["startup"]["login"]:
                    await asyncio.to_thread(set_login,checked["startup"]["login"])
                save = self.settings.replace_invalid if self.settings.error else self.settings.save
                await asyncio.to_thread(save,checked,revision)
            except Exception:
                if checked["startup"]["login"] != before["startup"]["login"]:
                    await asyncio.to_thread(set_login,before["startup"]["login"])
                raise
            finally:
                self.runtimes.clear()
                if not self.closing:
                    for bus in self.settings.data["buses"]:
                        runtime = self.add_runtime(bus["id"])
                        runtime.manual_lock = True
                        self.start_runtime(runtime)
            return self.settings.data

    async def close_runtime(self, bus_id):
        runtime = self.runtimes[bus_id]
        runtime.task_health.closing = True
        runtime.stopping = True
        runtime.worker.stop()
        if runtime.operation_task:
            runtime.operation_task.cancel()
        await runtime.bridge.stop("服务退出",shutdown=True)
        await asyncio.to_thread(runtime.worker.join,2.5)
        if runtime.worker.is_alive():
            log_stop("worker_stop_timeout",bus_id=bus_id,worker_pid=runtime.worker.pid,zero="unknown")
            runtime.worker.terminate()
            await asyncio.to_thread(runtime.worker.join,6)
            if runtime.worker.is_alive():
                raise RuntimeError("通信进程及其接收线程尚未退出，保留总线以继续收尾")
        runtime.drain_tail()
        tasks = self.tasks.pop(bus_id,[])
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        remaining = list(runtime.background_tasks)
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining,return_exceptions=True)
        runtime.record_stop()
        if runtime.csv_writer:
            await asyncio.to_thread(runtime.csv_writer.close,2)
        await asyncio.to_thread(runtime.fault_clips.finish)

    async def close(self):
        console_message("正在停止各条 EtherCAT 总线并确认零输出…")
        self.closing = True
        await self.http_requests.close()
        await asyncio.gather(*(self.close_runtime(i) for i in self.runtimes))
        await asyncio.to_thread(self.journal.close)
