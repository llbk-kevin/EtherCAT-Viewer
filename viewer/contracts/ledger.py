"""每个连接代次一份、由通信执行线程独占的有限命令账本。"""
from collections import OrderedDict
from dataclasses import dataclass
import json

from .protocol import Command, ContractError, identifier, integer, json_bytes


@dataclass(frozen=True, slots=True)
class Admission:
    created: bool
    state: str
    result: dict | None


@dataclass(slots=True)
class _Record:
    fingerprint: bytes
    generation: int
    state: str = "pending"
    result: bytes | None = None

    def snapshot(self, created=False):
        return Admission(created, self.state, json.loads(self.result) if self.result is not None else None)


class BoundedCommandLedger:
    """按顺序准入，查询及已受理命令的重试可乱序。结果淘汰后只保留高水位。"""
    def __init__(self, run_id, bus_id, connection_epoch, capacity=256):
        self.scope = tuple(identifier(s) for s in (run_id, bus_id, connection_epoch))
        self.capacity = integer(capacity, 1, 65536)
        self.high_water = 0
        self._records = OrderedDict()

    def _fingerprint(self, command):
        if type(command) is not Command:
            raise ContractError("invalid_command")
        if (command.run_id, command.bus_id, command.connection_epoch) != self.scope:
            raise ContractError("stale_epoch")
        return command.fingerprint

    def _get(self, ident):
        integer(ident, 1)
        record = self._records.get(ident)
        if record is None:
            raise ContractError("expired_id" if ident <= self.high_water else "unknown_id")
        return record

    def lookup(self, command_id):
        return self._get(command_id).snapshot()

    @staticmethod
    def _check_live(command, now_ns, write_generation):
        integer(now_ns)
        integer(write_generation, 1)
        if command.write_generation != write_generation:
            raise ContractError("stale_generation")
        if now_ns >= command.deadline_ns:
            raise ContractError("deadline_expired")

    def admit(self, command, *, now_ns, write_generation):
        fingerprint = self._fingerprint(command)
        ident = command.command_id
        if ident in self._records:
            record = self._records[ident]
            if record.fingerprint != fingerprint:
                raise ContractError("id_conflict")
            return record.snapshot()
        if ident <= self.high_water:
            raise ContractError("expired_id")
        try:
            self._check_live(command, now_ns, write_generation)
        except ContractError as exc:
            if exc.code in ("deadline_expired", "stale_generation"):
                self.high_water = ident
            raise
        if len(self._records) == self.capacity:
            oldest_final = next((key for key, row in self._records.items() if row.state == "final"), None)
            if oldest_final is None:
                raise ContractError("ledger_full")
            del self._records[oldest_final]
        record = self._records[ident] = _Record(fingerprint, command.write_generation)
        self.high_water = ident
        return record.snapshot(created=True)

    def start(self, command, *, now_ns, write_generation):
        fingerprint = self._fingerprint(command)
        record = self._get(command.command_id)
        if record.fingerprint != fingerprint:
            raise ContractError("id_conflict")
        if record.state != "pending":
            return False
        try:
            self._check_live(command, now_ns, write_generation)
        except ContractError as exc:
            if exc.code not in ("deadline_expired", "stale_generation"):
                raise
            record.result = json_bytes(dict(outcome="rejected", reason=exc.code))
            record.state = "final"
            return False
        record.state = "started"
        return True

    def complete(self, command_id, result):
        record = self._get(command_id)
        if record.state != "started":
            raise ContractError("not_executing")
        record.result = json_bytes(result)
        record.state = "final"
        return record.snapshot()

    def revoke(self, write_generation):
        """传入新的有效代次。已开始执行的动作保留未知结果。"""
        integer(write_generation, 1)
        for record in self._records.values():
            if record.generation != write_generation and record.state != "final":
                outcome = "unknown" if record.state == "started" else "rejected"
                record.result = json_bytes(dict(outcome=outcome, reason="stale_generation"))
                record.state = "final"
