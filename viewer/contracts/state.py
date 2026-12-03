"""通信循环和消费端共用的周期、输出确认及恢复语义。"""
from collections import Counter, deque
from dataclasses import dataclass, replace
from sys import float_info

from .protocol import ContractError, identifier, integer


def status_order(status):
    """Order within one scope: session, revision presence, revision or event, PDO cycle."""
    session = status.get("session") or 0
    revision = status.get("status_revision")
    cycle = status.get("cycle_seq") or 0
    if type(revision) is int and revision > 0:
        return session, 1, revision, cycle
    return session, 0, status.get("event_seq") or 0, cycle


@dataclass(frozen=True, slots=True)
class CycleIdentity:
    run_id: str
    bus_id: str
    connection_epoch: str
    cycle_seq: int

    def __post_init__(self):
        for value in (self.run_id, self.bus_id, self.connection_epoch):
            identifier(value)
        integer(self.cycle_seq, 1)

    @property
    def scope(self):
        return self.run_id, self.bus_id, self.connection_epoch

    def as_dict(self):
        return dict(run_id=self.run_id, bus_id=self.bus_id,
                    connection_epoch=self.connection_epoch, cycle_seq=self.cycle_seq)


def _voltage(value):
    if type(value) not in (int, float) or not -float_info.max <= value <= float_info.max:
        raise ContractError("invalid_target")
    return float(value)


def _target(value):
    if type(value) in (list, tuple):
        if len(value) > 65536:
            raise ContractError("invalid_target")
        # Python 参考循环可传入会在下一周期修改的 list。
        return tuple(_voltage(item) for item in value)
    return _voltage(value)


@dataclass(frozen=True, slots=True)
class OutputConfirmation:
    """单路或一次 PDO 中的通道向量。新连接新建此对象；安全动作回执持续保留。"""
    requested: float | tuple | None = None
    attempt_cycle: CycleIdentity | None = None
    last_ack: float | tuple | None = None
    last_ack_cycle: CycleIdentity | None = None
    state: str = "unknown"
    safety_requested: float | tuple | None = None
    safety_cycle: CycleIdentity | None = None
    safety_state: str = "not_requested"

    def __post_init__(self):
        if self.state not in ("pending", "acknowledged", "unknown"):
            raise ContractError("invalid_state")
        if self.safety_state not in ("not_requested", "pending", "acknowledged", "unknown"):
            raise ContractError("invalid_state")
        for field, cycle in (("requested", self.attempt_cycle), ("last_ack", self.last_ack_cycle),
                             ("safety_requested", self.safety_cycle)):
            value = getattr(self, field)
            if (value is None) != (cycle is None):
                raise ContractError("missing_cycle_or_target")
            if cycle is not None:
                if type(cycle) is not CycleIdentity or self.attempt_cycle is None:
                    raise ContractError("invalid_cycle")
                if cycle.scope != self.attempt_cycle.scope or cycle.cycle_seq > self.attempt_cycle.cycle_seq:
                    raise ContractError("stale_cycle")
                object.__setattr__(self, field, _target(value))
        if self.attempt_cycle is None and self.state != "unknown":
            raise ContractError("invalid_state")
        if self.state == "acknowledged" and (self.attempt_cycle != self.last_ack_cycle or self.last_ack != self.requested):
            raise ContractError("invalid_ack")
        if (self.safety_state == "not_requested") != (self.safety_cycle is None):
            raise ContractError("invalid_safety_receipt")
        if self.safety_state == "pending" and (
                self.safety_cycle != self.attempt_cycle or self.state != "pending"
                or self.safety_requested != self.requested):
            raise ContractError("invalid_safety_receipt")
        if self.safety_state == "acknowledged" and self.safety_cycle == self.attempt_cycle and (
                self.state != "acknowledged" or self.safety_requested != self.last_ack):
            raise ContractError("invalid_safety_receipt")

    def request(self, target, cycle, *, safety=False):
        target = _target(target)
        if type(cycle) is not CycleIdentity or type(safety) is not bool:
            raise ContractError("invalid_request")
        if self.state == "pending":
            raise ContractError("previous_attempt_pending")
        if self.attempt_cycle is not None:
            if (type(self.requested) is not type(target)
                    or type(target) is tuple and len(target) != len(self.requested)):
                raise ContractError("output_layout_changed")
            safety_followup = safety and cycle == self.attempt_cycle and self.safety_cycle != cycle
            if (cycle.scope != self.attempt_cycle.scope
                    or (cycle.cycle_seq <= self.attempt_cycle.cycle_seq and not safety_followup)):
                raise ContractError("stale_cycle")
        update = dict(safety_requested=target, safety_cycle=cycle, safety_state="pending") if safety else {}
        return replace(self, requested=target, attempt_cycle=cycle, state="pending", **update)

    def observe(self, cycle, *, acknowledged, safety=False):
        if (type(acknowledged) is not bool or type(safety) is not bool or cycle != self.attempt_cycle
                or self.state != "pending" or safety != (self.safety_state == "pending")):
            raise ContractError("invalid_receipt")
        state = "acknowledged" if acknowledged else "unknown"
        update = dict(last_ack=self.requested, last_ack_cycle=cycle) if acknowledged else {}
        if self.safety_cycle == cycle:
            update["safety_state"] = state
        return replace(self, state=state, **update)

    def as_dict(self):
        def cycle(value):
            return value.as_dict() if value is not None else None
        def target(value):
            return list(value) if type(value) is tuple else value
        return dict(requested=target(self.requested), attempt_cycle=cycle(self.attempt_cycle),
                    last_ack=target(self.last_ack), last_ack_cycle=cycle(self.last_ack_cycle), state=self.state,
                    safety_requested=target(self.safety_requested), safety_cycle=cycle(self.safety_cycle),
                    safety_state=self.safety_state)


class RecoveryObservation:
    def __init__(self, min_cycles=100, min_duration_ns=100_000_000, window_size=1000):
        self.min_cycles = integer(min_cycles, 1)
        self.min_duration_ns = integer(min_duration_ns)
        self.window = deque(maxlen=integer(window_size, 1, 65536))
        self.counts = Counter()
        self.consecutive = 0
        self.first_valid_ns = self.last_ns = None
        self.ready = False

    def observe(self, valid, now_ns):
        integer(now_ns)
        if valid is not None and type(valid) is not bool:
            raise ContractError("invalid_validity")
        if self.last_ns is not None and now_ns < self.last_ns:
            raise ContractError("clock_reversed")
        self.last_ns = now_ns
        if len(self.window) == self.window.maxlen:
            self.counts[self.window[0]] -= 1
        self.window.append(valid)
        self.counts[valid] += 1
        if valid is True:
            if self.first_valid_ns is None:
                self.first_valid_ns = now_ns
            self.consecutive += 1
        else:
            self.consecutive, self.first_valid_ns = 0, None
        self.ready = (self.consecutive >= self.min_cycles
                      and now_ns - self.first_valid_ns >= self.min_duration_ns)
        return self.ready

    def stats(self):
        return dict(consecutive=self.consecutive, ready=self.ready,
                    duration_ns=0 if self.first_valid_ns is None else self.last_ns - self.first_valid_ns,
                    window_size=self.window.maxlen, observed=len(self.window),
                    valid=self.counts[True], invalid=self.counts[False], unknown=self.counts[None])
