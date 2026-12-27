"""Present scoped native data through the existing Python service interfaces."""
from collections import OrderedDict, deque
from copy import deepcopy
from dataclasses import dataclass, field
from threading import RLock

from ..calibration import engineering_value
from ..configuration import expected_parameter, get_value
from ..contracts import ContractError, EVENT_VERSION
from ..contracts.state import status_order
from ..pdo import FLAGS
from ..topology import confirm, from_descriptors
from .management import NativeManagementCache
from .transport import SampleConnection, SampleError, SampleHealth, SampleReceipt, SampleTypedKind


_IDENTITY = ("run_id", "bus_id", "connection_epoch")
_HEALTH = {SampleHealth.UNKNOWN: "FAULT", SampleHealth.HEALTHY: "NORMAL", SampleHealth.DEGRADED: "TOLERATING",
           SampleHealth.FAULT: "FAULT", SampleHealth.RECOVERING: "RECOVERING"}
_CONNECTION = {SampleConnection.UNKNOWN: "FAULT", SampleConnection.DISCONNECTED: "DISCONNECTED",
               SampleConnection.CONNECTING: "CONNECTING", SampleConnection.OPERATIONAL: "OP",
               SampleConnection.STOPPING: "DISCONNECTED"}
_CYCLE_OUTCOME = {SampleError.NONE: "ok", SampleError.NO_FRAME: "no_frame", SampleError.WKC_MISMATCH: "bad_wkc",
                  SampleError.EXCHANGE_ERROR: "exchange_error", SampleError.LEASE_LOST: "lease_lost",
                  SampleError.LINK_LOST: "link_lost", SampleError.STOPPING: "stopping", SampleError.MANAGEMENT: "processing_error"}
_AI_FLAGS = {sub: (name, 2 if sub in (3, 5) else 1) for sub, name in FLAGS.items()}
_COUNTER_FLAGS = {3: ("set_counter_done", 1), 8: ("extrapolation_stall", 1), 9: ("input_a", 1),
                  10: ("input_b", 1), 14: ("sync_error", 1), 16: ("toggle", 1)}
_SOURCE_KEYS = (
    *_IDENTITY, "connection", "health", "ready", "control_mode", "period_ms", "expected_wkc", "wkc", "watchdog_ms",
    "errors", "missed", "source_drops", "reason", "last_error", "zero", "cycle_seq", "scheduled_seq", "missed_slots",
    "output_confirmation", "ordinary_output_confirmation", "last_exchange_confirmation", "safety_receipt", "ao", "session",
    "status_revision", "status_captured_ns", "event_seq",
)
_MAX_SCOPES = 8
_DISCOVERY_DEVICE_FIELDS = ("position", "slave_position", "id", "module_id", "station_id", "station_index",
                            "slot", "name", "label", "kind", "serial", "alias", "port_links", "issues")


def scope_of(payload):
    return tuple(payload[key] for key in _IDENTITY)


def _discovery_device(module):
    row = {key: module[key] for key in _DISCOVERY_DEVICE_FIELDS if key in module}
    for key in ("vendor", "product", "revision"):
        row[key] = f"0x{module[key]:08X}"
    value = module.get("state")
    try:
        observed_state = int(value, 16) if isinstance(value, str) else value
    except ValueError:
        observed_state = None
    known = type(observed_state) is int and 0 < observed_state <= 0xFF and (observed_state & 0xF) in (1, 2, 3, 4, 8)
    row.update(supported=module["kind"] != "unsupported", state=f"0x{observed_state:02X}" if known else None,
               al_status=module.get("al_status") if known else None,
               state_freshness="discovery" if known else "unknown")
    return row


def _flags(row, layout):
    result = {}
    for sub, (name, width) in layout.items():
        mask = (1 << width) - 1
        shift = sub - 1
        if (row.present >> shift) & mask == mask:
            value = (row.flags >> shift) & mask
            result[name] = bool(value) if width == 1 else value
    return result


def _typed_image(row, channel, valid):
    kind = "counter" if row.kind == SampleTypedKind.COUNTER else "temperature"
    if channel["kind"] != kind:
        raise ContractError("typed_sample_catalog_mismatch")
    # An acknowledged exchange can still fail while decoding its input image.
    flags = _flags(row, _COUNTER_FLAGS if kind == "counter" else _AI_FLAGS) if valid else None
    if kind == "counter" and flags is not None:
        for level in ("input_a", "input_b"):
            flags.setdefault(level, None)
    identity = dict(channel, channel_id=channel["id"])
    image = dict(identity, kind=kind, width=row.width or channel.get("bit_width"), raw=row.raw if valid else None,
                 raw_bits=row.raw_bits if valid else None, value=row.value if valid and row.valid else None,
                 valid=valid and row.valid, flags=flags)
    if kind == "temperature":
        image["resolution"] = row.resolution or None
    if row.period_ns is not None:
        image["period_ns"] = row.period_ns if valid else None
    if row.frequency_hz is not None:
        image["frequency_hz"] = row.frequency_hz if valid else None
    return image


def sample_view(sample, catalog, profiles, session):
    identity = sample.identity.as_dict()
    ai_count, ao_count, typed_count = (len(catalog[k]) for k in ("ai", "ao", "typed"))
    if (ai_count, ao_count, typed_count) != (len(sample.ai), len(sample.ao), len(sample.typed)):
        raise ContractError("sample_catalog_count_mismatch")

    def cycle(seq):
        return dict(identity, cycle_seq=seq) if seq is not None else None

    receipt = sample.output.name.lower()
    safety_state = sample.safety.name.lower()
    known = sample.output == SampleReceipt.ACKNOWLEDGED
    valid_frame = (sample.error == SampleError.NONE and sample.wkc is not None and sample.wkc == sample.expected_wkc)
    ordinary = dict(requested=[row.requested for row in sample.ao], attempt_cycle=identity,
                    last_ack=[row.last_ack_target for row in sample.ao] if sample.last_ack_seq is not None else None,
                    last_ack_cycle=cycle(sample.last_ack_seq), state=receipt,
                    safety_requested=None, safety_cycle=None, safety_state="not_requested")
    safety_target = [row.safety_target for row in sample.ao] if sample.safety_cycle_seq is not None else None
    safety_cycle = cycle(sample.safety_cycle_seq)
    exchange = dict(ordinary, safety_requested=safety_target, safety_cycle=safety_cycle, safety_state=safety_state)
    safety = None
    if sample.safety_attempted:
        exchange.update(requested=safety_target, state=safety_state)
        if sample.safety == SampleReceipt.ACKNOWLEDGED:
            exchange.update(last_ack=safety_target, last_ack_cycle=safety_cycle)
        safety = dict(cycle=safety_cycle, requested=safety_target, state=safety_state,
                      send_ns=sample.safety_send_ns or None, return_ns=sample.safety_receive_ns or None,
                      occurred_ns=sample.safety_receive_ns or sample.safety_send_ns or None, wkc=sample.safety_wkc,
                      expected_wkc=sample.expected_wkc)
    output = exchange
    if sample.connection != SampleConnection.OPERATIONAL:
        output = dict(exchange, state="unknown")
        if sample.safety_attempted:
            output.update(safety_requested=None, safety_cycle=None, safety_state="not_requested")
    ai_flags = []
    for row in sample.ai:
        flags = _flags(row, _AI_FLAGS)
        if row.status is not None:
            flags["status"] = row.status
        ai_flags.append(flags if valid_frame else None)
    typed = [_typed_image(row, channel, valid_frame) for row, channel in zip(sample.typed, catalog["typed"])]
    ao_values = [row.confirmed if known and valid_frame else None for row in sample.ao]
    ao_engineering = [engineering_value(value, profiles.get(channel["id"], {}))
                      for value, channel in zip(ao_values, catalog["ao"])]
    send, receive = sample.send_ns or None, sample.receive_ns or None
    return dict(**identity, seq=sample.cycle_seq, scheduled_seq=sample.scheduled_seq, missed_slots=sample.missed_slots,
                session=session, mode="LIVE", period_ms=sample.period_ns / 1e6, time_ns=send or sample.finished_ns,
                planned_ns=sample.planned_ns, send_ns=send, return_ns=receive, host_send_ns=send, host_return_ns=receive,
                occurred_ns=receive or sample.finished_ns, finished_ns=sample.finished_ns, published_ns=sample.published_ns,
                native_published_ns=sample.published_ns, dc_time_ns=sample.dc_time_ns,
                interval_ms=sample.interval_ns / 1e6 if sample.interval_ns else None,
                roundtrip_ms=(receive - send) / 1e6 if send is not None and receive is not None else None,
                parsing_ns=sample.parsing_ns, management_ns=sample.management_ns, command_ns=sample.command_ns,
                raw=[row.raw if valid_frame else None for row in sample.ai], flags=ai_flags,
                valid=[valid_frame and row.valid for row in sample.ai],
                ai=[row.voltage if valid_frame and row.valid else None for row in sample.ai],
                engineering=[row.engineering if valid_frame and row.valid else None for row in sample.ai],
                ao=ao_values, ao_valid=known and valid_frame, ao_engineering=ao_engineering, typed=typed,
                output_confirmation=output, ordinary_output_confirmation=ordinary,
                last_exchange_confirmation=exchange, safety_receipt=safety, wkc=sample.wkc, expected_wkc=sample.expected_wkc,
                connection=_CONNECTION[sample.connection], health=_HEALTH[sample.health],
                cycle_outcome=_CYCLE_OUTCOME[sample.error], error=sample.error.name.lower() if sample.error else None)


@dataclass
class _ScopeState:
    config: dict
    status: dict
    sample_config: dict
    config_status_order: tuple | None = None
    seen_online: bool = False
    review: dict | None = None
    review_devices: list = field(default_factory=list)
    confirmed_review: bool = False
    management: NativeManagementCache | None = None
    buffered_management: deque = field(default_factory=lambda: deque(maxlen=128))
    management_drops: int = 0
    management_errors: int = 0
    unreadable_management: OrderedDict = field(default_factory=OrderedDict)
    typed: list = field(default_factory=list)
    readback_failures: set = field(default_factory=set)
    parameter_drift: set = field(default_factory=set)

    @property
    def channels(self):
        return self.sample_config["topology"]["channels"]


class NativeServiceView:
    """Catalogues and decoded views are scoped to the exact incarnation of the ring."""

    def __init__(self, run_id, config):
        self.lock = RLock()
        self.run_id = run_id
        self.bus_id = config["id"]
        self.config = deepcopy(config)
        self.scopes = OrderedDict()
        self.buffered_alerts = deque(maxlen=128)
        self.current_scope = (run_id, self.bus_id, run_id)
        self._ensure_scope(self.current_scope)

    def _ensure_scope(self, scope):
        if scope[:2] != (self.run_id, self.bus_id):
            raise ContractError("service_view_scope_mismatch")
        state = self.scopes.get(scope)
        if state is None:
            previous = self.scopes.get(self.current_scope)
            base = dict(zip(_IDENTITY, scope))
            topology = self.config["topology"]
            hardware = self.config["hardware"]
            base.update(mode="LIVE", connection="DISCONNECTED", health="NORMAL", ready=False,
                        control_mode="WEB", armed=False, bus_name=self.config["name"],
                        period_ms=hardware["period_ms"], interface=hardware["interface"],
                        session=previous.status["session"] if previous else 0, topology=topology,
                        channels=topology["channels"], expected_wkc=None, wkc=None, source_drops=0,
                        output_confirmation=dict(state="unknown"), reason="", zero="输出状态无法确认")
            self.scopes[scope] = state = _ScopeState(self.config, base, self.config)
            if len(self.scopes) > _MAX_SCOPES:
                self.scopes.popitem(last=False)
        return state

    def before_hello_ack(self, hello):
        scope = scope_of(hello)
        with self.lock:
            self._ensure_scope(scope)
            self.current_scope = scope

    def expected_counts(self):
        with self.lock:
            return {scope: tuple(len(row.channels[k]) for k in ("ai", "ao", "typed"))
                    for scope, row in self.scopes.items()}

    def update_config(self, config, *, scope=None, confirmed_review=False):
        if config["id"] != self.bus_id:
            raise ContractError("service_view_config_bus_mismatch")
        with self.lock:
            state = self._ensure_scope(scope or self.current_scope)
            self.config = state.config = deepcopy(config)
            state.confirmed_review |= confirmed_review
            same_layout = state.sample_config["topology"] == state.config["topology"]
            if same_layout or not state.seen_online:
                state.sample_config = state.config
            if state.management is not None and same_layout:
                state.management.update_config(state.config)

    def verify_review(self, scope, fingerprint, config):
        with self.lock:
            entry = self.scopes.get(scope)
            review = entry.review if entry else None
            if not review or fingerprint != review["fingerprint"]:
                raise ValueError("扫描结果已经变化，请重新核对")
            checked = confirm(review)
            if (config["id"] != self.bus_id or config["hardware"]["interface"] != entry.status["interface"] or
                    any(config["topology"].get(key) != value for key, value in checked.items())):
                raise ValueError("待保存拓扑或网卡与本次发现结果不一致")

    def adopt_status(self, status, *, config=None, confirmed_review=False):
        scope = scope_of(status)
        with self.lock:
            entry = self.scopes.get(scope)
            if entry is None:
                raise ContractError("status_before_hello")
            capture = status_order(status)
            config_capture = entry.config_status_order
            if (config is not None and scope == self.current_scope
                    and (config_capture is None or capture > config_capture or capture == config_capture and not capture[1])):
                # 后到的配置回执仍需更新校准。普通状态事件不携带所应用的配置。
                self.update_config(config, scope=scope, confirmed_review=confirmed_review)
                entry.config_status_order = capture
            previous = status_order(entry.status)
            if capture < previous or capture == previous and capture[1]:
                return self._discovery_status(entry, dict(status, typed=entry.typed), status, remember=False)
            # The C++ status event supplies the physical descriptions. Only REVIEW gets an unconfirmed catalogue.
            result = dict(entry.status, **status)
            self._discovery_status(entry, result, status)
            if not result.get("topology"):
                topology = entry.config["topology"]
                result.update(topology=topology, channels=topology["channels"], fingerprint=topology["fingerprint"])
            if status["connection"] == "OP" and entry.management is None:
                if len(status.get("devices", ())) != len(entry.config["topology"]["modules"]):
                    raise ContractError("connected_device_catalog_mismatch")
                entry.management = NativeManagementCache(entry.config, status, run_id=scope[0], connection_epoch=scope[2])
                entry.status = result
                for buffered in entry.buffered_management:
                    for alert in self._apply_management(entry, buffered):
                        if len(self.buffered_alerts) == self.buffered_alerts.maxlen:
                            entry.management_drops += 1
                        self.buffered_alerts.append(alert)
                entry.buffered_management.clear()
            if status["connection"] == "OP":
                entry.seen_online = True
            if result.get("parameter_readback") is None:
                result["parameter_readback"] = dict(connected=False, fields={}, values={}, time_ns=None)
            entry.status = result
            reads = (status.get("parameter_readback") or {}).get("substitute_reads")
            if status["connection"] == "OP" and reads:
                if not isinstance(reads, dict):
                    raise ContractError("invalid_substitute_reads")
                for row in entry.management.apply_substitute_reads(reads):
                    if row["path"] in entry.readback_failures or row["path"] in entry.parameter_drift:
                        # 回读发生在普通交换之间，不能把快照周期冒充发生周期。
                        event = dict(zip(_IDENTITY, scope), name="management", event_version=EVENT_VERSION,
                                     event_seq=status.get("event_seq"), cycle_seq=None, occurred_ns=row["time_ns"])
                        for alert in self._parameter_events(entry, event, row):
                            if len(self.buffered_alerts) == self.buffered_alerts.maxlen:
                                entry.management_drops += 1
                            self.buffered_alerts.append(alert)
            return self._status_for(entry)

    def _discovery_status(self, entry, result, status, *, remember=True):
        descriptors = status.get("discovery", [])
        result.update(discovery=None, discovery_descriptors=descriptors)
        if status["connection"] != "REVIEW":
            return result
        review, devices = entry.review, entry.review_devices
        if review is None and descriptors:
            review = from_descriptors(descriptors, self.bus_id, entry.config["topology"])
            devices = [_discovery_device(row) for row in review["modules"]]
            if remember:
                entry.review, entry.review_devices = review, devices
        if review is not None:
            if not entry.confirmed_review:
                result.update(topology=review, channels=review["channels"], fingerprint=review["fingerprint"])
            topology = result.get("topology") or review
            result.update(devices=devices,
                          discovery=dict(topology, devices=devices, can_confirm=not review["issues"],
                                         review_reason=result.get("reason")))
        return result

    def management_event(self, event):
        with self.lock:
            state = self.scopes.get(scope_of(event))
            if state is None:
                return []
            if state.management is not None:
                return self._apply_management(state, event)
            if len(state.buffered_management) == state.buffered_management.maxlen:
                state.management_drops += 1
            state.buffered_management.append(event)
            return []

    def take_buffered_alerts(self):
        with self.lock:
            alerts = list(self.buffered_alerts)
            self.buffered_alerts.clear()
            return alerts

    def _apply_management(self, state, event):
        try:
            row = state.management.apply_event(event)
        except (ContractError, KeyError, TypeError, ValueError) as exc:
            # Management fields may change independently of the PDO topology. Preserve the
            # unreadable evidence as a diagnostic and keep regular PDO and protection running.
            state.management_errors += 1
            details = event.get("details")
            details = details if isinstance(details, dict) else {}
            category = str(details.get("category", ""))
            path = str(details.get("path", ""))
            code = exc.code if isinstance(exc, ContractError) else "invalid_management_event"
            fingerprint = category, path, code
            if fingerprint in state.unreadable_management:
                return []
            state.unreadable_management[fingerprint] = None
            if len(state.unreadable_management) > 128:
                state.unreadable_management.popitem(last=False)
            details = dict(category="runtime", severity="warning", message="单项设备诊断无法解码",
                           management_category=category, path=path, decode_error=code)
            return [diagnostic_event(dict(event, details=details))]
        return self._parameter_events(state, event, row)

    @staticmethod
    def _parameter_events(state, event, row):
        if row is None or row.get("category") != "parameter" or row["status"] not in ("ok", "error"):
            return []
        path = row["path"]
        parts = path.split("/")
        if path.endswith("/sync"):
            expected = state.config["hardware"]["sync"]
        elif parts[0] in ("modules", "faults"):
            expected = get_value(state.config, parts)
        else:
            return []
        expected = expected_parameter(state.config, state.status, parts, expected)

        def notify(message, severity):
            details = dict(category="alarm", message=message, severity=severity, parameter=row, expected=expected)
            return diagnostic_event(dict(event, details=details))

        if row["status"] == "error":
            if path in state.readback_failures:
                return []
            state.readback_failures.add(path)
            return [notify("设备参数读取失败", "warning")]
        evidence = []
        if path in state.readback_failures:
            state.readback_failures.remove(path)
            evidence.append(notify("设备参数读取已恢复", "info"))
        mismatch = expected not in (None, "current") and row["value"] != expected
        if mismatch and path not in state.parameter_drift:
            state.parameter_drift.add(path)
            evidence.append(notify("设备参数回读与配置不一致", "warning"))
        elif not mismatch and path in state.parameter_drift:
            state.parameter_drift.remove(path)
            evidence.append(notify("设备参数回读已恢复", "info"))
        return evidence

    @staticmethod
    def _status_for(entry):
        state = dict(entry.status)
        if entry.management is not None:
            state.update(entry.management.snapshot(connected=state["connection"] == "OP"))
            bus_policies = entry.config["faults"]["policies"]["bus"]
            if bus_policies:
                state["parameter_readback"]["effective_policies"] = {
                    ident: expected_parameter(entry.config, state, ["faults", "policies", "bus", ident], policy)
                    for ident, policy in bus_policies.items()
                }
        state.setdefault("diagnostic", {})
        state["typed"] = entry.typed
        state["management_event_drops"] = entry.management_drops
        state["management_decode_errors"] = entry.management_errors
        return state

    def status(self, scope=None):
        with self.lock:
            return self._status_for(self.scopes[scope or self.current_scope])

    def terminal_cycle(self, scope):
        with self.lock:
            status = self.scopes[scope].status
            if status["connection"] in ("FAULT", "DISCONNECTED"):
                return status.get("cycle_seq") or 0
        return 0

    def samples(self, native_samples, *, with_profiles=False):
        if not native_samples:
            return ([], {}) if with_profiles else []
        scope = native_samples[0].scope
        if any(sample.scope != scope for sample in native_samples):
            raise ContractError("mixed_ring_scope")
        with self.lock:
            state = self.scopes[scope]
            state.seen_online = True
            catalog, profiles = state.channels, state.sample_config["channels"]
            session = state.status["session"]
            if state.status["connection"] not in ("OP", "FAULT") and not state.status.get("cycle_seq"):
                session += 1  # The first sample can precede the first 50 ms status event.
        rows = [sample_view(sample, catalog, profiles, session) for sample in native_samples]
        with self.lock:
            state.typed = rows[-1]["typed"]
        # apply_settings replaces the document, never edits this snapshot in place.
        return (rows, profiles) if with_profiles else rows

    def source_status(self, scope, latest=None, *, previous=None):
        with self.lock:
            if previous is not None and scope != self.current_scope:
                return None
            entry = self.scopes[scope]
            status = entry.status
            capture = status_order(status)
            # 同周期快照可晚于环样本捕获，例如两次 PDO 间完成清零或授权变化。
            newer_pdo = (latest and status["connection"] == "OP" and scope_of(latest) == scope
                         and latest["session"] == status["session"] and latest["cycle_seq"] > (status.get("cycle_seq") or 0))
            if (previous is not None and previous.get("_source_status_order") == capture
                    and (not newer_pdo or latest["cycle_seq"] <= (previous.get("cycle_seq") or 0))):
                return previous
            result = {key: status.get(key) for key in _SOURCE_KEYS}
        result["_source_status_order"] = capture
        if newer_pdo:
            for key in ("health", "cycle_seq", "scheduled_seq", "missed_slots", "output_confirmation", "expected_wkc", "wkc", "session"):
                result[key] = latest[key]
            result.update(ordinary_output_confirmation=latest["ordinary_output_confirmation"],
                          last_exchange_confirmation=latest["last_exchange_confirmation"])
            if latest["safety_receipt"] is not None:
                result["safety_receipt"] = latest["safety_receipt"]
            if latest["health"] == "FAULT":
                result.update(connection="FAULT", ready=False)
            elif result["connection"] == "OP":
                result["ready"] = bool(result["ready"] and latest["health"] == "NORMAL")
            if latest["ao_valid"]:
                result["ao"] = latest["ao"]
        return result


def diagnostic_event(event):
    details = dict(event["details"])
    message = details.pop("message", event["name"])
    category = details.pop("category", "runtime")
    severity = details.pop("severity", "info")
    details.update({key: event[key] for key in (*_IDENTITY, "event_version", "event_seq", "cycle_seq", "occurred_ns")})
    if isinstance(details.get("timing"), dict):
        details["timing"] = {key: value or None if key in ("send_ns", "return_ns") else value
                             for key, value in details["timing"].items()}
    return dict(kind="diagnostic", category=category, severity=severity, message=message,
                details=details, published_ns=None)
