from collections import OrderedDict
from dataclasses import replace
from copy import deepcopy
import multiprocessing as mp
import uuid
from queue import Empty, Full
import time

from .calibration import calibrated, drive_voltage, engineering_value
from .console import ConsoleStop, console_message, log_stop
from .contracts import BoundedCommandLedger, Command, ContractError, CycleIdentity, OutputConfirmation, RecoveryObservation
from .generator import DEFAULT_PERIOD_MS, TableWave, build_table, build_wave, max_frequency, validated_period
from .hardware import Hardware, adapters
from .pdo import raw_voltage, validated_voltage, volts
from .settings import bus_defaults as defaults, validate_bus as validate
from .configuration import get_value

LEASE_NS = 2_000_000_000
PUBLISH_NS = 50_000_000
SOURCE_PUBLISH_NS = 5_000_000
RECENT_COMMAND_EPOCHS = 4
PROTECTION_ACTIONS = frozenset(("zero", "disconnect"))


def emit(queue, message):
    try:
        queue.put_nowait(message)
        return True
    except Full:
        return False


def shared_snapshot(value, previous, *, array=False):
    # Keep a coherent generation/heartbeat pair, without waiting on a lock retained by a dead parent.
    lock = value.get_lock()
    if not lock.acquire(False):
        return previous
    try:
        raw = value.get_obj()
        return tuple(raw) if array else raw.value
    finally:
        lock.release()


class Worker:
    def __init__(self, commands, events, telemetry, lease, stop, source=None, emergency=None,
                 health_lease=None, results=None, run_id=None, bus_id=None, connection_epoch=None):
        self.commands, self.events, self.telemetry = commands, events, telemetry
        self.lease, self.stop, self.source, self.emergency = lease, stop, source, emergency
        self.health_lease = health_lease
        self.results = events if results is None else results
        self.last_control_lease = (0, 0)
        self.last_health_lease = time.perf_counter_ns()
        self.run_id = run_id or uuid.uuid4().hex
        self.bus_id = bus_id
        self.emergency_seq = 0
        self.command_ledgers = OrderedDict()
        self.active_commands = {}
        self.highest_command_id = 0
        self.settings = defaults()
        self.control_mode = "WEB"
        self.bridge_cards, self.bridge_generation = {}, 0
        self.web_channels = set()
        self.channels = {"ai": [], "ao": [], "typed": []}
        self.topology = deepcopy(self.settings["topology"])
        self.connection_epoch = connection_epoch or self.run_id
        self.pending_counters = {}
        self.typed = []
        self.source_drops = 0
        self.bus = None
        self.connection, self.health = "DISCONNECTED", "NORMAL"
        self.reason = self.last_error = ""
        self.zero = "等待连接"
        self.seq = self.session = self.owner = 0
        self.scheduled_seq = 0
        self.watchdog = self.wkc = self.expected = None
        self.devices, self.mapping = [], {}
        self.values = []
        self.confirmed = list(self.values)
        self.output_confirmation = OutputConfirmation()
        self.last_protection = None
        self.wave = {}
        self.pending_acks = []
        self.pending_snapshots = {}
        self.pending_grants = {}
        self.pending_policies = {}
        self.protected_zero = set()
        self.protected_targets = {}
        self.zero_pending = False
        self.good_since = self.next_state_check = 0
        self.next_diagnostic = 0
        self.management_slot = 0
        self.management_status = {}
        self.diagnostic = {}
        self.errors = self.dropped = self.missed = self.lost_results = 0
        self.event_seq = self.lost_events = 0
        self.connection_errors = 0
        self.last_exchange = None
        self.period_ms = DEFAULT_PERIOD_MS
        self.period_revision = 0
        self.bad_count = self.bad_since = 0
        self.recovery = RecoveryObservation()
        self.pause_started_ns = None
        self.pause_count = 0
        self.last_good_ns = 0
        self.interface = ""
        self.desired = False
        self.reconnect_at = self.retry_index = 0
        self.web_lost_at = None
        self.parameter_readback = {"values":{},"fields":{},"time_ns":None}
        self.next_parameter_poll = 0
        self.parameter_drift = set()
        self.parameter_failures = set()
        self.parent_lost = False
        self.exit_reason = "requested"
        self.recovery_intent = "manual_disconnect"

    @property
    def period_ns(self):
        return self.period_ms * 1_000_000

    def identity(self):
        return CycleIdentity(self.run_id, self.bus_id or self.settings.get("id", ""), self.connection_epoch, self.seq)

    def event(self, message, category="runtime", severity="info", *, cycle=None, occurred_ns=None, **details):
        identity = cycle.as_dict() if cycle is not None else dict(
            run_id=self.run_id, bus_id=self.bus_id or self.settings.get("id", ""), connection_epoch=self.connection_epoch)
        self.event_seq += 1
        payload = dict(event_seq=self.event_seq, session=self.session, wkc=self.wkc, expected_wkc=self.expected,
                       devices=self.devices, diagnostic=self.diagnostic,
                       occurred_ns=occurred_ns if occurred_ns is not None else time.perf_counter_ns(), **identity)
        payload.update(details)
        if not emit(self.events, dict(kind="diagnostic", category=category, message=message, severity=severity,
                                     details=deepcopy(payload), published_ns=time.perf_counter_ns())):
            self.lost_events += 1

    def profile(self, kind, index):
        rows = self.channels[kind]
        return self.settings["channels"].get(rows[index]["id"], {}) if index < len(rows) else {}

    def check_drive(self, index, value):
        return drive_voltage(value, self.profile("ao", index))

    def revoke_control(self, reason, *, outcome="rejected"):
        self.owner = 0
        self.web_channels.clear()
        self.wave.clear()
        self.bridge_cards = {}
        self.bridge_generation = 0
        self.control_mode = "WEB"
        self.reason = reason
        self.cancel_counters(reason, outcome=outcome)
        self.fail_pending(reason, outcome=outcome)

    def lock(self, reason=""):
        self.values = [0.0] * len(self.values)
        self.protected_zero = set(range(len(self.values)))
        self.protected_targets.clear()
        self.zero_pending = True
        self.revoke_control(reason or "清零锁定已取消先前待完成的控制请求")
        self.reason = reason

    def close_bus(self, safe=True):
        confirmed = None
        if self.bus:
            if self.pending_counters:
                self.cancel_counters("设备连接已关闭")
            bus, self.bus = self.bus, None
            try:
                confirmed = bus.close() if safe else bus.close(safe=False)
                if safe:
                    self.zero = "零目标已收到 WKC 确认" if confirmed else "输出状态无法确认"
                    self.last_protection = dict(kind="close_zero", requested=[0.0] * len(self.values),
                                                state="acknowledged" if confirmed else "unknown",
                                                occurred_ns=time.perf_counter_ns())
            except Exception as exc:
                confirmed = False
                if safe:
                    self.zero = "输出状态无法确认"
                    self.last_protection = dict(kind="close_zero", requested=[0.0] * len(self.values),
                                                state="unknown", error=str(exc), occurred_ns=time.perf_counter_ns())
                self.event("关闭网卡时发生错误", severity="error", close_error=str(exc))
            self.devices = bus.devices
        self.last_exchange = None
        self.good_since = 0
        self.dc_error_ns = None
        self.typed = [dict(row, value=None, valid=False) for row in self.typed]
        return confirmed

    def owners(self):
        result = ["web" if i in self.web_channels else "locked" for i in range(len(self.values))]
        for ident, card in self.bridge_cards.items():
            if card["armed"]:
                for i in card["outputs"]:
                    result[i] = ident
        return result

    def source_status(self):
        confirmation = self.output_confirmation.as_dict()
        if self.bus is None or self.connection != "OP":
            confirmation["state"] = "unknown"
        ready = (self.connection == "OP" and self.health == "NORMAL" and self.good_since != 0
                 and time.perf_counter_ns()-self.good_since >= 1_000_000_000)
        return dict(connection=self.connection, health=self.health, bus_id=self.bus_id or self.settings.get("id", ""),
                    connection_epoch=self.connection_epoch, run_id=self.run_id, cycle_seq=self.seq,
                    control_mode=self.control_mode, source_drops=self.source_drops, reason=self.reason,
                    last_error=self.last_error, zero=self.zero, wkc=self.wkc, expected_wkc=self.expected,
                    watchdog_ms=self.watchdog, errors=self.errors, missed=self.missed, period_ms=self.period_ms,
                    scheduled_seq=self.scheduled_seq, missed_slots=self.missed,
                    session=self.session, ready=ready, ao=list(self.confirmed),
                    output_confirmation=confirmation, safety_receipt=self.last_protection)

    def status(self):
        return dict(**self.source_status(), mode="LIVE", bus_name=self.settings.get("name", ""),
                    topology=self.topology, typed=self.typed, emergency_seq=self.emergency_seq,
                    armed=bool(self.owner) or any(c["armed"] for c in self.bridge_cards.values()),
                    bridge_cards={k: dict(v, token=bool(v["token"])) for k,v in self.bridge_cards.items()},
                    channels=self.channels, fingerprint=self.topology.get("fingerprint") or self.mapping.get("fingerprint", ""),
                    output_owners=self.owners(), web_channels=sorted(self.web_channels), interface=self.interface,
                    devices=self.devices, mapping=self.mapping, connection_errors=self.connection_errors, dropped=self.dropped,
                    lost_results=self.lost_results, lost_events=self.lost_events, event_seq=self.event_seq,
                    targets=list(self.values), wave=list(self.wave), last_protection=self.last_protection,
                    wave_tasks={str(i): dict(shape=getattr(w,"shape","table"), frequency=w.frequency,
                                            peak=getattr(w,"peak",None)) for i,w in self.wave.items()},
                    bad_count=self.bad_count, bad_duration_ms=(time.perf_counter_ns()-self.bad_since)/1e6 if self.bad_since else 0,
                    reconnect_at_ns=self.reconnect_at, desired_connected=self.desired,
                    recovery=self.recovery.stats(), recovery_intent=self.recovery_intent,
                    management_status=self.management_status,
                    diagnostic=self.diagnostic, hardware_details=getattr(self.bus,"hardware_details",[]) if self.bus else [],
                    dc_error_ns=getattr(self, "dc_error_ns", None), diagnostic_ms=getattr(self,"diagnostic_ms",None),
                    parameter_readback=dict(self.parameter_readback,connected=self.connection=="OP"))

    def lease_valid(self, generation, now):
        owner, heartbeat = self.control_lease()
        return generation != 0 and generation == owner and heartbeat > 0 and now-heartbeat < LEASE_NS

    def control_lease(self):
        self.last_control_lease = shared_snapshot(self.lease, self.last_control_lease, array=True)
        return self.last_control_lease

    def service_healthy(self, now):
        if self.health_lease is None:
            return True
        # The parent may renew between the scheduler's clock read and the shared-value load.
        heartbeat = self.last_health_lease = shared_snapshot(self.health_lease, self.last_health_lease)
        return heartbeat > 0 and now-heartbeat < LEASE_NS

    def send_result(self, message):
        if not emit(self.results, message):
            self.lost_results += 1

    def ack(self, ident, result=None, error=None, *, outcome=None):
        response = dict(kind="result", id=ident, ok=error is None, result=deepcopy(result), error=error)
        if outcome is not None:
            response["outcome"] = outcome
        active = self.active_commands.pop(ident, None)
        if active is not None:
            ledger, envelope = active
            response.update(run_id=envelope.run_id, connection_epoch=envelope.connection_epoch,
                            command_id=envelope.command_id)
            try:
                ledger.complete(envelope.command_id, response)
            except (ContractError, TypeError) as exc:
                response.update(ok=False, result=None, error=f"命令结果无法编码：{exc}", outcome="unknown")
                ledger.complete(envelope.command_id, response)
        self.send_result(response)

    def fail_pending(self, reason, *, outcome="unknown", restore_wave=False):
        if restore_wave and self.pending_snapshots:
            self.wave = next(iter(self.pending_snapshots.values()))
            for index in self.protected_zero.union(self.protected_targets):
                self.wave.pop(index, None)
        for ident in self.pending_acks:
            if restore_wave and ident in self.pending_policies:
                self.ack(ident, dict(policy_registered=True, policy_confirmed=False,
                                     output_confirmation=self.output_confirmation.as_dict()), outcome=outcome)
            else:
                self.ack(ident, error=reason, outcome=outcome)
            if restore_wave and ident in self.pending_grants:
                self.pending_grants[ident]()
        self.pending_acks.clear()
        self.pending_snapshots.clear()
        self.pending_policies.clear()
        self.pending_grants.clear()

    def configure(self, data):
        if self.bus:
            raise ValueError("请先停止任务并断开接口，再应用硬件、校准和故障配置")
        candidate = validate(data)
        if self.bus_id is not None and candidate.get("id") != self.bus_id:
            raise ValueError("命令的总线身份不匹配")
        self.settings = candidate
        self.topology = deepcopy(self.settings["topology"])
        self.channels = deepcopy(self.topology.get("channels", {"ai": [], "ao": [], "typed": []}))
        self.values = [0.0] * len(self.channels["ao"])
        self.confirmed = list(self.values)
        self.period_ms = self.settings["hardware"]["period_ms"]
        self.period_revision += 1


    def runtime_config(self, data):
        checked = validate(data)
        if self.bus:
            if (checked.get("id") != self.settings.get("id")
                    or checked["hardware"]["interface"] != self.settings["hardware"]["interface"]
                    or checked["topology"] != self.settings["topology"]):
                raise ValueError("总线身份或拓扑变化需要断开并重新核对")
            if checked["modules"] != self.settings["modules"]:
                raise ValueError("该参数需要清零并重连应用")
            for channel in self.channels["ao"]:
                ident = channel["id"]
                if checked["channels"].get(ident,{}).get("calibration") != self.settings["channels"].get(ident,{}).get("calibration"):
                    raise ValueError("输出校准需要清零并重连应用")
            if (checked["hardware"]["sync"] != self.settings["hardware"]["sync"] or
                    checked["faults"]["policies"]["bus"] != self.settings["faults"]["policies"]["bus"]):
                raise ValueError("硬件同步或替代值需要清零并重连应用")
            if getattr(self.bus,"dc_enabled",False) and checked["hardware"]["period_ms"] != self.period_ms:
                raise ValueError("DC 周期需要清零并重连应用")
        period = checked["hardware"]["period_ms"]
        for channel,wave in self.wave.items():
            if wave.frequency > max_frequency(period):
                raise ValueError(f"AO{channel+1} 波形频率超过新周期上限 {max_frequency(period):g} Hz；原任务保持")
        if period != self.period_ms:
            self.period_ms = period
            self.period_revision += 1
        self.settings = checked
        if self.bus:
            self.bus.configuration = checked

    def poll_parameters(self, now, deadline_ns):
        values = self.parameter_readback["values"]
        for field in ("period_ms","receive_timeout_us"):
            values["hardware/"+field] = self.settings["hardware"][field]
        for field in ("consecutive","duration_ms","auto_reconnect","web_wait_ms"):
            values["faults/"+field] = self.settings["faults"][field]
        if not isinstance(self.bus,Hardware):
            return
        if now >= self.next_parameter_poll:
            self.bus.parameter_poll_start()
            self.next_parameter_poll = now+5_000_000_000
        return self.parameter_result(self.bus.parameter_poll_step(deadline_ns))

    def parameter_result(self, result):
        if result and result.get("path"):
            if result["status"] in ("deferred", "partial", "needs_maintenance", "unavailable"):
                previous = self.parameter_readback["fields"].get(result["path"], {})
                self.parameter_readback["fields"][result["path"]] = dict(previous, polling=result,
                                                                        freshness="expired")
                return result
            values = self.parameter_readback["values"]
            previous = self.parameter_readback["fields"].get(result["path"],{})
            result = dict(result)
            if result.get("error") is not None:
                if result.get("last_success_ns") is None:
                    known = previous if previous.get("last_success_ns") is not None else previous.get("polling", {})
                    result["last_success_ns"] = known.get("last_success_ns")
                    result["last_success_value"] = known.get("last_success_value")
            else:
                result["last_success_ns"] = result["time_ns"]
                result["last_success_value"] = result["value"]
            self.parameter_readback["fields"][result["path"]] = result
            self.parameter_readback["time_ns"] = result["time_ns"]
            self.parameter_readback["last_duration_ms"] = result["duration_ms"]
            values.update(self.bus.parameter_values)
            path = result["path"].split("/")
            if result["path"].endswith("/sync"):
                expected = self.settings["hardware"]["sync"]
            elif path[0] in ("modules","faults"):
                expected = get_value(self.settings,path)
            else:
                return result
            if expected is None and path[:3] == ["faults","policies","bus"]:
                expected = dict(action="zero",voltage=0)
            if result.get("error") is not None:
                if result["path"] not in self.parameter_failures:
                    self.event("设备参数读取失败","alarm","warning",parameter=result,expected=expected)
                self.parameter_failures.add(result["path"])
                return result
            if result["path"] in self.parameter_failures:
                self.parameter_failures.discard(result["path"])
                self.event("设备参数读取已恢复","alarm","info",parameter=result,expected=expected)
            mismatch = result["value"] != expected and expected not in (None,"current")
            changed = result["path"] not in self.parameter_drift if mismatch else result["path"] in self.parameter_drift
            if mismatch:
                self.parameter_drift.add(result["path"])
            else:
                self.parameter_drift.discard(result["path"])
            if changed:
                self.event("设备参数回读与配置不一致" if mismatch else "设备参数回读已恢复",
                           "alarm","warning" if mismatch else "info",
                           parameter=result,expected=expected)
        return result

    def discovered_hardware(self, interface):
        hardware = Hardware(interface, bus_id=self.settings.get("id", ""), topology=self.settings["topology"])
        self.devices = hardware.devices
        self.topology = deepcopy(hardware.topology)
        self.channels = deepcopy(hardware.channels)
        self.typed = [dict(row, value=None, raw=None, valid=False, flags={}) for row in self.channels.get("typed", [])]
        self.values = [0.0] * len(self.channels["ao"])
        self.confirmed = list(self.values)
        self.mapping = dict(fingerprint=hardware.fingerprint, channels=self.channels)
        return hardware

    def scan(self, interface):
        if self.connection == "OP":
            raise ValueError("请先断开当前总线再扫描")
        self.desired, self.reconnect_at = False, 0
        self.lock("重新扫描已撤销旧命令")
        self.close_bus()
        self.connection_epoch = uuid.uuid4().hex
        self.output_confirmation = OutputConfirmation()
        self.wkc = self.expected = None
        self.interface = interface
        self.settings["hardware"]["interface"] = interface
        try:
            self.bus = self.discovered_hardware(interface)
            self.connection, self.health = "REVIEW", "NORMAL"
            self.reason = "请核对发现的站组、模块和通道"
            self.zero = "扫描阶段，尚未进入输出运行"
            self.event("总线扫描完成，等待拓扑确认", "connection")
        except Exception as exc:
            self.connection, self.health = "FAULT", "FAULT"
            self.reason = self.last_error = str(exc)
            self.close_bus()
            raise

    def confirm_topology(self, fingerprint):
        if self.connection != "REVIEW" or self.bus is None:
            raise ValueError("请先扫描总线并核对拓扑")
        if fingerprint != self.topology.get("fingerprint"):
            raise ValueError("扫描结果已经变化，请重新核对")
        if self.topology.get("issues"):
            raise ValueError("拓扑包含未支持或无法确认的设备，暂不能进入运行")
        candidate = deepcopy(self.settings)
        candidate["topology"] = deepcopy(self.topology)
        candidate["topology"]["confirmed"] = True
        candidate["hardware"]["interface"] = self.interface
        channel_ids = {row["id"] for rows in self.channels.values() for row in rows}
        candidate["channels"] = {ident: profile for ident, profile in candidate["channels"].items()
                                 if ident in channel_ids}
        self.settings = validate(candidate)
        self.topology = deepcopy(self.settings["topology"])
        self.reason = "拓扑已确认，可以建立零输出连接"
        return deepcopy(self.settings)

    def connect(self, interface):
        if self.bus and self.connection == "OP":
            raise ValueError("请先断开")
        if self.bus and interface != self.interface:
            raise ValueError("所选网卡与本次扫描不一致，请重新扫描目标网卡")
        self.interface, self.desired = interface, True
        self.recovery_intent = "connected"
        self.lock("连接代次已更新")
        self.connection_epoch = uuid.uuid4().hex
        self.output_confirmation = OutputConfirmation()
        self.wkc = self.expected = None
        self.connection, self.health = "CONNECTING", "RECOVERING"
        self.watchdog, self.zero = None, "输出状态无法确认"
        self.bad_count = self.bad_since = 0
        try:
            if self.bus is None:
                self.bus = self.discovered_hardware(interface)
            expected = self.settings["topology"]
            if (not expected.get("confirmed") or expected.get("fingerprint") != self.bus.fingerprint
                    or self.topology.get("issues")):
                self.connection, self.health = "REVIEW", "NORMAL"
                self.desired, self.reconnect_at = False, 0
                self.reason = "拓扑需要人工核对，输出保持锁定"
                self.event(self.reason, "connection", "warning")
                return
            self.topology = deepcopy(expected)
            self.bus.configure(self.settings)
            self.devices, self.mapping, self.channels = self.bus.devices, self.bus.mapping, self.bus.channels
            self.parameter_readback = {"values":{},"fields":{},"time_ns":None}
            self.next_parameter_poll = 0
            self.parameter_drift.clear()
            self.parameter_failures.clear()
            self.management_status = {}
            self.values = [0.0] * len(self.channels["ao"])
            self.confirmed = list(self.values)
            self.watchdog, self.expected = self.bus.watchdog, self.bus.expected
            reconnecting = self.session != 0
            self.session += 1
            self.last_exchange = None
            self.dc_error_ns = None
            self.last_good_ns = self.good_since = 0
            self.pause_started_ns = None
            self.pause_count = 0
            self.recovery.observe(None, time.perf_counter_ns())
            self.next_state_check = self.next_diagnostic = 0
            self.retry_index = self.reconnect_at = 0
            self.connection, self.health = "OP", "RECOVERING" if reconnecting else "NORMAL"
            self.event("实机已连接，等待零输出稳定", "connection")
        except Exception as exc:
            if self.bus:
                self.mapping = self.bus.mapping
            self.close_bus()
            self.connection_errors += 1
            self.connection, self.health, self.reason, self.last_error = "FAULT", "FAULT", str(exc), str(exc)
            self.schedule_reconnect()
            self.event(f"连接失败：{exc}", "connection", "error")
            raise

    def cancel_counters(self, reason, *, outcome="rejected"):
        for ident in self.pending_counters:
            self.ack(ident, error=reason, outcome=outcome)
        self.pending_counters.clear()
        cancel = getattr(self.bus, "cancel_counters", None)
        if cancel:
            cancel(reason)

    def poll_counters(self, now):
        if not self.pending_counters:
            return
        statuses = self.bus.counter_status()
        for ident, pending in list(self.pending_counters.items()):
            result = statuses.get(pending["channel_id"], {})
            if result.get("state") == "complete":
                self.ack(ident, dict(self.status(), counter=result))
            elif result.get("state") == "failed":
                self.ack(ident, error=result.get("error") or "计数预置未确认")
            elif now >= pending["deadline"]:
                self.cancel_counters("计数预置等待设备确认超时")
                break
            else:
                continue
            self.pending_counters.pop(ident, None)

    def channel_arguments(self, action, args):
        if args.get("bus_id") not in (None, self.settings.get("id")):
            raise ValueError("命令的总线身份不匹配")
        if "connection_epoch" in args and args["connection_epoch"] != self.connection_epoch:
            raise ValueError("连接代次已变化，请刷新后重新操作")
        if args.get("internal"):
            return args
        if action not in ("arm", "lock_channel", "set_output", "wave", "stop_wave", "encoder_preset"):
            return args
        if args.get("connection_epoch") != self.connection_epoch:
            raise ValueError("连接代次已变化，请刷新后重新操作")
        converted = dict(args)
        if action == "encoder_preset":
            if not isinstance(args.get("channel_id"), str):
                raise ValueError("必须指定稳定通道 ID")
            return converted
        ids = [row["id"] for row in self.channels["ao"]]
        requested = args.get("channel_ids") if action in ("arm", "lock_channel") else [args.get("channel_id")]
        if not isinstance(requested, list) or not requested or any(ident not in ids for ident in requested):
            raise ValueError("指定的输出通道不属于当前总线")
        indices = [ids.index(ident)+1 for ident in requested]
        if action in ("arm", "lock_channel"):
            converted["channels"] = indices
        else:
            converted["channel"] = indices[0]
        return converted

    def schedule_reconnect(self):
        if self.desired and self.settings["faults"]["auto_reconnect"]:
            delay = (1,2,5,10,30)[min(self.retry_index,4)]
            self.retry_index += 1
            self.reconnect_at = time.perf_counter_ns()+delay*1_000_000_000

    def policy(self, kind, indices):
        for index in indices:
            ident = self.channels["ao"][index]["id"] if index < len(self.channels["ao"]) else str(index)
            default = "continue" if kind == "web" else "zero"
            rule = self.settings["faults"]["policies"][kind].get(ident, {"action": default})
            if rule["action"] == "continue":
                continue
            self.wave.pop(index, None)
            self.values[index] = (self.last_confirmed_voltage(index) if rule["action"] == "hold" else
                                  rule.get("voltage",0) if rule["action"] == "value" else 0.0)
            if kind != "bus":
                self.protected_targets[index] = self.values[index]
            self.web_channels.discard(index)
        self.owner = self.owner if self.web_channels else 0

    def last_confirmed_voltage(self, index):
        return self.confirmed[index] if index < len(self.confirmed) else 0.0

    def admit_command(self, command, now):
        epoch = command["connection_epoch"]
        action = command["action"]
        protection = action in PROTECTION_ACTIONS or action == "command_result"
        if command["run_id"] != self.run_id or command["bus_id"] != (self.bus_id or self.settings["id"]):
            raise ValueError("命令的运行或总线身份不匹配")
        if not protection and (command["emergency_seq"] != self.emergency_seq or
                               command["write_generation"] != command["owner"]):
            raise ValueError("控制代次已变化，请刷新后重新操作")
        known = self.command_ledgers.get(epoch)
        if not protection and epoch != self.connection_epoch:
            raise ValueError("连接代次已变化，请刷新后重新操作")
        envelope = Command(command["run_id"], command["bus_id"], epoch, command["command_id"],
                           command["write_generation"], command["deadline_ns"], action, command["args"])
        if envelope.command_id <= self.highest_command_id:
            if known is None:
                raise ContractError("expired_id")
            known.lookup(envelope.command_id)
        else:
            self.highest_command_id = envelope.command_id
        if known is None:
            known = BoundedCommandLedger(self.run_id, envelope.bus_id, epoch)
            self.command_ledgers[epoch] = known
            if len(self.command_ledgers) > RECENT_COMMAND_EPOCHS:
                self.command_ledgers.popitem(last=False)
        generation = command["write_generation"] if protection else self.control_lease()[0]
        admission = known.admit(envelope, now_ns=now, write_generation=generation)
        if not admission.created:
            if admission.result is not None:
                self.send_result(dict(admission.result, id=command["id"]))
            return False
        if not known.start(envelope, now_ns=now, write_generation=generation):
            result = known.lookup(envelope.command_id).result
            self.send_result(dict(kind="result", id=command["id"], ok=False, result=result,
                                  error="命令已过期或控制代次已变化", outcome="rejected"))
            return False
        self.active_commands[command["id"]] = known, envelope
        return True

    def command(self, command, now):
        ident, action, args, generation = (command[key] for key in ("id","action","args","owner"))
        try:
            if ident in self.active_commands:
                return
            if "command_id" in command:
                if not self.admit_command(command, now):
                    return
            elif self.health_lease is not None:
                raise ValueError("命令缺少运行接口标识")
            if action == "command_result":
                ledger = self.command_ledgers.get(args["connection_epoch"])
                try:
                    stored = ledger.lookup(args["command_id"]) if ledger is not None else None
                except ContractError as exc:
                    if exc.code not in ("unknown_id", "expired_id"):
                        raise
                    return self.ack(ident, dict(state=exc.code, response=None))
                return self.ack(ident, dict(state=stored.state if stored is not None else "unknown",
                                            response=stored.result if stored is not None else None))
            if action == "adapters":
                return self.ack(ident, adapters())
            if action not in PROTECTION_ACTIONS and not self.lease_valid(generation, now):
                raise ValueError("后端服务租约已失效")
            if action not in PROTECTION_ACTIONS:
                args = self.channel_arguments(action, args)
            if action.startswith("bridge_"):
                return self.bridge_command(ident, action, args, generation, now)
            if action == "configure":
                self.configure(args["config"])
            elif action == "runtime_config":
                self.runtime_config(args["config"])
            elif action in ("link_fault", "runtime_fault"):
                self.fault(args.get("reason", "链路故障"), intent=action)
            elif action == "web_presence":
                self.web_lost_at = None if args["present"] else self.web_lost_at or now
            elif action == "scan":
                self.scan(args["interface"])
            elif action == "confirm_topology":
                config = self.confirm_topology(args["fingerprint"])
                return self.ack(ident, dict(self.status(), bus_config=config))
            elif action == "connect":
                self.connect(args["interface"])
            elif action == "encoder_preset":
                if not self.status()["ready"]:
                    raise ValueError("等待总线稳定后再预置计数")
                channel_id = args["channel_id"]
                if any(p["channel_id"] == channel_id for p in self.pending_counters.values()):
                    raise ValueError("该通道已有待完成的计数预置")
                self.bus.request_counter(channel_id, args["value"])
                self.pending_counters[ident] = dict(channel_id=channel_id, generation=generation,
                                                    deadline=min(now+LEASE_NS, command.get("deadline_ns", now+LEASE_NS)))
                return
            elif action == "disconnect":
                self.desired = False
                self.reconnect_at = 0
                self.recovery_intent = "manual_disconnect"
                self.lock()
                self.close_bus()
                self.connection, self.health = "DISCONNECTED", "NORMAL"
            elif action == "set_period":
                period = validated_period(args.get("period_ms"))
                if self.bus and getattr(self.bus,"dc_enabled",False):
                    raise ValueError("DC 模式修改周期请先断开并保存硬件设置")
                for channel,wave in self.wave.items():
                    if wave.frequency > max_frequency(period):
                        raise ValueError(f"AO{channel+1} 正在运行 {wave.frequency:g} Hz，新周期上限为 {max_frequency(period):g} Hz")
                self.period_ms = period
                self.settings["hardware"]["period_ms"] = period
                self.period_revision += 1
            elif action == "zero":
                self.lock()
                if self.connection != "OP" or self.bus is None:
                    self.zero = "输出状态无法确认；再次连接后先执行零目标"
                    raise ValueError(self.zero)
                self.pending_acks.append(ident)
                return
            elif action == "maintenance_read":
                result = self.maintenance_read(args, command.get("deadline_ns"))
                return self.ack(ident, result=result)
            elif action in ("arm", "lock_channel"):
                if not self.status()["ready"]:
                    raise ValueError("等待通信连续正常 1 秒")
                channels = args.get("channels", list(range(1,len(self.values)+1)))
                indices = self.validate_channels(channels)
                if action == "arm":
                    occupied = {i for c in self.bridge_cards.values() if c["armed"] for i in c["outputs"]}
                    if any(i in occupied for i in indices):
                        raise ValueError("通道正由 TCP 控制，请先停止对应虚拟卡")
                    granted = set(indices) - self.web_channels
                    self.zero_channels(granted)
                    self.web_channels.update(indices)
                    self.owner = generation
                    self.pending_grants[ident] = lambda: self.revoke_web_channels(granted)
                else:
                    if any(i not in self.web_channels for i in indices):
                        raise ValueError("只能锁定网页拥有的通道")
                    self.zero_channels(indices)
                    self.web_channels.difference_update(indices)
                    self.owner = generation if self.web_channels else 0
                self.pending_acks.append(ident)
                return
            elif action in ("set_output","wave","stop_wave"):
                index = self.validate_channels([args.get("channel")])[0]
                if self.owner != generation or index not in self.web_channels or not self.status()["ready"]:
                    raise ValueError("请先允许网页控制此通道")
                if action in ("set_output", "wave"):
                    self.pending_snapshots[ident] = dict(self.wave)
                if action == "wave":
                    wave = build_wave(args.get("shape"),args.get("peak"),args.get("frequency"),self.period_ms,now)
                    for value in (-wave.peak, wave.peak):
                        self.check_drive(index,value)
                    self.wave[index] = wave
                else:
                    if action == "stop_wave":
                        self.protected_zero.add(index)
                    voltage = 0.0 if action == "stop_wave" else validated_voltage(args.get("voltage"))
                    self.check_drive(index,voltage)
                    self.wave.pop(index,None)
                    self.values[index] = voltage
                self.pending_acks.append(ident)
                return
            else:
                raise ValueError("未知命令")
            self.ack(ident,self.status())
        except Exception as exc:
            self.pending_snapshots.pop(ident,None)
            self.ack(ident,error=str(exc) or type(exc).__name__,outcome="rejected")

    def validate_channels(self, channels):
        if not isinstance(channels,list) or not channels or any(type(c) is not int or not 1 <= c <= len(self.values) for c in channels):
            raise ValueError("输出通道编号无效")
        if len(channels) != len(set(channels)):
            raise ValueError("输出通道重复")
        return [c-1 for c in channels]

    def zero_channels(self, channels):
        for index in channels:
            self.values[index] = 0.0
            self.protected_zero.add(index)
            self.protected_targets.pop(index, None)
            self.wave.pop(index,None)

    def revoke_web_channels(self, channels):
        self.web_channels.difference_update(channels)
        if not self.web_channels:
            self.owner = 0

    def bridge_command(self, ident, action, args, generation, now):
        if action == "bridge_setup":
            if self.bridge_cards or not self.status()["ready"]:
                raise ValueError("请先停止发布，并等待实机稳定")
            cards, used = {}, set()
            for card in args["cards"]:
                outputs = card["outputs"]
                if (not isinstance(card["id"],str) or card["id"] in cards or len(outputs)!=len(set(outputs)) or
                        any(type(i) is not int or not 0 <= i < len(self.values) or i in used for i in outputs)):
                    raise ValueError("虚拟卡可写输出占用无效或重复")
                used.update(outputs)
                cards[card["id"]] = dict(outputs=outputs,token=None,armed=False)
            self.bridge_cards = cards
            self.control_mode,self.bridge_generation = "TCP",generation
        elif action == "bridge_add":
            card = args["definition"]
            used = {i for c in self.bridge_cards.values() for i in c["outputs"]}
            if card["id"] in self.bridge_cards or any(i in used or not 0 <= i < len(self.values) for i in card["outputs"]):
                raise ValueError("虚拟卡 ID 或可写通道重复")
            self.bridge_cards[card["id"]] = dict(outputs=card["outputs"], token=None, armed=False)
            self.control_mode, self.bridge_generation = "TCP", generation
        elif action == "bridge_disable":
            card = self.bridge_cards.pop(args["card"], None)
            if card:
                self.zero_channels(card["outputs"])
            if not self.bridge_cards:
                self.control_mode, self.bridge_generation = "WEB", 0
        elif action == "bridge_stop":
            for card in self.bridge_cards.values():
                self.zero_channels(card["outputs"])
            self.bridge_cards = {}
            self.control_mode,self.bridge_generation = "WEB",0
        else:
            if self.bridge_generation != generation:
                raise ValueError("TCP 控制代次已失效")
            card = self.bridge_cards.get(args.get("card"))
            if card is None:
                raise ValueError("虚拟卡未登记")
            if action == "bridge_authorize":
                if card["token"]:
                    raise ValueError("请先断开该卡的控制客户端")
                self.zero_channels(card["outputs"])
                self.web_channels.difference_update(card["outputs"])
                self.owner = generation if self.web_channels else 0
                card["armed"] = True
                self.pending_grants[ident] = lambda: card.update(armed=False)
            elif action == "bridge_claim":
                if not card["armed"] or card["token"] is not None or not self.status()["ready"]:
                    raise ValueError("虚拟卡未授权、已有控制连接或实机未就绪")
                card["token"] = args["token"]
                self.pending_grants[ident] = lambda: card.update(token=None)
            else:
                if not card["token"] or card["token"] != args.get("token"):
                    raise ValueError("该连接没有虚拟卡控制权")
                if action == "bridge_release":
                    if args.get("safe"):
                        self.zero_channels(card["outputs"])
                    else:
                        self.policy("tcp",card["outputs"])
                    card.update(token=None,armed=False)
                    self.pending_policies[ident] = True
                elif action in ("bridge_output","bridge_table"):
                    if not self.status()["ready"]:
                        raise ValueError("实机未就绪")
                    prepared = []
                    for item in args["changes"]:
                        index = item["index"]
                        if type(index) is not int or index not in card["outputs"]:
                            raise ValueError("超出该虚拟卡的可写输出范围")
                        if action == "bridge_table":
                            value = build_table(item["table"],item["rate"],self.period_ms,now)
                            for v in value.table:
                                self.check_drive(index,v)
                        else:
                            value = validated_voltage(item["voltage"])
                            self.check_drive(index,value)
                        prepared.append((index,value))
                    self.pending_snapshots[ident] = dict(self.wave)
                    for index,value in prepared:
                        if action == "bridge_table":
                            self.wave[index] = value
                        else:
                            self.wave.pop(index,None)
                            self.values[index] = value
                elif action == "bridge_rate":
                    build_table([0.0],args["rate"],self.period_ms,now)
                    prepared = {}
                    for index in card["outputs"]:
                        wave = self.wave.get(index)
                        if isinstance(wave,TableWave):
                            checked = build_table(wave.table,args["rate"],self.period_ms,now)
                            prepared[index] = wave.reclock(checked.rate,now)
                    self.pending_snapshots[ident] = dict(self.wave)
                    self.wave.update(prepared)
                else:
                    raise ValueError("未知桥接命令")
        self.pending_acks.append(ident)

    def exchange(self, targets):
        bus = self.bus
        previous = bus.last_send_ns, bus.last_receive_ns
        start = receive = None
        wkc, error = None, None
        try:
            commands = [self.check_drive(i, v) for i, v in enumerate(targets)]
            wkc = bus.exchange(commands)
            start, receive = bus.last_send_ns, bus.last_receive_ns
        except Exception as exc:
            error = str(exc) or type(exc).__name__
            current = bus.last_send_ns, bus.last_receive_ns
            start, receive = (after if type(after) is int and after != before else None
                              for before, after in zip(previous, current))
        timing = dict(send_ns=start, return_ns=receive, finished_ns=time.perf_counter_ns(),
                      roundtrip_ms=(receive-start)/1e6 if start is not None and receive is not None else None)
        return wkc, timing, error

    def safety_exchange(self, kind, cycle, *, track=True):
        target = list(self.values)
        receipt = dict(kind=kind, requested=target, wkc=None, expected_wkc=self.expected, state="unknown",
                       occurred_ns=time.perf_counter_ns())
        if self.bus is not None and self.connection == "OP":
            safety_cycle = cycle or CycleIdentity(self.run_id, self.bus_id or self.settings["id"],
                                                   self.connection_epoch, max(self.seq, 1))
            wkc, timing, error = self.exchange(target)
            acknowledged = wkc is not None and wkc == self.expected
            if track:
                self.track_safety_confirmation(target, safety_cycle, acknowledged)
            receipt.update(timing, wkc=wkc, error=error, state="acknowledged" if acknowledged else "unknown")
            if acknowledged:
                self.confirmed = self.confirmed_voltages(target)
        self.last_protection = receipt
        return receipt

    def track_safety_confirmation(self, target, cycle, acknowledged):
        if self.output_confirmation.safety_cycle != cycle:
            self.output_confirmation = self.output_confirmation.request(target, cycle, safety=True).observe(
                cycle, acknowledged=acknowledged, safety=True)

    def fault(self, error, *, cycle=None, occurred_ns=None, timing=None, intent="link_fault"):
        occurred_ns = occurred_ns if occurred_ns is not None else time.perf_counter_ns()
        owners, outputs, wkc = self.owners(), list(self.confirmed), self.wkc if cycle is not None else None
        ordinary = self.output_confirmation.as_dict()
        self.revoke_control("故障时待完成的控制目标缺少确认", outcome="unknown")
        self.policy("bus", range(len(self.values)))
        for i in self.protected_zero:
            self.values[i] = 0.0
        receipt = self.safety_exchange("fault_policy", cycle)
        self.last_error = self.reason = error
        self.zero = ("故障策略已收到 WKC 确认；断开后当前输出状态无法确认" if receipt["state"] == "acknowledged"
                     else "故障策略已请求；输出状态无法确认")
        self.recovery_intent = intent
        self.event(error, "runtime", "error", cycle=cycle, occurred_ns=occurred_ns, outputs=outputs,
                   owners=owners, timing=timing, wkc=wkc, output_confirmation=ordinary,
                   policy=self.settings["faults"]["policies"]["bus"], requested=receipt["requested"],
                   policy_wkc=receipt["wkc"], policy_confirmed=receipt["state"] == "acknowledged",
                   safety_receipt=receipt, recovery_intent=intent)
        priority_zero = self.fault_exit_zero()
        if not priority_zero:
            self.post_fault_diagnostic(cycle)
            priority_zero = self.fault_exit_zero()
        if priority_zero:
            self.lock("故障处理期间已收到优先清零或退出请求")
        self.close_bus(safe=priority_zero)
        self.connection, self.health = "FAULT", "FAULT"
        if intent == "link_fault":
            self.schedule_reconnect()
        else:
            self.desired, self.reconnect_at = False, 0
        return receipt

    def post_fault_diagnostic(self, cycle):
        if not getattr(type(self.bus), "diagnostic_poll_step", None):
            return
        now = time.perf_counter_ns()
        try:
            self.bus.diagnostic_poll_start()
            result = self.bus.diagnostic_poll_step(now + min(self.period_ns, 2_000_000))
            if result is not None:
                self.diagnostic = self.bus.diagnostic_cached()
                self.event("保护动作后的设备诊断", cycle=cycle, device_diagnostic=result)
        except Exception as exc:
            self.event("保护动作后的设备诊断失败", severity="warning", cycle=cycle,
                       diagnostic_error=str(exc) or type(exc).__name__)

    def fault_exit_zero(self):
        return (self.take_emergency() or self.stop.is_set()
                or not self.lifecycle_healthy(mp.parent_process(), time.perf_counter_ns()))

    def confirmed_voltages(self, targets):
        return [calibrated(volts(raw_voltage(self.check_drive(i, v))), self.profile("ao", i))
                for i, v in enumerate(targets)]

    def pending_expired(self, now):
        return any(ident in self.active_commands and now >= self.active_commands[ident][1].deadline_ns
                   for ident in self.pending_acks)

    def cycle(self, now, planned_ns=None):
        self.seq += 1
        self.scheduled_seq += 1
        cycle = self.identity()
        planned_ns = now if planned_ns is None else planned_ns
        self.wkc = None
        protection_error = None
        safety_receipt = None
        if ((self.owner and not self.lease_valid(self.owner,now)) or
                (self.bridge_generation and not self.lease_valid(self.bridge_generation,now)) or
                any(not self.lease_valid(p["generation"], now) for p in self.pending_counters.values())):
            if not self.take_emergency():
                protection_error = "控制租约失效，执行总线故障策略"
                safety_receipt = self.fault(protection_error, cycle=cycle, occurred_ns=now, intent="control_lease_lost")
        if self.web_lost_at is not None and now-self.web_lost_at >= self.settings["faults"]["web_wait_ms"]*1000000:
            self.policy("web",list(self.web_channels))
            self.web_lost_at = None
        count = len(self.channels["ai"])
        raw,flags,valid = [None]*count,[None]*count,[False]*count
        confirmed = [None]*len(self.values)
        error = protection_error
        wkc = interval = None
        occurred_ns = now if protection_error else None
        outcome = "not_attempted"
        timing = dict(send_ns=None, return_ns=None, finished_ns=None, roundtrip_ms=None)
        output = self.output_confirmation.as_dict()
        typed = [dict(row, value=None, valid=False) for row in self.typed]
        if self.bus and self.connection == "OP":
            if self.pending_expired(now):
                self.lock("待发送控制命令已超出截止时间，已请求清零锁定")
            if self.health == "NORMAL":
                for channel,wave in self.wave.items():
                    self.values[channel] = wave.voltage_at(now)
            targets = list(self.values)
            self.output_confirmation = self.output_confirmation.request(targets, cycle)
            self.wkc, timing, exchange_error = self.exchange(targets)
            wkc = self.wkc
            acknowledged = wkc is not None and wkc == self.expected
            self.output_confirmation = self.output_confirmation.observe(cycle, acknowledged=acknowledged)
            output = self.output_confirmation.as_dict()
            start_ns = timing["send_ns"]
            if start_ns is not None:
                interval = (start_ns-self.last_exchange)/1e6 if self.last_exchange else None
                self.last_exchange = start_ns
            timing.update(interval_ms=interval, period_ms=self.period_ms, planned_ns=planned_ns)
            occurred_ns = timing["return_ns"] if timing["return_ns"] is not None else timing["finished_ns"]
            if self.zero_pending:
                safety_receipt = dict(kind="zero_request", requested=targets, wkc=wkc, expected_wkc=self.expected,
                                      state="acknowledged" if acknowledged else "unknown", occurred_ns=occurred_ns,
                                      error=exchange_error, **timing)
                self.last_protection = safety_receipt
                self.zero_pending = not acknowledged
            try:
                if not acknowledged:
                    outcome = "exchange_error" if exchange_error else "no_frame" if wkc is None or wkc < 0 else "bad_wkc"
                    self.errors += 1
                    self.bad_count += 1
                    self.bad_since = self.bad_since or now
                    if self.pause_started_ns is None:
                        self.pause_started_ns = self.last_good_ns or now
                    self.pause_count += 1
                    self.recovery.observe(None if outcome in ("exchange_error", "no_frame") else False, now)
                    self.good_since = 0
                    self.values = [0.0 if i in self.protected_zero else
                                   self.protected_targets.get(i, self.last_confirmed_voltage(i))
                                   for i in range(len(self.values))]
                    self.health, self.zero = "TOLERATING", "本轮输出目标缺少回执；输出状态无法确认"
                    self.reason = exchange_error or f"WKC 异常：{wkc}/{self.expected}"
                    error = self.reason
                    f = self.settings["faults"]
                    if exchange_error:
                        raise RuntimeError(exchange_error)
                    if self.bad_count >= f["consecutive"] or now-self.bad_since >= f["duration_ms"]*1_000_000:
                        raise RuntimeError(self.reason+f"；已达容错阈值（{self.bad_count} 次）")
                    self.fail_pending("本轮输出目标缺少回执；设备可能已收到请求", restore_wave=True)
                    if self.bad_count == 1:
                        self.event(self.reason, "runtime", "warning", cycle=cycle, occurred_ns=occurred_ns,
                                   timing=timing, output_confirmation=output, cycle_outcome=outcome)
                else:
                    outcome = "ok"
                    self.bad_count = self.bad_since = 0
                    confirmed = self.confirmed_voltages(targets)
                    self.confirmed = list(confirmed)
                    if not getattr(type(self.bus), "state_poll_step", None) and now >= self.next_state_check:
                        self.next_state_check = now+100_000_000
                        if not self.bus.check_op():
                            raise RuntimeError("从站退出 OP")
                        self.devices = self.bus.devices
                    raw,flags = self.bus.read()
                    typed = deepcopy(getattr(self.bus, "typed_samples", []))
                    for row in typed:
                        row.setdefault("id", row.get("channel_id"))
                        row.setdefault("channel_id", row.get("id"))
                    self.typed = typed
                    valid = [not any((f or {}).get(k) for k in ("underrange","overrange","error","sync_error","invalid"))
                             and not ((f or {}).get("status",0)&0x6043) for f in flags]
                    self.last_good_ns = now
                    self.protected_zero.clear()
                    self.protected_targets.clear()
                    self.zero = "有非零目标" if any(abs(v)>0.001 for v in confirmed) else "零目标已收到 WKC 确认"
                    self.good_since = self.good_since or now
                    stable = self.recovery.observe(True, now)
                    if self.health in ("TOLERATING", "RECOVERING"):
                        self.health, self.reason = "RECOVERING", "等待连续有效周期通过恢复观察"
                        if stable:
                            self.health, self.reason = "NORMAL", ""
                            if self.pause_started_ns is not None:
                                elapsed = now-self.pause_started_ns
                                self.wave = {i: replace(w, start_ns=w.start_ns+elapsed) for i,w in self.wave.items()}
                                self.event(f"通信恢复观察通过，暂停 {elapsed/1e6:.1f} ms，异常 {self.pause_count} 次",
                                           cycle=cycle, occurred_ns=occurred_ns)
                                self.pause_started_ns, self.pause_count = None, 0
                    self.poll_counters(now)
            except Exception as exc:
                error = str(exc) or type(exc).__name__
                if acknowledged:
                    outcome = "processing_error"
                    self.errors += 1
                    self.recovery.observe(None, now)
                    raw, flags, valid = [None]*count, [None]*count, [False]*count
                    typed = [dict(row, value=None, valid=False) for row in typed]
                    confirmed = [None]*len(self.values)
                safety_receipt = self.fault(error, cycle=cycle, occurred_ns=occurred_ns, timing=timing)
        if outcome == "ok" and error is None:
            for ident in self.pending_acks:
                self.ack(ident, self.status())
            self.pending_acks.clear()
            self.pending_snapshots.clear()
            self.pending_policies.clear()
            self.pending_grants.clear()
        self.typed = typed
        ai = [calibrated(volts(x),self.profile("ai",i)) if ok else None for i,(x,ok) in enumerate(zip(raw,valid))]
        engineering = [engineering_value(v,self.profile("ai",i)) for i,v in enumerate(ai)]
        ao_engineering = [engineering_value(v,self.profile("ao",i)) for i,v in enumerate(confirmed)]
        finished_ns = timing["finished_ns"] if self.connection == "FAULT" and timing["finished_ns"] is not None else time.perf_counter_ns()
        return dict(seq=cycle.cycle_seq, time_ns=now, mode="LIVE", session=self.session, raw=raw, flags=flags, valid=valid,
                    **cycle.as_dict(), typed=typed, planned_ns=planned_ns, finished_ns=finished_ns,
                    scheduled_seq=self.scheduled_seq, missed_slots=self.missed,
                    exchange_finished_ns=timing["finished_ns"],
                    send_ns=timing["send_ns"], return_ns=timing["return_ns"], occurred_ns=occurred_ns,
                    ao_valid=outcome == "ok" and error is None, output_confirmation=output,
                    cycle_outcome=outcome, error=error, safety_receipt=safety_receipt,
                    host_send_ns=timing["send_ns"], host_return_ns=timing["return_ns"], ai=ai, ao=confirmed,
                    engineering=engineering,ao_engineering=ao_engineering,
                    wkc=wkc,expected_wkc=self.expected,interval_ms=interval,roundtrip_ms=timing["roundtrip_ms"],
                    period_ms=self.period_ms,health=self.health)

    def management(self, now, deadline, sample):
        if not getattr(type(self.bus), "state_poll_step", None):
            return
        if now >= self.next_state_check:
            self.next_state_check = now + 100_000_000
            self.bus.state_poll_start()
        if now >= self.next_diagnostic:
            self.next_diagnostic = now + 5_000_000_000
            self.bus.diagnostic_poll_start()
        slot = self.management_slot
        self.management_slot = (self.management_slot + 1) % 3
        if slot == 0:
            result = self.bus.state_poll_step(deadline)
            if result is not None:
                self.management_status["state"] = result
                self.diagnostic_ms = result.get("duration_ms")
                self.devices = self.bus.devices
                if result.get("status") == "ok" and result.get("op") is False:
                    anchor = self.identity()
                    timing = {k: sample[k] for k in ("planned_ns", "send_ns", "return_ns", "finished_ns", "period_ms")}
                    self.fault("从站退出 OP", cycle=anchor, occurred_ns=result["time_ns"], timing=timing)
        elif slot == 1:
            result = self.bus.diagnostic_poll_step(deadline)
            if result is not None:
                self.management_status["diagnostic"] = result
                self.diagnostic = self.bus.diagnostic_cached()
        else:
            result = self.poll_parameters(now, deadline)
            if result is not None:
                self.management_status["parameter"] = result

    def take_emergency(self):
        if self.emergency is None:
            return False
        if hasattr(self.emergency, "get_obj"):
            current = shared_snapshot(self.emergency, self.emergency_seq)
            if current == self.emergency_seq:
                return False
            self.emergency_seq = current
        else:
            if not self.emergency.is_set():
                return False
            self.emergency.clear()
        self.lock("优先清零已请求")
        return True

    def maintenance_read(self, args, command_deadline=None):
        target = args.get("target", "parameter")
        if target not in ("parameter", "diagnostic"):
            raise ValueError("维护读取类型无效")
        if not self.status()["ready"] or not getattr(type(self.bus), "state_poll_step", None):
            raise ValueError("等待设备通信稳定后再进入零输出维护窗口")
        now = time.perf_counter_ns()
        deadline = min(command_deadline, now+50_000_000) if command_deadline is not None else now+50_000_000
        if deadline-now < 25_000_000:
            raise ValueError("命令剩余时间不足以进入零输出维护窗口")
        self.lock("维护读取期间输出保持锁定")
        cycle = self.identity()
        before = self.safety_exchange("maintenance_zero_before", cycle, track=False)
        if before["state"] != "acknowledged":
            self.fault("进入维护前未确认零目标", cycle=cycle)
            raise ValueError("未收到零目标回执，维护读取已取消")
        if self.take_emergency() or self.stop.is_set() or not self.service_healthy(time.perf_counter_ns()):
            raise ValueError("收到优先保护请求，维护读取已取消")
        try:
            if target == "parameter":
                result = self.parameter_result(self.bus.parameter_poll_step(deadline, maintenance=True))
            else:
                result = self.bus.diagnostic_poll_step(deadline, maintenance=True)
                self.diagnostic = self.bus.diagnostic_cached()
        finally:
            after = self.safety_exchange("maintenance_zero_after", cycle, track=False)
            if after["state"] != "acknowledged":
                self.fault("退出维护时未确认零目标", cycle=cycle)
        if after["state"] != "acknowledged":
            raise ValueError("维护完成后输出状态无法确认")
        self.track_safety_confirmation(after["requested"], cycle, True)
        self.event("零输出维护窗口已结束", "connection", cycle=cycle,
                   maintenance=result, before=before, after=after)
        return dict(target=target, readback=result, protection=after)

    def lifecycle_healthy(self, parent, now):
        if parent is not None and not parent.is_alive():
            self.parent_lost = True
            self.exit_reason = "parent_exit"
        elif not self.service_healthy(now):
            self.exit_reason = "service_lease_lost"
        else:
            return True
        self.recovery_intent = self.exit_reason
        self.desired, self.reconnect_at = False, 0
        return False

    def publish(self, queue, samples, published_ns):
        for sample in samples:
            sample.setdefault("published_ns", published_ns)
        status = self.source_status() if queue is self.source else deepcopy(self.status())
        return emit(queue, dict(status=status, samples=samples, published_ns=published_ns))

    def run(self):
        parent = mp.parent_process()
        deadline = time.perf_counter_ns()
        publish_at = source_at = deadline
        batch, sources = [], []
        integral = 0
        while not self.stop.is_set():
            now = time.perf_counter_ns()
            if not self.lifecycle_healthy(parent, now):
                break
            self.take_emergency()
            revision,session = self.period_revision,self.session
            if self.bus is None and self.reconnect_at and now >= self.reconnect_at:
                retry = self.retry_index
                try:
                    self.connect(self.interface)
                except Exception:
                    self.retry_index = retry
                    self.schedule_reconnect()
            online = self.bus is not None and self.connection == "OP"
            sample = None
            if online:
                now = time.perf_counter_ns()
                sample = self.cycle(now, deadline if self.session == session else now)
                batch.append(sample)
                if self.source is not None:
                    sources.append(sample)
            step = self.period_ns if online else PUBLISH_NS
            if revision != self.period_revision or session != self.session or not online:
                deadline = now
                integral = 0
            correction = 0
            if online and getattr(self.bus,"dc_enabled",False):
                dc = self.bus.master.dc_time
                target_phase = -min(step//4, 1000000)
                phase = (dc-target_phase+step//2)%step-step//2
                self.dc_error_ns = phase
                integral = max(-step*100,min(step*100,integral+phase))
                correction = max(-step//10,min(step//10,-phase//100-integral//20000))
            deadline += step+correction
            if self.stop.is_set() or not self.lifecycle_healthy(parent, time.perf_counter_ns()):
                break
            self.take_emergency()
            try:
                command = self.commands.get_nowait()
            except Empty:
                command = None
            if command:
                self.command(command, time.perf_counter_ns())
            now = time.perf_counter_ns()
            still_online = self.bus is not None and self.connection == "OP"
            if still_online and sample is not None and sample["cycle_outcome"] == "ok" and session == self.session:
                if not self.stop.is_set() and not self.take_emergency() and self.lifecycle_healthy(parent, now):
                    self.management(now, deadline, sample)
            now = time.perf_counter_ns()
            state_changed = (self.bus is not None and self.connection == "OP") != online
            if self.source is not None and (now >= source_at or state_changed):
                if not self.publish(self.source, sources, now):
                    self.source_drops += len(sources)
                sources = []
                source_at = now + SOURCE_PUBLISH_NS
            if now >= publish_at or state_changed:
                if not self.publish(self.telemetry, batch, now):
                    self.dropped += len(batch)
                batch = []
                publish_at = now + PUBLISH_NS
            if revision != self.period_revision or session != self.session or state_changed:
                deadline, integral = now, 0
                continue
            end = time.perf_counter_ns()
            if deadline <= end:
                skipped = (end-deadline)//step+1
                if online:
                    self.missed += skipped
                    self.scheduled_seq += skipped
                    self.recovery.observe(None, end)
                    if self.health == "RECOVERING":
                        self.good_since = 0
                deadline += skipped*step
            time.sleep(max(0,(deadline-time.perf_counter_ns())/1e9))
        now = time.perf_counter_ns()
        if sources and not self.publish(self.source, sources, now):
            self.source_drops += len(sources)
        if batch and not self.publish(self.telemetry, batch, now):
            self.dropped += len(batch)


def run_worker(commands, events, telemetry, lease, stop, cleanup_done, source=None, emergency=None,
               health_lease=None, results=None, run_id=None, bus_id=None, connection_epoch=None):
    worker = Worker(commands, events, telemetry, lease, stop, source, emergency, health_lease,
                    results, run_id, bus_id, connection_epoch)
    with ConsoleStop(lambda source: worker.stop.set()):
        try:
            worker.run()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                try:
                    worker.lock()
                finally:
                    confirmed = worker.close_bus()
                    zero = "not_connected" if confirmed is None else "confirmed" if confirmed else "unknown"
                    log_stop("worker_stop", zero=zero, reason=worker.exit_reason)
            finally:
                cleanup_done.set()
            if confirmed is not None:
                console_message(f"EtherCAT 停止结果：{worker.zero}")
            if worker.exit_reason in ("parent_exit", "service_lease_lost"):
                # 接收进程已不存在，避免退出时等待其消费残留队列。
                for queue in (commands, events, telemetry, source, results):
                    cancel = getattr(queue, "cancel_join_thread", None)
                    if cancel:
                        cancel()
