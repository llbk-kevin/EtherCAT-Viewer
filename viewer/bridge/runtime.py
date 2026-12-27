"""异步 TCP 服务；所有物理输出经通信进程校验及 PDO 回执。"""
import asyncio
from collections import deque
import ipaddress
import json
import math
import socket
import struct
import time
import uuid

from ..console import console_message
from ..contracts.state import status_order
from ..generator import build_table
from ..pdo import raw_voltage, volts
from .config import empty_config, local_addresses, preset, validate_config
from . import protocol as p
from .subscription import METADATA_MODES, Profiles, public_card, mapped_catalog, projected_receipt
from .sampling import (SOURCE_GAPS, Sampler, source_checkpoint, source_discontinuity,
                       source_identity, source_unavailable)


class UnsupportedCommand(ValueError):
    pass


SOURCE_BATCH_MS = 5
_SOURCE_EPOCH = ("run_id", "connection_epoch")
_SOURCE_SESSION = (*_SOURCE_EPOCH, "session")


def _different_source(left, right, fields):
    return any(left.get(key) is not None and right.get(key) is not None and left[key] != right[key] for key in fields)


class Card:
    def __init__(self, config):
        self.config = config
        self.sessions = set()
        self.controller = None
        self.authorized = False
        self.ever_authorized = False
        self.last_error = ""
        self.last_stats = {}
        self.release_lock = asyncio.Lock()
        self.stop_lock = asyncio.Lock()
        self.stopping = False
        self.stop_protection = None


class Bridge:
    def __init__(self, request, critical, bus_id="default", *, authorization_guard=None):
        self.request, self.critical = request, critical
        self.bus_id = bus_id
        self.config, self.last_error = empty_config(), ""
        self.cards, self.servers = {}, []
        self.channels = {"ai": [], "ao": []}
        self.source_status = {}
        self._retired_source_epochs = deque(maxlen=64)
        self.last_source_ns = 0
        self.latest_sample = {}
        self.active = self.stopping = False
        self.events = deque(maxlen=30)
        self.samples = deque(maxlen=10001)
        self.native_hz = None
        self.seen_tcp = False
        self.persist_lock = asyncio.Lock()
        self.close_tasks = set()
        self.server_cards = {}
        self.suspended = False
        self.authorization_guard = authorization_guard
        self.authorization_generation = 0
        self.stop_lock = asyncio.Lock()
        self.stop_pending = False
        self.persist_callback = None
        self.event_callback = None
        self.fault_callback = None
        self.fault_pending = False
        self.start_lock = asyncio.Lock()
        self.unconfirmed_cards = set()
        self.pending_period = None

    def log(self, message):
        self.events.append(dict(time=time.time(), bus_id=self.bus_id, message=message))
        console_message("TCP 桥接 · " + message)
        if self.event_callback:
            self.event_callback("control", "TCP 桥接 · " + message, bus_id=self.bus_id)

    def replace_config(self, data):
        self.config = data
        by_id = {c["id"]:c for c in data["cards"]}
        for ident,card in self.cards.items():
            if ident in by_id:
                card.config = by_id[ident]

    def make_preset(self, profile, status):
        if profile not in ("legacy", "extended") or not status.get("fingerprint"):
            raise ValueError("请先连接实机并选择有效模板")
        return preset(status["channels"], status["fingerprint"], profile, self.bus_id)

    def writable(self, config):
        permissions = config.get("ao_writable", [False]*len(config["ao"]))
        return [self.index("ao", x) for x, allowed in zip(config["ao"], permissions) if x is not None and allowed]

    async def start(self, status, card_id=None):
        async with self.start_lock:
            await self._start(status, card_id)

    async def _start(self, status, card_id):
        if self.stop_pending or self.stopping:
            raise ValueError("请先完成待确认的停止操作")
        if self.suspended:
            raise ValueError("正在恢复现有虚拟卡监听")
        if status.get("connection") != "OP" or not status.get("ready"):
            raise ValueError("请先连接实机并等待通信稳定")
        if status.get("bus_id", self.bus_id) != self.bus_id:
            raise ValueError("虚拟卡运行状态所属总线不匹配")
        self.channels = status["channels"]
        generation = self.authorization_generation
        candidates = {c["id"] for c in self.config["cards"] if c["id"] not in self.cards and
                      (card_id is None or c["id"] == card_id)}
        if candidates & self.unconfirmed_cards:
            raise ValueError("本卡登记结果未知，请先停止全部虚拟卡以核对占用")
        config = validate_config(self.config, self.channels, status["fingerprint"],
                                 await asyncio.to_thread(local_addresses), self.bus_id, check_hosts=candidates)
        self.replace_config(config)
        selected = [c for c in config["cards"] if c["enabled"] and c["id"] not in self.cards and (card_id is None or c["id"] == card_id)]
        if not selected:
            raise ValueError("没有尚未监听的启用虚拟卡")
        pending, registered = [], []
        previous = self.active
        def check_start():
            if generation != self.authorization_generation or self.stopping or self.stop_pending:
                raise ValueError("监听请求已被停止或故障保护撤销")
        try:
            for c in selected:
                server = await asyncio.start_server(lambda r,w,ident=c["id"]: self.accept(ident,r,w),
                                                   c["host"],c["port"],start_serving=False,limit=p.MAX_PAYLOAD+32,reuse_address=False)
                pending.append((c,server))
            check_start()
            if not self.active:
                await self.request("bridge_setup", {"cards": [dict(id=c["id"],outputs=self.writable(c)) for c in selected]})
                registered.extend(c["id"] for c in selected)
            else:
                for c in selected:
                    check_start()
                    await self.request("bridge_add", {"definition": dict(id=c["id"],outputs=self.writable(c))})
                    registered.append(c["id"])
            # No accept callback can acquire a half-committed card.
            for _,server in pending:
                check_start()
                await server.start_serving()
            check_start()
            self.active, self.stopping, self.suspended = True,False,False
            if not previous:
                self.seen_tcp = False
            if self._adopt_source_status(dict(status)):
                self.suspend()
            for c,server in pending:
                self.cards[c["id"]] = Card(c)
                self.server_cards[c["id"]] = server
                self.servers.append(server)
            self.last_error = ""
            self.log(f"开始监听 {len(pending)} 张虚拟卡；可写通道等待授权")
        except (Exception, asyncio.CancelledError) as failure:
            for c,server in pending:
                server.close()
                self.cards.pop(c["id"], None)
                self.server_cards.pop(c["id"], None)
                if server in self.servers:
                    self.servers.remove(server)
            for _,server in pending:
                await server.wait_closed()
            if generation == self.authorization_generation:
                self.active = previous
                uncertain = isinstance(failure, asyncio.CancelledError) or getattr(failure, "status_code", 0) == 504
                try:
                    if previous:
                        for ident in reversed(registered):
                            await self.request("bridge_remove", {"card":ident})
                    elif registered:
                        await self.request("bridge_stop", {})
                except Exception as cleanup:
                    uncertain = True
                    self.log(f"撤销增量登记失败：{cleanup}")
                if uncertain:
                    self.unconfirmed_cards.update(c["id"] for c,_ in pending)
                    self.last_error = "登记结果无法确认，请先停止全部虚拟卡以核对占用"
            raise

    async def resume(self, status):
        if not self.active or not self.suspended or not status.get("ready"):
            return
        await self.request("bridge_setup", {"cards": [dict(id=c.config["id"],outputs=self.writable(c.config)) for c in self.cards.values()]})
        if not self.active:
            return
        self.suspended = False
        self.seen_tcp = False
        self.log("通信恢复，虚拟卡等待重新授权和新的控制连接")

    def suspend(self, reason="总线故障，等待恢复"):
        if not self.active or self.suspended:
            return
        self.suspended = True
        self.authorization_generation += 1
        for card in self.cards.values():
            card.authorized = card.ever_authorized = False
            for session in tuple(card.sessions):
                session.stop_stream()
                if session.owner:
                    self.schedule_close(session, reason, release=False)

    def stop_receipt(self, card, status):
        indices = self.writable(card.config)
        receipt = dict(card=card.config["id"],listening=False,authorized=False,protection="not_required",
                       zero_confirmed=[],unaffected=[])
        if not indices:
            return receipt
        status = status or {}
        confirmation = status.get("output_confirmation") or {}
        cycle = confirmation.get("attempt_cycle") or {}
        if (status.get("connection") != "OP" or confirmation.get("state") != "acknowledged"
                or not cycle or cycle != confirmation.get("last_ack_cycle")
                or status.get("bus_id") != self.bus_id
                or any(not cycle.get(k) or cycle[k] != status.get(k) for k in ("run_id","bus_id","connection_epoch"))
                or any(self.source_status.get(k) not in (None,cycle[k]) for k in ("run_id","connection_epoch"))):
            raise ValueError("本卡停止后缺少同一连接代次的 PDO 回执")
        owners = status.get("output_owners") or []
        actual = confirmation.get("last_ack") or []
        targets = confirmation.get("requested") or []
        catalog = status.get("channels",{}).get("ao",[])
        for i in indices:
            ident = self.channels["ao"][i]["id"]
            if (i >= min(len(owners),len(actual),len(targets),len(catalog)) or catalog[i].get("id") != ident
                    or targets[i] != actual[i]):
                raise ValueError("本卡停止回执与输出目录或目标不匹配")
            owner = owners[i]
            if owner == "locked" and actual[i] == 0:
                receipt["zero_confirmed"].append(ident)
            elif owner == "web" or owner != card.config["id"] and owner in (status.get("bridge_cards") or {}):
                receipt["unaffected"].append(dict(channel_id=ident,owner=owner,target=actual[i]))
            else:
                raise ValueError(f"{ident} 尚未确认零目标或其他控制方的归属")
        receipt.update(protection="acknowledged" if receipt["zero_confirmed"] else "not_owned",cycle=cycle)
        return receipt

    async def stop_card(self, ident):
        card = self.cards.get(ident)
        if card is None:
            return
        async with card.stop_lock:
            if self.cards.get(ident) is not card:
                return
            card.stopping = True
            card.authorized = card.ever_authorized = False
            card.stop_protection = "pending"
            server = self.server_cards.pop(ident,None)
            if server is not None:
                server.close()
                self.servers.remove(server)
            await asyncio.gather(*(s.close("本卡停止发布",release=False) for s in tuple(card.sessions)),
                                 return_exceptions=True)
            if server is not None:
                await server.wait_closed()
            try:
                result = None
                if not self.suspended:
                    async with card.release_lock:
                        if self.cards.get(ident) is not card:
                            return
                        result = await self.request("bridge_disable",dict(card=ident))
                receipt = self.stop_receipt(card,result)
            except (Exception, asyncio.CancelledError) as exc:
                # The listener remains closed. Keep this card, including its
                # pending protection, addressable for a subsequent stop attempt.
                card.stop_protection = "pending" if getattr(exc,"status_code",None)==503 else "unknown"
                card.last_error = f"本卡已停止监听并撤销本地授权，零目标待确认，可重试停止。{exc}"
                raise
            card.stop_protection = receipt["protection"]
            if self.cards.get(ident) is card:
                self.cards.pop(ident)
            self.active = bool(self.cards)
            if not self.cards:
                self.stop_pending = False
            self.log(f"{card.config['name']} 已停止监听，{len(receipt['zero_confirmed'])} 路零目标获回执，"
                     f"{len(receipt['unaffected'])} 路由其他控制方保持")
            return receipt

    def index(self, kind, ident):
        return next(i for i, c in enumerate(self.channels[kind]) if c["id"] == ident)

    def authorization_available(self):
        return self.authorization_guard is None or self.authorization_guard()

    def check_period(self, period_ms):
        limit = 1000 / period_ms
        rejected = []
        for card in self.cards.values():
            for session in card.sessions:
                sampler = session.sampler
                rate = max(session.typed_rate or 0, sampler.rate if sampler and sampler.policy=="native" else 0)
                if rate > limit * (1+1e-9):
                    rejected.append(f"{card.config['name']} 请求 {rate:g} Hz")
        if rejected:
            raise ValueError("、".join(rejected)+f"，新周期最多 {limit:g} Hz。请先停止相应真实采集")
        self.pending_period = period_ms

    def require_authorization(self):
        if self.stop_pending:
            raise ValueError("虚拟卡停止或回滚尚未确认，请先核对占用")
        if self.suspended:
            raise ValueError("总线恢复期间无法建立新的 TCP 授权")
        if not self.authorization_available():
            raise ValueError("关键诊断日志持久化异常，已禁止新增 TCP 授权")

    async def authorize(self, ident):
        if not self.active or ident not in self.cards or self.cards[ident].stopping:
            raise ValueError("虚拟卡未监听")
        card = self.cards[ident]
        if not self.writable(card.config):
            return
        self.require_authorization()
        generation = self.authorization_generation
        await self.request("bridge_authorize", {"card": ident})
        if (not self.active or self.suspended or card.stopping or generation != self.authorization_generation
                or self.cards.get(ident) is not card):
            raise ValueError("授权回执所属总线或虚拟卡已失效")
        card.authorized = card.ever_authorized = True
        card.last_error = ""
        self.log(f"{card.config['name']} 已授权接管")

    async def stop(self, reason="停止发布", shutdown=False, *, emergency=False):
        async with self.stop_lock:
            self.stopping = self.stop_pending = True
            self.active = False
            self.authorization_generation += 1
            cards = tuple(self.cards.values())
            try:
                for card in cards:
                    card.stopping = True
                    card.authorized = card.ever_authorized = False
                    card.stop_protection = "pending"
                servers = self.servers[:]
                self.servers.clear()
                self.server_cards.clear()
                for server in servers:
                    server.close()
                sessions = [s for c in cards for s in tuple(c.sessions)]
                await asyncio.gather(*(s.close(reason, release=False) for s in sessions), return_exceptions=True)
                for server in servers:
                    await server.wait_closed()
                receipts = []
                # Global zero and service shutdown already have an independent native
                # protection path. Their caller records the actual zero/close receipt.
                if (cards or self.unconfirmed_cards) and not (emergency or shutdown):
                    result = await self.request("bridge_stop", {})
                    receipts = [self.stop_receipt(card,result) for card in cards]
                self.cards.clear()
                self.unconfirmed_cards.clear()
                self.suspended = self.stop_pending = False
                self.last_error = ""
                if cards:
                    self.log(reason)
                return receipts
            except (Exception,asyncio.CancelledError) as exc:
                self.last_error = f"监听已关闭，原生停止结果待确认，可重试。{exc}"
                for card in cards:
                    card.stop_protection = "pending" if getattr(exc,"status_code",None)==503 else "unknown"
                    card.last_error = self.last_error
                raise
            finally:
                self.stopping = False

    async def accept(self, ident, reader, writer):
        card = self.cards.get(ident)
        peer = writer.get_extra_info("peername")
        permitted = card and peer and any(ipaddress.ip_address(peer[0]) in ipaddress.ip_network(n)
                                 for n in card.config["allow"])
        if (not self.active or not permitted or card.stopping or len(card.sessions) >= 32 or
                self.suspended or not self.source_status.get("ready", True) or
                (card.config["profile"] == "legacy" and card.controller is not None)):
            writer.close()
            await writer.wait_closed()
            return
        session = Session(self, card, reader, writer)
        card.sessions.add(session)
        await session.run()

    async def persist(self, updates):
        async with self.persist_lock:
            if self.persist_callback is None:
                raise RuntimeError("虚拟卡配置存储尚未初始化")
            await self.persist_callback(self.config, updates=updates)

    def _adopt_source_status(self, status):
        previous = self.source_status
        scope = tuple(status.get(key) for key in _SOURCE_EPOCH)
        if scope in self._retired_source_epochs:
            return None
        changed_epoch = _different_source(previous, status, _SOURCE_EPOCH)
        changed = changed_epoch or _different_source(previous, status, ("session",))
        previous_order, incoming_order = status_order(previous), status_order(status)
        older_session = status.get("session") is not None and incoming_order[0] < previous_order[0]
        same_run = scope[0] is not None and scope[0] == previous.get("run_id")
        older_capture = incoming_order[1] and previous_order[1] and (
            not changed_epoch and incoming_order < previous_order
            or changed_epoch and same_run and incoming_order[2] < previous_order[2])
        if older_capture or not changed_epoch and older_session:
            return None
        if changed:
            old_scope = tuple(previous.get(key) for key in _SOURCE_EPOCH)
            if changed_epoch and all(key is not None for key in old_scope):
                self._retired_source_epochs.append(old_scope)
            self.latest_sample = {}
            self.last_source_ns = 0
            self.samples.clear()
            self.native_hz = None
        self.source_status = status
        return changed

    def feed(self, status, samples):
        if status.get("bus_id", self.bus_id) != self.bus_id or any(
                sample.get("bus_id", self.bus_id) != self.bus_id for sample in samples):
            raise ValueError("桥接数据源所属总线不匹配")
        scope_changed = self._adopt_source_status(status)
        if scope_changed is None:
            return
        samples = [sample for sample in samples if not _different_source(sample, status, _SOURCE_SESSION)]
        if samples:
            self.latest_sample = samples[-1]
        for sample in samples:
            stamp = sample.get("host_send_ns") or sample["time_ns"]
            if sample.get("ao_valid", True):
                self.samples.append(stamp)
            self.last_source_ns = stamp
        if self.samples:
            cutoff = self.samples[-1] - 10_000_000_000
            while self.samples and self.samples[0] < cutoff:
                self.samples.popleft()
            self.native_hz = ((len(self.samples)-1)*1e9/(self.samples[-1]-self.samples[0])
                              if len(self.samples) > 1 and self.samples[-1] > self.samples[0] else None)
        if status.get("connection") != "OP":
            self.native_hz = None
            self.samples.clear()
        if not self.active:
            return
        if samples and time.perf_counter_ns() - (samples[-1].get("host_send_ns") or samples[-1]["time_ns"]) > 1_000_000_000:
            self.fault("原始数据积压超过 1 秒")
            return
        if status.get("control_mode") == "TCP":
            self.seen_tcp = True
        if not self.seen_tcp and status.get("connection") == "OP" and not scope_changed:
            return
        if scope_changed or status.get("connection") != "OP" or status.get("control_mode") != "TCP":
            self.suspend()
            return
        if self.suspended:
            return
        for card in self.cards.values():
            for session in tuple(card.sessions):
                try:
                    session.feed(samples)
                except Exception as exc:
                    self.schedule_close(session, str(exc))

    def schedule_close(self, session, reason, *, release=True):
        if session.closing or session.failed:
            return
        session.failed = True
        task = asyncio.create_task(session.close(reason, release=release))
        self.close_tasks.add(task)
        task.add_done_callback(self.close_tasks.discard)

    def fault(self, reason):
        if self.fault_callback and self.active and not self.stopping:
            if not self.fault_pending:
                self.fault_pending = True
                async def report_fault():
                    try:
                        await self.fault_callback(reason)
                    finally:
                        self.fault_pending = False
                asyncio.create_task(report_fault())
            return
        if self.active and not self.stopping:
            self.last_error = reason
            self.critical()
            self.stopping = True
            async def finish():
                self.stopping = False
                await self.stop(reason)
            asyncio.create_task(finish())

    def status(self):
        fresh = (self.source_status.get("connection") == "OP" and self.last_source_ns > 0 and
                 time.perf_counter_ns()-self.last_source_ns < 1_000_000_000)
        confirmation = self.source_status.get("output_confirmation") or {}
        confirmed = (fresh and self.source_status.get("wkc") is not None and
                     self.source_status.get("wkc") == self.source_status.get("expected_wkc") and
                     confirmation.get("state", "acknowledged") == "acknowledged")
        actual = self.source_status.get("ao", [])
        result = []
        for card in self.cards.values():
            config = card.config
            outputs = []
            for ident in config["ao"]:
                index = self.index("ao", ident) if ident else None
                outputs.append(volts(raw_voltage(actual[index])) if confirmed and index is not None
                               and index < len(actual) and actual[index] is not None else None)
            result.append(dict(id=config["id"], bus_id=self.bus_id, name=config["name"], profile=config["profile"],
                               address=f"{config['host']}:{config['port']}", authorized=card.authorized,
                               listening=config["id"] in self.server_cards, stop_protection=card.stop_protection,
                               controller=card.controller.peer if card.controller else None,
                               connections=len(card.sessions), error=card.last_error, physical_ao=outputs, ao_writable=config.get("ao_writable"),
                               sessions=[s.summary() for s in card.sessions], last_stats=card.last_stats))
        source = {key: self.source_status.get(key) for key in (
            "connection", "control_mode", "ready", "period_ms", "expected_wkc", "watchdog_ms",
            "errors", "missed", "source_drops", "reason", "last_error", "zero", "run_id",
            "connection_epoch", "cycle_seq", "scheduled_seq", "missed_slots", "output_confirmation", "safety_receipt")}
        source.update(live=fresh, wkc=self.source_status.get("wkc") if fresh else None,
                      last_wkc=self.source_status.get("wkc"),
                      age_ms=(time.perf_counter_ns()-self.last_source_ns)/1e6 if self.last_source_ns else None,
                      interval_ms=self.latest_sample.get("interval_ms") if fresh else None,
                      roundtrip_ms=self.latest_sample.get("roundtrip_ms") if fresh else None)
        return dict(bus_id=self.bus_id, active=self.active, suspended=self.suspended, stop_pending=self.stop_pending,
                    unconfirmed_cards=sorted(self.unconfirmed_cards),
                    last_error=self.last_error, cards=result, source=source,
                    native_hz=self.native_hz if fresh else None, events=list(self.events), config=self.config,
                    source_batch_ms=SOURCE_BATCH_MS, timestamp_source="host_pdo_exchange")


class PrefixedReader:
    def __init__(self, prefix, reader):
        self.prefix, self.reader = prefix, reader

    async def readexactly(self, size):
        prefix, self.prefix = self.prefix[:size], self.prefix[size:]
        return prefix + await self.reader.readexactly(size-len(prefix))


class Session:
    def __init__(self, bridge, card, reader, writer):
        self.bridge, self.card = bridge, card
        self.reader, self.writer = reader, writer
        peer = writer.get_extra_info("peername")
        self.peer = f"{peer[0]}:{peer[1]}"
        self.token = uuid.uuid4().hex
        self.owner = self.closing = self.failed = False
        self.output_owner = False
        self.owner_generation = None
        self.queue = asyncio.Queue()
        self.queued_bytes = 0
        self.send_task = self.status_task = None
        self.sampler = None
        self.pending_data = bytearray()
        self.block = bytearray()
        self.block_meta = []
        self.last_flush = time.monotonic()
        self.frame_sequence = self.sent_samples = self.sent_frames = 0
        self.frame_limit = 0
        self.range = card.config.get("saved_range", 2)
        self.divider = card.config.get("saved_divider", 65000)
        self.buffer_first_ns = self.pending_first_ns = None
        self.wave_divider = 65000
        self.tables = {}
        self.wave_info = []
        self.table_rate = 2000
        self.paused = False
        self.stream_previous = None
        self.stream_gap = None
        self.last_source_gap = None
        self.source_gaps = 0
        self.typed_gaps = 0
        self.gap_reasons = {}
        self.profiles = None
        self.subscribed = False
        self.last_command = None
        self.last_stats = {}
        self.last_output = []
        self.typed_channels = []
        self.typed_rate = None
        self.typed_next_ns = 0
        self.typed_started_ns = 0
        self.typed_previous = None
        self.typed_gap = None
        self.typed_sequence = 0
        self.typed_count = 0
        self.typed_block = bytearray()
        self.typed_first_ns = None
        self.typed_last_flush = time.monotonic()

    @property
    def legacy(self):
        return self.card.config["profile"] == "legacy"

    async def request(self, action, **args):
        if self.card.stopping and action != "bridge_release":
            raise ValueError("本卡正在停止，已撤销本地控制授权")
        params = dict(card=self.card.config["id"], token=self.token, **args)
        if action == "bridge_release":
            async with self.card.release_lock:
                return await self.bridge.request(action, params)
        return await self.bridge.request(action, params)

    async def claim(self):
        if self.owner:
            return
        if self.failed or self.closing:
            raise ValueError("控制连接已失效")
        if self.bridge.suspended or not self.bridge.source_status.get("ready", True):
            raise ValueError("实机未就绪，无法建立新的控制连接")
        if self.card.controller is not None:
            raise ValueError("该卡已有控制客户端")
        generation = self.bridge.authorization_generation
        writable = bool(self.bridge.writable(self.card.config))
        if writable:
            self.bridge.require_authorization()
            if not self.card.authorized and self.card.ever_authorized and self.card.config.get("auto_reauthorize", True):
                await self.bridge.authorize(self.card.config["id"])
                self.bridge.require_authorization()
            # Tokens and tables belong to a grant, not the lifetime of its socket.
            self.token = uuid.uuid4().hex
            self.reset_outputs()
            await self.request("bridge_claim")
        if (self.failed or self.closing or not self.bridge.active
                or generation != self.bridge.authorization_generation
                or self.bridge.cards.get(self.card.config["id"]) is not self.card):
            raise ValueError("控制回执所属总线或连接已失效")
        self.card.controller = self
        self.owner = True
        self.output_owner = writable
        self.owner_generation = generation

    def reset_outputs(self):
        self.tables.clear()
        self.wave_info.clear()
        self.last_output.clear()
        self.wave_divider = 65000
        self.table_rate = 2000

    def enqueue(self, data, kind="reply"):
        if self.closing:
            return
        now = time.monotonic()
        if self.queued_bytes + len(data) > 8*1024*1024:
            raise ValueError("客户端积压超过 8 MiB")
        self.queued_bytes += len(data)
        self.queue.put_nowait((now, data, kind))

    async def sender(self):
        while True:
            created, data, _kind = await self.queue.get()
            limit = self.card.config["backlog_ms"]/1000
            if time.monotonic()-created > limit:
                raise ValueError("客户端发送积压超时")
            self.writer.write(data)
            await asyncio.wait_for(self.writer.drain(), timeout=limit)
            self.queued_bytes -= len(data)

    async def run(self):
        sock = self.writer.get_extra_info("socket")
        if sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 5)
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 1)
        self.writer.transport.set_write_buffer_limits(high=256*1024)
        reason = "控制连接已关闭" if self.legacy else "扩展连接已关闭"
        try:
            if self.legacy:
                await self.claim()
            self.bridge.log(f"{self.card.config['name']} 连接 {self.peer}")
            self.send_task = asyncio.create_task(self.sender())
            self.send_task.add_done_callback(self.sender_done)
            if not self.legacy:
                self.enqueue(p.extended_json(p.CAPS, {"ok": True, "version": 1, "capabilities": self.capabilities()}))
                self.status_task = asyncio.create_task(self.send_status())
            while not self.closing and not self.failed:
                first = await self.reader.readexactly(1)
                parse = p.read_legacy if self.legacy else p.read_extended
                opcode, payload = await asyncio.wait_for(parse(PrefixedReader(first, self.reader)), 5)
                if self.closing or self.failed:
                    break
                self.last_command = f"0x{opcode:04X}"
                if self.legacy:
                    try:
                        await self.legacy_command(opcode, payload)
                    except UnsupportedCommand:
                        raise
                    except ValueError as exc:
                        self.card.last_error = str(exc)
                        self.bridge.log(f"{self.card.config['name']} 拒绝 {self.last_command}：{exc}")
                else:
                    await self.extended_command(opcode, payload)
        except asyncio.IncompleteReadError:
            pass
        except asyncio.CancelledError:
            reason = "服务停止"
        except Exception as exc:
            reason = str(exc)
        finally:
            await self.close(reason)

    def sender_done(self, task):
        if not task.cancelled() and task.exception() is not None:
            self.bridge.schedule_close(self, f"发送失败：{task.exception()}")

    async def close(self, reason, release=True):
        if self.closing:
            return
        self.closing = True
        self.card.last_stats = self.summary()
        self.stop_stream()
        for task in (self.send_task, self.status_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        if self.owner:
            self.card.authorized = False
            same_generation = self.owner_generation == self.bridge.authorization_generation
            if self.output_owner and release and self.bridge.active and same_generation and not self.bridge.suspended:
                try:
                    async with asyncio.timeout(2):
                        result = await self.request("bridge_release")
                    if isinstance(result, dict) and result.get("policy_registered") and result.get("policy_confirmed") is False:
                        self.card.last_stats["release"] = result
                        reason += "；本卡失联策略已登记，物理输出回执未知"
                except Exception as exc:
                    if not self.bridge.suspended and self.owner_generation == self.bridge.authorization_generation:
                        self.bridge.fault(f"控制连接失联保护未确认：{exc}")
            self.card.controller = None
            self.owner = self.output_owner = False
        self.writer.close()
        try:
            await asyncio.wait_for(self.writer.wait_closed(), .25)
        except Exception:
            pass
        self.card.sessions.discard(self)
        self.card.last_error = reason
        self.bridge.log(f"{self.card.config['name']} {self.peer}：{reason}")

    def stop_stream(self, discard=True, stop_typed=True):
        if stop_typed:
            self.stop_typed_stream()
        if self.sampler:
            self.last_stats = dict(logical_samples=self.sampler.generated, held=self.sampler.held,
                                   sources=self.sampler.sources, clipped=self.sampler.clipped)
        self.sampler = None
        self.profiles = None
        self.paused = False
        self.stream_previous = self.stream_gap = None
        self.pending_data.clear()
        self.buffer_first_ns = self.pending_first_ns = None
        self.block.clear()
        self.block_meta.clear()
        retained = []
        while not self.queue.empty():
            entry = self.queue.get_nowait()
            if discard and entry[2] == "data":
                self.queued_bytes -= len(entry[1])
            else:
                retained.append(entry)
        for entry in retained:
            self.queue.put_nowait(entry)

    def summary(self):
        sampler = self.sampler
        return dict(peer=self.peer, controller=self.owner, output_controller=self.output_owner,
                    streaming=sampler is not None or bool(self.typed_channels),
                    typed_channels=list(self.typed_channels), typed_rate_hz=self.typed_rate,
                    typed_samples=self.typed_count,
                    rate_hz=sampler.rate if sampler else None,
                    logical_samples=sampler.generated if sampler else self.last_stats.get("logical_samples", 0),
                    held=sampler.held if sampler else self.last_stats.get("held", 0),
                    sources=sampler.sources if sampler else self.last_stats.get("sources", 0),
                    clipped=sampler.clipped if sampler else self.last_stats.get("clipped", 0),
                    source_paused=self.paused, source_gaps=self.source_gaps, last_source_gap=self.last_source_gap,
                    typed_gaps=self.typed_gaps, gap_reasons=dict(self.gap_reasons),
                    sent_frames=self.sent_frames, sent_samples=self.sent_samples, queued_bytes=self.queued_bytes,
                    last_command=self.last_command, last_output=self.last_output, wave_info=self.wave_info,
                    latency_ms=getattr(self, "latency_ms", None))

    def capabilities(self):
        channels = mapped_catalog(self.card.config, self.bridge.channels)
        return dict(card=public_card(self.card.config), bus_id=self.bridge.bus_id, channels=channels,
                    typed_channels=channels["typed"],metadata_modes=list(METADATA_MODES),
                    typed_encoding="json-native-number", typed_policy="native", typed_writable=False,
                    timestamp_source="host_pdo_exchange", target_period_ms=self.bridge.source_status.get("period_ms", 10),
                    native_hz=self.bridge.native_hz, supported=["adc", "dc", "table_wave", "range", "info", "typed_read"],
                    unsupported=["pwm", "dio", "counter_write", "uart", "trigger", "external_clock", "network_write"],
                    source_batch_ms=SOURCE_BATCH_MS, max_payload=p.MAX_PAYLOAD, max_clients=32)

    def output_map(self):
        physical = {row["id"]:i for i,row in enumerate(self.bridge.channels.get("ao",()))}
        return [physical.get(ident) for ident in self.card.config["ao"]]

    def client_status(self):
        # The management endpoint can see all listeners. Each TCP subscriber
        # receives only its own card, session and mapped output receipts.
        state = self.bridge.status()
        source = dict(state["source"])
        for field in ("output_confirmation","safety_receipt"):
            source[field] = projected_receipt(source.get(field),self.output_map())
        card = next((c for c in state["cards"] if c["id"]==self.card.config["id"]),{})
        own = {key:card[key] for key in ("id","name","profile","authorized","listening","physical_ao","ao_writable")
               if key in card}
        own.update(sessions=[self.summary()], controller=self.owner)
        return dict(bus_id=self.bridge.bus_id,active=state["active"],suspended=state["suspended"],
                    cards=[own],source=source,native_hz=state["native_hz"],
                    source_batch_ms=SOURCE_BATCH_MS,timestamp_source="host_pdo_exchange")

    async def send_status(self):
        while True:
            await asyncio.sleep(.25)
            if self.subscribed:
                self.enqueue(p.extended_json(p.EVENT, self.client_status()))

    def target_rate(self):
        return 1000 / max(self.bridge.source_status.get("period_ms", 10),
                          getattr(self.bridge,"pending_period",None) or 0)

    def start_stream(self, virtual_channels, rate, frame_limit=0, differential=False, *,
                     metadata="every_frame", full_range=None):
        if getattr(self.bridge, "suspended", False):
            raise ValueError("总线恢复后才能开始新的采集")
        indices = self.card.config["ai"]
        if not isinstance(virtual_channels, list) or len(virtual_channels)>65535:
            raise ValueError("通道列表无效")
        mappings = []
        for channel in virtual_channels:
            if type(channel) is not int or not 0 <= channel < len(indices):
                raise ValueError("虚拟 AI 通道编号无效")
            selected = [(channel, 1)]
            if differential:
                selected = [(channel+1, 1), (channel, -1)]
            sources = []
            for ch, sign in selected:
                if ch >= len(indices):
                    raise ValueError("差分通道无效")
                if indices[ch] is not None:
                    sources.append((self.bridge.index("ai", indices[ch]), sign))
            mappings.append(sources)
        if not mappings:
            raise ValueError("至少选择一个输入通道")
        full_range = self.range if full_range is None else full_range
        sampler = Sampler(mappings, rate, self.card.config["sampling"], 5 if full_range == 1 else 10,
                          self.target_rate())
        profiles = None
        if not self.legacy:
            profiles = Profiles(self.card.config,virtual_channels,metadata)
            profiles.preflight(self.bridge.source_status.get("channel_profiles",{}),virtual_channels)
        self.stop_stream(stop_typed=False)
        self.sampler = sampler
        self.profiles = profiles
        self.range = full_range
        self.stream_started_ns = time.perf_counter_ns()
        self.stream_channels = virtual_channels
        self.frame_limit = frame_limit
        self.frame_sequence = self.sent_samples = self.sent_frames = 0
        self.last_flush = time.monotonic()

    def pause_stream(self):
        if self.sampler:
            self.sampler.pause()
        self.pending_data.clear()
        self.pending_first_ns = None
        self.paused = True

    @staticmethod
    def gap_details(reason, previous):
        return dict(reason=reason, after_cycle_seq=previous[1] if previous else None)

    def handle_stream_gap(self, reason):
        if not self.stream_gap:
            self.stream_gap = self.gap_details(reason, self.stream_previous)
            self.last_source_gap = self.stream_gap
            self.source_gaps += 1
            self.gap_reasons[reason] = self.gap_reasons.get(reason,0)+1
        self.pause_stream()
        if self.legacy and self.card.config.get("source_gap_policy", "pause") == "strict":
            self.bridge.schedule_close(self, f"原版严格采集结束：{SOURCE_GAPS[reason]}")
            return True
        return False

    def feed(self, samples):
        if self.failed or self.closing:
            return
        self.feed_typed(samples)
        if not self.sampler:
            return
        binding = self.profiles
        if binding:
            status = self.bridge.source_status
            current = binding.snapshot(status.get("channel_profiles",{}),status.get("sample_profiles"))
            mapped_outputs = self.output_map()
        for sample in samples:
            if self.sampler is None:
                break
            if Sampler.stamp(sample) < self.stream_started_ns:
                continue
            checkpoint = source_checkpoint(sample)
            gap = source_discontinuity(self.stream_previous, checkpoint, self.sampler.fresh_ns)
            unavailable = source_unavailable(sample)
            if unavailable is None and not self.sampler.usable(sample):
                unavailable = "invalid"
            if gap or unavailable:
                if gap and gap != "scheduled" and not self.legacy and not self.paused and not unavailable:
                    raise ValueError(SOURCE_GAPS[gap])
                if self.handle_stream_gap(unavailable or gap):
                    return
            if gap == "out_of_order":
                continue
            self.stream_previous = checkpoint
            if unavailable:
                continue
            self.paused = False
            if binding:
                captured = binding.previous if self.sampler.policy=="hold" else current
                binding.previous = current
            for data, count, meta in self.sampler.feed(sample, checkpoint=checkpoint):
                self.latency_ms = max(0, (time.perf_counter_ns()-meta["logical_start_ns"])/1e6)
                if self.legacy:
                    if not self.pending_data:
                        self.pending_first_ns = meta["logical_start_ns"]
                    self.pending_data.extend(data)
                    while len(self.pending_data) >= 1440:
                        if not self.block:
                            self.buffer_first_ns = self.pending_first_ns
                        self.pending_first_ns += round(720 / len(self.stream_channels) * 1e9 / self.sampler.rate)
                        self.frame_sequence += 1
                        self.block.extend(p.legacy_adc(self.frame_sequence, self.pending_data[:1440]))
                        del self.pending_data[:1440]
                        self.sent_frames += 1
                        self.sent_samples += 720 // len(self.stream_channels)
                        if self.frame_limit and self.sent_frames >= self.frame_limit:
                            self.flush()
                            self.stop_stream(discard=False, stop_typed=False)
                            break
                else:
                    binding.bind(meta, captured, bool(self.stream_gap))
                    for field in ("output_confirmation","safety_receipt"):
                        meta[field] = projected_receipt(meta.get(field),mapped_outputs)
                    meta.update(bus_id=self.bridge.bus_id,
                                sample_count=count, channel_count=len(self.stream_channels),
                                channels=self.stream_channels, encoding="i16le", sequence=self.sent_frames+1,
                                source_gap_before=self.stream_gap)
                    if not self.block:
                        self.buffer_first_ns = meta["logical_start_ns"]
                    self.block.extend(p.data_frame(meta, data))
                    self.sent_frames += 1
                    self.sent_samples += count
                    if self.frame_limit and self.sent_frames >= self.frame_limit:
                        self.flush()
                        self.stop_stream(discard=False, stop_typed=False)
                        break
                if len(self.block) > 512*1024:
                    self.flush()
                self.stream_gap = None
        if not self.paused and time.monotonic()-self.last_flush >= self.card.config["send_ms"]/1000:
            self.flush()

    def flush(self):
        if self.block:
            self.latency_ms = max(0, (time.perf_counter_ns() - self.buffer_first_ns)/1e6)
            self.enqueue(bytes(self.block), "data")
            self.buffer_first_ns = None
            self.block.clear()
        self.last_flush = time.monotonic()

    def start_typed_stream(self, channels, rate=None):
        if self.legacy:
            raise ValueError("类型化采集需要扩展协议")
        if self.bridge.suspended:
            raise ValueError("总线恢复后才能开始新的采集")
        allowed = set(self.card.config.get("typed", []))
        available = {channel["id"] for channel in self.bridge.channels.get("typed", [])}
        if (not isinstance(channels, list) or not channels or
                any(not isinstance(ident, str) for ident in channels) or
                len(set(channels)) != len(channels) or not set(channels) <= allowed & available):
            raise ValueError("类型化采集通道必须属于本卡已映射的本总线通道")
        target_rate = self.target_rate()
        rate = target_rate if rate is None else rate
        if type(rate) not in (int, float) or not math.isfinite(rate) or not 0 < rate <= target_rate:
            raise ValueError(f"类型化采集速率必须大于 0 且不超过当前 PDO 目标更新率 {target_rate:g} Hz")
        self.stop_typed_stream()
        self.typed_channels = list(channels)
        self.typed_rate = rate
        self.typed_next_ns = self.typed_started_ns = time.perf_counter_ns()
        self.typed_sequence = self.typed_count = 0
        self.typed_last_flush = time.monotonic()

    def stop_typed_stream(self):
        self.typed_channels = []
        self.typed_rate = None
        self.typed_previous = None
        self.typed_gap = None
        self.typed_block.clear()
        self.typed_first_ns = None
        retained = []
        while not self.queue.empty():
            entry = self.queue.get_nowait()
            if entry[2] == "typed":
                self.queued_bytes -= len(entry[1])
            else:
                retained.append(entry)
        for entry in retained:
            self.queue.put_nowait(entry)

    def feed_typed(self, samples):
        if not self.typed_channels:
            return
        descriptors = {c["id"]:c for c in self.bridge.channels.get("typed", [])}
        mapped_outputs = self.output_map()
        for sample in samples:
            stamp = Sampler.stamp(sample)
            if sample.get("bus_id", self.bridge.bus_id) != self.bridge.bus_id:
                raise ValueError("类型化源样本总线不匹配")
            if stamp < self.typed_started_ns:
                continue
            unavailable = source_unavailable(sample)
            if unavailable:
                if not self.typed_gap:
                    self.typed_gap = self.gap_details(unavailable, self.typed_previous)
                    self.typed_gaps += 1
                    self.gap_reasons[unavailable] = self.gap_reasons.get(unavailable,0)+1
                self.typed_previous = None
                self.typed_block.clear()
                self.typed_first_ns = None
                continue
            freshness_ns = max(100_000_000, self.bridge.source_status.get("period_ms", 10)*3_000_000)
            checkpoint = source_checkpoint(sample)
            gap = source_discontinuity(self.typed_previous, checkpoint, freshness_ns)
            if gap == "scheduled":
                if not self.typed_gap:
                    self.typed_gap = self.gap_details(gap, self.typed_previous)
                    self.typed_gaps += 1
                    self.gap_reasons[gap] = self.gap_reasons.get(gap,0)+1
            elif gap:
                raise ValueError(f"类型化{SOURCE_GAPS[gap]}")
            self.typed_previous = checkpoint
            if stamp < self.typed_next_ns:
                continue
            period_ns = 1_000_000_000/self.typed_rate
            self.typed_next_ns += (math.floor((stamp-self.typed_next_ns)/period_ns)+1)*period_ns
            actual = {value["id"]:value for value in sample.get("typed", [])}
            values = []
            for ident in self.typed_channels:
                descriptor = descriptors[ident]
                source = actual.get(ident, {})
                value = source.get("value")
                valid = bool(source.get("valid")) and type(value) in (int, float) and math.isfinite(value)
                row = dict(id=ident, kind=descriptor["kind"], unit=source.get("unit", descriptor["unit"]),
                           module_id=descriptor.get("module_id"), station_id=descriptor.get("station_id"),
                           value=value if valid else None, valid=valid,
                           raw=source.get("raw"), flags=source.get("flags", {}), mapped=bool(source))
                if "width" in source:
                    row["width"] = source["width"]
                for field in ("period_ns", "frequency_hz"):
                    if field in source:
                        measurement = source[field]
                        row[field] = measurement if valid and type(measurement) in (int, float) and math.isfinite(measurement) else None
                values.append(row)
            self.typed_sequence += 1
            self.typed_count += 1
            packet = p.extended_json(p.TYPED_DATA, dict(source_identity(sample),
                bus_id=self.bridge.bus_id, card_id=self.card.config["id"], sequence=self.typed_sequence,
                source_sequence=sample["seq"], session=sample["session"],
                scheduled_seq=sample.get("scheduled_seq"), missed_slots=sample.get("missed_slots"),
                host_send_ns=sample.get("host_send_ns", sample["time_ns"]),
                host_return_ns=sample.get("host_return_ns"), timestamp_source="host_pdo_exchange",
                policy="native", held=False, values=values, source_gap_before=self.typed_gap,
                output_confirmation=projected_receipt(sample.get("output_confirmation"),mapped_outputs),
                safety_receipt=projected_receipt(sample.get("safety_receipt"),mapped_outputs)))
            self.typed_gap = None
            if not self.typed_block:
                self.typed_first_ns = stamp
            self.typed_block.extend(packet)
            if len(self.typed_block) >= 512*1024:
                self.flush_typed()
        if time.monotonic()-self.typed_last_flush >= self.card.config["send_ms"]/1000:
            self.flush_typed()

    def flush_typed(self):
        if self.typed_block:
            self.latency_ms = max(0, (time.perf_counter_ns()-self.typed_first_ns)/1e6)
            self.enqueue(bytes(self.typed_block), "typed")
            self.typed_block.clear()
            self.typed_first_ns = None
        self.typed_last_flush = time.monotonic()

    def output_indices(self, channels):
        indices = []
        for channel in channels:
            if type(channel) is not int or not 1 <= channel <= len(self.card.config["ao"]):
                raise ValueError("虚拟 AO 编号无效，输出从 1 开始")
            if not self.card.config.get("ao_writable", [False]*len(self.card.config["ao"]))[channel-1]:
                raise ValueError("该虚拟 AO 为只读映射，不能写入")
            ident = self.card.config["ao"][channel-1]
            if ident is None:
                raise ValueError("该 AO 未映射")
            indices.append(self.bridge.index("ao", ident))
        return indices

    async def dc(self, channels, voltages, codes=None):
        if not self.output_owner:
            raise ValueError("只读连接不能改变输出")
        indices = self.output_indices(channels)
        if len(voltages) != len(indices):
            raise ValueError("输出电压数量不符")
        await self.request("bridge_output", changes=[dict(index=i, voltage=v) for i, v in zip(indices, voltages)])
        for ch in channels:
            self.tables.pop(ch, None)
        self.update_wave_info(self.table_rate)
        self.last_output = [dict(channel=ch, physical_v=v, code=codes[j] if codes else None,
                                 software_v=codes[j]*3.3/4095 if codes else None)
                            for j, (ch, v) in enumerate(zip(channels, voltages))]

    def update_wave_info(self, rate):
        period = self.bridge.source_status.get("period_ms", 10)
        self.wave_info = []
        for channel, table in self.tables.items():
            frequency = rate/len(table) if len(set(table)) > 1 else 0
            points = (1000/period/frequency) if frequency else None
            self.wave_info.append(dict(channel=channel, table_points=len(table), rate_hz=rate,
                                       frequency_hz=frequency, actual_points_per_cycle=points,
                                       warning=points is not None and points < 20))

    async def table(self, channel, values, rate):
        if not self.output_owner:
            raise ValueError("只读连接不能改变输出")
        # 原版共享时钟：先一次性验证所有受影响波形，再原子应用。
        tables = dict(self.tables)
        tables[channel] = values
        period = self.bridge.source_status.get("period_ms", 10)
        for table in tables.values():
            build_table(table, rate, period, 0)
        changes = [dict(index=self.output_indices([ch])[0], table=table, rate=rate) for ch, table in tables.items()]
        await self.request("bridge_table", changes=changes)
        self.tables = tables
        self.table_rate = rate
        self.update_wave_info(rate)
        self.last_output = [v for v in self.last_output if v["channel"] not in tables]

    async def set_output_rate(self, rate):
        if not self.owner:
            raise ValueError("只读连接不能改变时钟")
        if self.output_owner:
            await self.request("bridge_rate", rate=rate)
        else:
            build_table([0.0], rate, self.bridge.source_status.get("period_ms", 10), 0)
        self.table_rate = rate
        self.update_wave_info(rate)

    async def legacy_command(self, opcode, payload):
        if opcode == 0xA452:
            if payload != bytes.fromhex("13 A4 F1 C5"):
                raise ValueError("设备查询校验参数无效")
            config = self.card.config
            info = bytearray(46)
            info[:5] = bytes.fromhex("AA 55 2E 52 A4")
            info[5:9], info[9:13], info[13:17] = bytes.fromhex("26 20 00 14"), bytes.fromhex("23 45 00 00"), bytes.fromhex("6D 12 03 0D")
            info[17:21] = ipaddress.IPv4Address(config["host"]).packed
            struct.pack_into("<H", info, 21, config["port"])
            info[27:31] = bytes.fromhex("FF 00 00 00" if config["host"].startswith("127.") else "FF FF FF 00")
            import hashlib
            info[31:37] = b"\x02" + hashlib.sha256(config["id"].encode()).digest()[:5]
            info[37] = config.get("saved_range", 2)
            struct.pack_into("<HH", info, 38, 1, config.get("saved_divider", 65000))
            self.enqueue(bytes(info))
        elif opcode == 0xA3D1:
            self.enqueue(p.legacy_command(0xFAF5, bytes([(payload[0]+1)&255])))
        elif opcode == 0xA505:
            self.stop_stream()
        elif opcode in (0xA3E2, 0xA3D0):
            if self.sampler:
                raise ValueError("请先停止采集再修改量程或采样率")
            save = payload[-1]
            if save not in (1, 2):
                raise ValueError("保存标志无效")
            if opcode == 0xA3E2:
                value, save = payload
                if value not in (1, 2):
                    raise ValueError("采集量程无效")
                key = "saved_range"
                self.range = value
            else:
                value, save = struct.unpack("<HB", payload)
                if not 650 <= value <= 65535:
                    raise ValueError("原版 ADC 分频必须为 650–65535")
                key = "saved_divider"
                self.divider = value
            if save not in (1, 2):
                raise ValueError("保存标志无效")
            if save == 2:
                await self.bridge.persist({self.card.config["id"]:{key:value}})
        elif opcode in (0xA111, 0xA112, 0xA113, 0xA114, 0xA115):
            group = payload[0] if opcode in (0xA112, 0xA114, 0xA115) else 1
            frames = struct.unpack("<I", payload[1:] if len(payload) == 5 else payload)[0]
            if opcode == 0xA111:
                channels = list(range(8))
            elif opcode == 0xA113:
                channels = [0, 2, 4, 6]
            else:
                width = {0xA112: 4, 0xA114: 2, 0xA115: 1}[opcode]
                if not 1 <= group <= 8//width:
                    raise ValueError("采集通道组无效")
                channels = list(range((group-1)*width, group*width))
            self.start_stream(channels, 130_000_000/self.divider, frames, opcode == 0xA113)
        elif opcode == 0xA659:
            channel, code, save = struct.unpack("<BHB", payload)
            if channel not in (1, 2, 3) or save not in (1, 2):
                raise ValueError("DAC 参数无效")
            voltage = p.dac_voltage(code, self.card.config["ao_range"])
            if save == 2 and voltage != 0:
                raise ValueError("不支持保存非零上电输出；清零始终使用物理 0 V")
            channels = [1, 2] if channel == 3 else [channel]
            await self.dc(channels, [voltage]*len(channels), [code]*len(channels))
        elif opcode == 0xA65A:
            channel, divider, last = struct.unpack_from("<BHB", payload)
            if channel not in (1, 2) or divider == 0 or len(payload) != 4+2*(last+1):
                raise ValueError("原版波形参数无效")
            codes = struct.unpack_from("<"+"H"*(last+1), payload, 4)
            values = [p.dac_voltage(c, self.card.config["ao_range"]) for c in codes]
            await self.table(channel, values, 130_000_000/divider)
            self.wave_divider = divider
        elif opcode == 0xA65B:
            _nc, divider = struct.unpack("<BH", payload)
            if divider == 0:
                raise ValueError("波形分频不能为零")
            await self.set_output_rate(130_000_000/divider)
            self.wave_divider = divider
        else:
            raise UnsupportedCommand(f"未实现真实硬件能力或命令：0x{opcode:04X}")

    async def extended_command(self, opcode, payload):
        ident = None
        try:
            args = json.loads(payload.decode("utf-8"), parse_constant=lambda x: (_ for _ in ()).throw(ValueError("非有限数")))
            if not isinstance(args, dict):
                raise ValueError("扩展参数必须是 JSON 对象")
            ident = args.get("id")
            result = None
            if opcode == p.CAPS:
                result = self.capabilities()
            elif opcode == p.CLAIM:
                await self.claim()
            elif opcode == p.RELEASE:
                if self.owner:
                    if self.output_owner:
                        receipt = await self.request("bridge_release", safe=True)
                        if isinstance(receipt, dict) and receipt.get("policy_registered"):
                            result = receipt
                    self.card.ever_authorized = False
                    self.owner = self.output_owner = False
                    self.card.controller = None
                    self.card.authorized = False
                    self.reset_outputs()
                self.stop_stream()
            elif opcode == p.START:
                full_range = args.get("range", 2)
                if type(full_range) is not int or full_range not in (1, 2):
                    raise ValueError("量程必须为 1 或 2")
                frames = args.get("blocks", 0)
                if type(frames) is not int or not 0 <= frames <= 0xffffffff:
                    raise ValueError("数据块数量无效")
                self.start_stream(args.get("channels", list(range(len(self.card.config["ai"])))),
                                  args.get("rate_hz", 100), frames,
                                  metadata=args.get("metadata","every_frame"), full_range=full_range)
            elif opcode == p.STOP:
                self.stop_stream()
            elif opcode == p.TYPED_START:
                self.start_typed_stream(args.get("channels", self.card.config.get("typed", [])), args.get("rate_hz"))
            elif opcode == p.TYPED_STOP:
                self.stop_typed_stream()
            elif opcode == p.OUTPUT:
                await self.dc(args["channels"], args["volts"])
            elif opcode == p.WAVE:
                await self.table(args["channel"], args["volts"], args["rate_hz"])
            elif opcode == p.RATE:
                await self.set_output_rate(args["rate_hz"])
            elif opcode == p.STATUS:
                result = self.client_status()
            elif opcode == p.SUBSCRIBE:
                if type(args.get("enabled", True)) is not bool:
                    raise ValueError("订阅参数无效")
                self.subscribed = args.get("enabled", True)
            else:
                raise ValueError("未知扩展操作码")
            self.enqueue(p.extended_json(opcode, dict(id=ident, ok=True, result=result)))
        except (ValueError, KeyError, TypeError, struct.error) as exc:
            self.enqueue(p.extended_json(p.ERROR, dict(id=ident, ok=False, error=str(exc))))
