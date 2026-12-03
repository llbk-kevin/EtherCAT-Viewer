"""本机控制管道的版本、不可变命令和严格帧边界。"""
from dataclasses import dataclass
from enum import IntEnum
import hashlib
import json
import math
import struct


PROTOCOL_VERSION = 1
EVENT_VERSION = 1
RING_LAYOUT_VERSION = 1
MAX_PAYLOAD = 4 * 1024 * 1024
UINT64_MAX = (1 << 64) - 1
FRAME_HEADER = struct.Struct("<4sHHI")
FRAME_MAGIC = b"ECVP"


class ContractError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def integer(value, low=0, high=UINT64_MAX):
    if type(value) is not int or not low <= value <= high:
        raise ContractError("invalid_integer")
    return value


def identifier(value):
    if (type(value) is not str or not value or len(value) > 128 or not value.isprintable()
            or value != value.strip()):
        raise ContractError("invalid_identifier")
    return value


def checked_json(value, depth=0, remaining=MAX_PAYLOAD):
    """按 JSON 最少需用的字节扣减预算，避免先遍历或序列化任意大的对象图。"""
    if depth > 16:
        raise ContractError("json_too_deep")
    if remaining < 1:
        raise ContractError("payload_too_large")
    if value is None or type(value) is bool:
        return remaining - 1
    if type(value) is int:
        integer(value, -(1 << 63), UINT64_MAX)
        return remaining - 1
    elif type(value) is float:
        if not math.isfinite(value):
            raise ContractError("invalid_number")
        return remaining - 1
    elif type(value) is str:
        if len(value) > 65536:
            raise ContractError("string_too_long")
        remaining -= len(value) + 2
    elif type(value) is list:
        if len(value) > 65536:
            raise ContractError("array_too_long")
        remaining -= 2 + max(0, len(value) - 1)
        for item in value:
            remaining = checked_json(item, depth + 1, remaining)
    elif type(value) is dict:
        if len(value) > 4096:
            raise ContractError("object_too_large")
        remaining -= 2 + max(0, len(value) - 1)
        for key, item in value.items():
            identifier(key)
            remaining = checked_json(item, depth + 1, remaining - len(key) - 3)
    else:
        raise ContractError("invalid_json_type")
    if remaining < 0:
        raise ContractError("payload_too_large")
    return remaining


def json_bytes(obj):
    if type(obj) is not dict:
        raise ContractError("object_required")
    checked_json(obj)
    try:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
                          allow_nan=False).encode("utf-8")
    except UnicodeError as exc:
        raise ContractError("invalid_utf8") from exc
    if len(data) > MAX_PAYLOAD:
        raise ContractError("payload_too_large")
    return data


def _pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ContractError("duplicate_field")
    return result


def _parse(data):
    try:
        obj = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs)
    except ContractError:
        raise
    except (ValueError, RecursionError) as exc:
        raise ContractError("invalid_json") from exc
    # Re-encoding also rejects unpaired UTF-16 surrogate escapes.
    json_bytes(obj)
    return obj


@dataclass(frozen=True, slots=True, init=False)
class Command:
    run_id: str
    bus_id: str
    connection_epoch: str
    command_id: int
    write_generation: int
    deadline_ns: int
    action: str
    _args: bytes
    fingerprint: bytes

    def __init__(self, run_id, bus_id, connection_epoch, command_id, write_generation,
                 deadline_ns, action, args):
        for name, value in (("run_id", run_id), ("bus_id", bus_id),
                            ("connection_epoch", connection_epoch), ("action", action)):
            object.__setattr__(self, name, identifier(value))
        for name, value in (("command_id", command_id), ("write_generation", write_generation),
                            ("deadline_ns", deadline_ns)):
            object.__setattr__(self, name, integer(value, 1))
        raw_args = json_bytes(args)
        object.__setattr__(self, "_args", raw_args)
        header = json_bytes(dict(run_id=run_id, bus_id=bus_id, connection_epoch=connection_epoch,
                                 command_id=command_id, write_generation=write_generation,
                                 deadline_ns=deadline_ns, action=action))
        digest = hashlib.sha256(header)
        digest.update(b"\0")
        digest.update(raw_args)
        object.__setattr__(self, "fingerprint", digest.digest())

    @property
    def args(self):
        return json.loads(self._args)

    def as_dict(self):
        return dict(run_id=self.run_id, bus_id=self.bus_id, connection_epoch=self.connection_epoch,
                    command_id=self.command_id, write_generation=self.write_generation,
                    deadline_ns=self.deadline_ns, action=self.action, args=self.args)


class FrameKind(IntEnum):
    HELLO = 1
    COMMAND = 2
    RESULT = 3
    QUERY = 4
    EVENT = 5


def _fields(payload, names):
    if type(payload) is not dict or set(payload) != set(names.split()):
        raise ContractError("invalid_fields")


def _validate(kind, p):
    scope = "run_id bus_id connection_epoch"
    if kind == FrameKind.HELLO:
        _fields(p, scope + " protocol_version event_version ring_layout_version capacity slot_bytes first_cycle_seq clock_hz")
        for key, version in (("protocol_version", PROTOCOL_VERSION), ("event_version", EVENT_VERSION),
                             ("ring_layout_version", RING_LAYOUT_VERSION)):
            if integer(p[key]) != version:
                raise ContractError("version_mismatch")
        from .ring import RingLayout
        RingLayout(p["run_id"], p["bus_id"], p["connection_epoch"], p["capacity"], p["slot_bytes"], p["first_cycle_seq"])
        integer(p["clock_hz"], 1)
    elif kind == FrameKind.COMMAND:
        _fields(p, scope + " command_id write_generation deadline_ns action args")
        Command(**p)
    elif kind == FrameKind.QUERY:
        _fields(p, scope + " command_id")
        integer(p["command_id"], 1)
    elif kind == FrameKind.RESULT:
        _fields(p, scope + " command_id state result")
        integer(p["command_id"], 1)
        if p["state"] not in ("pending", "started", "final"):
            raise ContractError("invalid_state")
        if p["state"] == "final":
            json_bytes(p["result"])
        elif p["result"] is not None:
            raise ContractError("unexpected_result")
    elif kind == FrameKind.EVENT:
        _fields(p, scope + " event_version event_seq cycle_seq occurred_ns name details")
        if integer(p["event_version"]) != EVENT_VERSION:
            raise ContractError("version_mismatch")
        integer(p["event_seq"], 1)
        if p["cycle_seq"] is not None:
            integer(p["cycle_seq"], 1)
        integer(p["occurred_ns"])
        identifier(p["name"])
        json_bytes(p["details"])
    for field in scope.split():
        identifier(p[field])


def _kind(value):
    if type(value) not in (int, FrameKind):
        raise ContractError("invalid_frame_kind")
    try:
        return FrameKind(value)
    except ValueError as exc:
        raise ContractError("invalid_frame_kind") from exc


def encode_frame(kind, payload):
    kind = _kind(kind)
    _validate(kind, payload)
    data = json_bytes(payload)
    return FRAME_HEADER.pack(FRAME_MAGIC, PROTOCOL_VERSION, kind, len(data)) + data


def frame_body_length(header):
    """管道接收者先读定长头；检查通过后才为正文分配缓冲。"""
    if type(header) is not bytes or len(header) != FRAME_HEADER.size:
        raise ContractError("invalid_frame_header")
    magic, version, kind, size = FRAME_HEADER.unpack(header)
    if magic != FRAME_MAGIC or version != PROTOCOL_VERSION:
        raise ContractError("version_mismatch")
    _kind(kind)
    return integer(size, 2, MAX_PAYLOAD)


def decode_frame(frame):
    if type(frame) is not bytes:
        raise ContractError("invalid_frame")
    header = frame[:FRAME_HEADER.size]
    size = frame_body_length(header)
    if len(frame) != FRAME_HEADER.size + size:
        raise ContractError("invalid_frame_length")
    kind = FrameKind(FRAME_HEADER.unpack(header)[2])
    payload = _parse(frame[FRAME_HEADER.size:])
    _validate(kind, payload)
    return kind, payload
