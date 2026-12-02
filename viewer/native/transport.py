"""固定布局原生采样和 Windows 本机 IPC 客户端。"""

from collections import deque
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
import ctypes
import inspect
import math
import os
import re
import struct
import sys
import threading
import time

from ..contracts import (
    Command, ContractError, CycleIdentity, FRAME_HEADER, FrameKind, RingLayout,
    decode_frame, encode_frame, frame_body_length,
)
from ..contracts.protocol import identifier, integer
from ..contracts.ring import (
    DROP_COUNT_OFFSET, LAST_ATTEMPT_OFFSET, READ_CURSOR_OFFSET, RING_HEADER_BYTES, RING_PREFIX,
    SLOT_HEADER, WRITE_CURSOR_OFFSET,
)


SAMPLE_VERSION = 1
SAMPLE_MAX_BYTES = (1024 * 1024) - SLOT_HEADER.size
SAMPLE_HEADER = struct.Struct("<4sHH4I9QqiiI5B7s8QiI")
SAMPLE_AI = struct.Struct("<iIIHHdd")
SAMPLE_AO = struct.Struct("<dddIIdd")
SAMPLE_TYPED = struct.Struct("<BBHIIIqQqddQd")
_CONTROL_HEADER = struct.Struct("<4sHH")
_CONTROL_BYTES = 64
_CONTROL_EMERGENCY = 8
_CONTROL_LEASE = 16
_CONTROL_STOP = 24
_CONTROL_ACK_EMERGENCY = 32
_CONTROL_WRITE_GENERATION = 40
_CONTROL_RECEIVED_FRAMES = 48
_RETIRED_RING_LIMIT = 2
_POLL_SECONDS = 0.005
_NANOSECONDS = 1_000_000_000


class SampleHealth(IntEnum):
    UNKNOWN = 0
    HEALTHY = 1
    DEGRADED = 2
    FAULT = 3
    RECOVERING = 4


class SampleConnection(IntEnum):
    UNKNOWN = 0
    DISCONNECTED = 1
    CONNECTING = 2
    OPERATIONAL = 3
    STOPPING = 4


class SampleError(IntEnum):
    NONE = 0
    NO_FRAME = 1
    WKC_MISMATCH = 2
    EXCHANGE_ERROR = 3
    LEASE_LOST = 4
    LINK_LOST = 5
    STOPPING = 6
    MANAGEMENT = 7


class SampleReceipt(IntEnum):
    NOT_REQUESTED = 0
    PENDING = 1
    ACKNOWLEDGED = 2
    UNKNOWN = 3


class SampleTypedKind(IntEnum):
    COUNTER = 1
    TEMPERATURE = 2


@dataclass(frozen=True, slots=True)
class NativeAi:
    raw: int
    flags: int
    present: int
    valid: bool
    status: int | None
    voltage: float | None
    engineering: float | None


@dataclass(frozen=True, slots=True)
class NativeAo:
    requested: float
    drive: float
    confirmed: float | None
    last_ack_target: float | None
    safety_target: float | None


@dataclass(frozen=True, slots=True)
class NativeTyped:
    kind: SampleTypedKind
    width: int
    flags: int
    present: int
    valid: bool
    raw: int
    raw_bits: int
    value: int | float | None
    resolution: float
    period_ns: int | None
    frequency_hz: float | None


@dataclass(frozen=True, slots=True)
class NativeSample:
    identity: CycleIdentity
    scheduled_seq: int
    missed_slots: int
    planned_ns: int
    send_ns: int
    receive_ns: int
    finished_ns: int
    published_ns: int
    last_ack_seq: int | None
    dc_time_ns: int | None
    wkc: int | None
    expected_wkc: int
    health: SampleHealth
    connection: SampleConnection
    error: SampleError
    output: SampleReceipt
    safety: SampleReceipt
    safety_cycle_seq: int | None
    period_ns: int
    interval_ns: int
    parsing_ns: int
    management_ns: int
    command_ns: int
    safety_attempted: bool
    safety_send_ns: int
    safety_receive_ns: int
    safety_wkc: int | None
    ai: tuple[NativeAi, ...]
    ao: tuple[NativeAo, ...]
    typed: tuple[NativeTyped, ...]

    @property
    def cycle_seq(self):
        return self.identity.cycle_seq

    @property
    def scope(self):
        return self.identity.scope


def _finite(value):
    if not math.isfinite(value):
        raise ContractError("invalid_sample_number")
    return value


def _decode_ai(data, offset):
    raw, flags, present, status, state, voltage, engineering = SAMPLE_AI.unpack_from(data, offset)
    if state & ~0xF:
        raise ContractError("invalid_sample_ai_state")
    return NativeAi(raw, flags, present, bool(state & 1), status if state & 2 else None,
                    _finite(voltage) if state & 4 else None, _finite(engineering) if state & 8 else None)


def _decode_ao(data, offset):
    requested, drive, confirmed, state, reserved, last_ack_target, safety_target = SAMPLE_AO.unpack_from(data, offset)
    if state & ~3 or reserved:
        raise ContractError("invalid_sample_ao_state")
    return NativeAo(_finite(requested), _finite(drive), _finite(confirmed) if state & 1 else None,
                    _finite(last_ack_target) if state & 1 else None,
                    _finite(safety_target) if state & 2 else None)


def _decode_typed(data, offset):
    (kind_num, width, state, flags, present, reserved, raw, raw_bits, counter, temperature,
     resolution, period, frequency) = SAMPLE_TYPED.unpack_from(data, offset)
    if state & ~7 or reserved or width > 64:
        raise ContractError("invalid_sample_typed_state")
    try:
        kind = SampleTypedKind(kind_num)
    except ValueError as exc:
        raise ContractError("invalid_sample_typed_kind") from exc
    valid = bool(state & 1)
    value = None
    if valid:
        value = counter if kind == SampleTypedKind.COUNTER else _finite(temperature)
    return NativeTyped(kind, width, flags, present, valid, raw, raw_bits, value, _finite(resolution),
                       period if state & 2 else None, _finite(frequency) if state & 4 else None)


def decode_sample(payload: bytes, identity: CycleIdentity, expected_counts=None) -> NativeSample:
    """按协商的作用域和槽序号解码一个周期，保留整型计数和无效值。"""
    if type(payload) is not bytes or not SAMPLE_HEADER.size <= len(payload) <= SAMPLE_MAX_BYTES:
        raise ContractError("invalid_sample_length")
    (magic, version, header_size, total, ai_count, ao_count, typed_count, seq, scheduled, missed,
     planned, send, receive, finished, published, last_ack, dc_time, wkc, expected_wkc, flags,
     health, connection, error, output, safety, reserved, safety_seq, period, interval,
     parsing, management, command, safety_send, safety_receive, safety_wkc,
     safety_reserved) = SAMPLE_HEADER.unpack_from(payload)
    if magic != b"ECVS" or version != SAMPLE_VERSION or header_size != SAMPLE_HEADER.size:
        raise ContractError("invalid_sample_version")
    ao_start = header_size + ai_count * SAMPLE_AI.size
    typed_start = ao_start + ao_count * SAMPLE_AO.size
    end = typed_start + typed_count * SAMPLE_TYPED.size
    if end != total or total != len(payload):
        raise ContractError("invalid_sample_length")
    if expected_counts is not None and (ai_count, ao_count, typed_count) != expected_counts:
        raise ContractError("sample_catalog_mismatch")
    if seq != identity.cycle_seq or last_ack > seq or safety_seq > seq:
        raise ContractError("invalid_sample_sequence")
    if flags & ~0xF or any(reserved) or safety_reserved:
        raise ContractError("invalid_sample_flags")
    if (flags & 4 and not safety_seq) or (flags & 8 and safety_seq != seq):
        raise ContractError("invalid_sample_flags")
    try:
        health = SampleHealth(health)
        connection = SampleConnection(connection)
        error = SampleError(error)
        output, safety = SampleReceipt(output), SampleReceipt(safety)
    except ValueError as exc:
        raise ContractError("invalid_sample_state") from exc
    ai = tuple(_decode_ai(payload, offset) for offset in range(header_size, ao_start, SAMPLE_AI.size))
    ao = tuple(_decode_ao(payload, offset) for offset in range(ao_start, typed_start, SAMPLE_AO.size))
    typed = tuple(_decode_typed(payload, offset) for offset in range(typed_start, end, SAMPLE_TYPED.size))
    return NativeSample(identity, scheduled, missed, planned, send, receive, finished, published,
                        last_ack or None, dc_time if flags & 2 else None, wkc if flags & 1 else None,
                        expected_wkc, health, connection, error, output, safety, safety_seq or None,
                        period, interval, parsing, management, command, bool(flags & 8), safety_send,
                        safety_receive, safety_wkc if flags & 4 else None, ai, ao, typed)


def _deadline(timeout):
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError("timeout must be finite and non-negative")
    return time.monotonic() + timeout


def _milliseconds(deadline):
    return min(0xFFFFFFFE, math.ceil(max(0, deadline - time.monotonic()) * 1000))


class _Overlapped(ctypes.Structure):
    _fields_ = (
        ("internal", ctypes.c_size_t), ("internal_high", ctypes.c_size_t),
        ("offset", wintypes.DWORD), ("offset_high", wintypes.DWORD), ("event", wintypes.HANDLE),
    )


class _WinApi:
    def __init__(self):
        if os.name != "nt" or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("The native transport requires Windows x64")
        kernel = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        dword, boolean, handle = wintypes.DWORD, wintypes.BOOL, wintypes.HANDLE
        pointer, text = ctypes.c_void_p, wintypes.LPCWSTR
        dword_ref, overlapped = ctypes.POINTER(dword), ctypes.POINTER(_Overlapped)
        ctypes_bindings = (
            ("CreateFileW", handle, text, dword, dword, pointer, dword, dword, handle),
            ("CreateEventW", handle, pointer, boolean, boolean, text),
            ("OpenEventW", handle, dword, boolean, text),
            ("WaitForSingleObject", dword, handle, dword),
            ("GetOverlappedResult", boolean, handle, overlapped, dword_ref, boolean),
            ("CancelIoEx", boolean, handle, overlapped),
            ("PeekNamedPipe", boolean, handle, pointer, dword, dword_ref, dword_ref, dword_ref),
            ("ReadFile", boolean, handle, pointer, dword, dword_ref, overlapped),
            ("WriteFile", boolean, handle, pointer, dword, dword_ref, overlapped),
            ("OpenFileMappingW", handle, dword, boolean, text),
            ("MapViewOfFile", pointer, handle, dword, dword, dword, ctypes.c_size_t),
            ("UnmapViewOfFile", boolean, pointer),
            ("CloseHandle", boolean, handle),
        )
        for name, returns, *arguments in ctypes_bindings:
            function = getattr(kernel, name)
            function.restype, function.argtypes = returns, arguments
            setattr(self, name, function)


class _Atomic:
    def __init__(self, path):
        path = Path(path).resolve()
        library = ctypes.CDLL(str(path))
        self.load = library.ecv_load_u64
        self.load.argtypes, self.load.restype = (ctypes.c_void_p,), ctypes.c_uint64
        self.store = library.ecv_store_u64
        self.store.argtypes, self.store.restype = (ctypes.c_void_p, ctypes.c_uint64), None
        self.increment = library.ecv_increment_u64
        self.increment.argtypes, self.increment.restype = (ctypes.c_void_p,), ctypes.c_uint64


def _default_atomic_library():
    root = Path(__file__).resolve().parents[2]
    packaged = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    candidates = (
        packaged / "viewer-atomic.dll",
        packaged / "viewer" / "native" / "viewer-atomic.dll",
        root / "build" / "native" / "Release" / "viewer-atomic.dll",
    )
    return next((path for path in candidates if path.is_file()), candidates[-1])


def _require_handle(handle):
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


class _MappedView:
    def __init__(self, api, atomic, name, size):
        self.api, self.atomic, self.size = api, atomic, size
        # InterlockedCompareExchange64 loads through a read-write mapping.
        handle = _require_handle(api.OpenFileMappingW(0x0002, False, name))
        try:
            self.address = _require_handle(api.MapViewOfFile(handle, 0x0002, 0, 0, size))
        finally:
            api.CloseHandle(handle)

    def close(self):
        if self.address:
            self.api.UnmapViewOfFile(self.address)
            self.address = None

    def read(self, offset, size):
        if offset < 0 or size < 0 or offset + size > self.size:
            raise ContractError("mapping_bounds")
        return ctypes.string_at(self.address + offset, size)

    def _word(self, offset):
        if offset < 0 or offset % 8 or offset + 8 > self.size:
            raise ContractError("atomic_alignment")
        return self.address + offset

    def load(self, offset):
        return self.atomic.load(self._word(offset))

    def store(self, offset, value):
        self.atomic.store(self._word(offset), value)

    def increment(self, offset):
        return self.atomic.increment(self._word(offset))


class _UnstartedWriteTimeout(TimeoutError):
    """The local deadline expired before this write started."""


class _Pipe:
    def __init__(self, api, name, deadline):
        self.api = api
        self._io_lock = threading.Lock()
        self._cancelled = False
        while True:
            handle = api.CreateFileW(name, 0xC0000000, 0, None, 3, 0x40000000, None)
            if handle != ctypes.c_void_p(-1).value:
                self.handle = handle
                break
            error = ctypes.get_last_error()
            if error not in (2, 231):  # Server not created, or it has not yet accepted the client.
                raise ctypes.WinError(error)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Native named pipe did not open")
            time.sleep(min(_POLL_SECONDS, remaining))
        self.read_event = self.write_event = None
        try:
            self.read_event = _require_handle(api.CreateEventW(None, True, False, None))
            self.write_event = _require_handle(api.CreateEventW(None, True, False, None))
        except BaseException:
            self.close()
            raise

    def cancel(self):
        with self._io_lock:
            self._cancelled = True
            if self.handle:
                self.api.CancelIoEx(self.handle, None)

    def close(self):
        for handle in (self.read_event, self.write_event, self.handle):
            if handle:
                self.api.CloseHandle(handle)
        self.read_event = self.write_event = self.handle = None

    def _transfer(self, function, buffer, size, event, deadline, *, writing=False):
        transferred = wintypes.DWORD()
        op = _Overlapped(event=event)
        with self._io_lock:
            if self._cancelled:
                raise BrokenPipeError("Native named pipe was cancelled")
            if writing and time.monotonic() >= deadline:
                raise _UnstartedWriteTimeout("Native named pipe write timed out before sending")
            if function(self.handle, buffer, size, ctypes.byref(transferred), ctypes.byref(op)):
                return transferred.value
            error = ctypes.get_last_error()
        if error != 997:  # ERROR_IO_PENDING
            raise ctypes.WinError(error)
        wait = self.api.WaitForSingleObject(event, _milliseconds(deadline))
        if wait != 0:
            error = ctypes.get_last_error()
            self.api.CancelIoEx(self.handle, ctypes.byref(op))
            completed = self.api.GetOverlappedResult(self.handle, ctypes.byref(op), ctypes.byref(transferred), True)
            if wait != 258:  # WAIT_TIMEOUT
                raise ctypes.WinError(error)
            if not completed:
                raise TimeoutError("Native named pipe I/O timed out")
            return transferred.value
        if not self.api.GetOverlappedResult(self.handle, ctypes.byref(op), ctypes.byref(transferred), False):
            raise ctypes.WinError(ctypes.get_last_error())
        return transferred.value

    def read_available(self, size, deadline):
        available = wintypes.DWORD()
        if not self.api.PeekNamedPipe(self.handle, None, 0, None, ctypes.byref(available), None):
            raise ctypes.WinError(ctypes.get_last_error())
        size = min(size, available.value)
        if not size:
            return b""
        buffer = ctypes.create_string_buffer(size)
        received = self._transfer(self.api.ReadFile, buffer, size, self.read_event, deadline)
        if not received:
            raise BrokenPipeError("Native named pipe was closed")
        return buffer.raw[:received]

    def write(self, data, deadline):
        if time.monotonic() >= deadline:
            raise _UnstartedWriteTimeout("Native named pipe write timed out before sending")
        buffer = ctypes.create_string_buffer(data)
        offset = 0
        while offset < len(data):
            size = min(65536, len(data) - offset)
            try:
                written = self._transfer(self.api.WriteFile, ctypes.byref(buffer, offset), size,
                                         self.write_event, deadline, writing=True)
            except _UnstartedWriteTimeout as exc:
                if offset:
                    raise TimeoutError("Native named pipe write timed out after partially sending a frame") from exc
                raise
            if not written:
                raise BrokenPipeError("Native named pipe was closed")
            offset += written


@dataclass(frozen=True, slots=True)
class RingStats:
    scope: tuple[str, str, str]
    write_cursor: int
    read_cursor: int
    last_attempt_seq: int
    source_drops: int

    @property
    def pending_slots(self):
        return self.write_cursor - self.read_cursor


@dataclass(frozen=True, slots=True)
class RetiredRingDiscard:
    stats: RingStats
    reason: str
    first_cycle_seq: int | None
    last_cycle_seq: int | None


class _ReadRing:
    def __init__(self, api, atomic, base, layout):
        self.layout = layout
        self.scope = layout.run_id, layout.bus_id, layout.connection_epoch
        tag = layout.prefix()[-32:].hex()[:16]
        self.view = _MappedView(api, atomic, f"{base}-ring-{tag}", layout.mapping_bytes)
        try:
            if self.view.read(0, RING_PREFIX.size) != layout.prefix():
                raise ContractError("ring_mismatch")
        except BaseException:
            self.view.close()
            raise
        self.last_seq = layout.first_cycle_seq - 1

    def close(self):
        self.view.close()

    def stats(self):
        read = self.view.load(READ_CURSOR_OFFSET)
        write = self.view.load(WRITE_CURSOR_OFFSET)
        if not 0 <= write - read <= self.layout.capacity:
            raise ContractError("invalid_ring_cursor")
        return RingStats(self.scope, write, read, self.view.load(LAST_ATTEMPT_OFFSET),
                         self.view.load(DROP_COUNT_OFFSET))

    def pending_range(self, stats):
        if not stats.pending_slots:
            return None, None
        first_offset = self._slot_offset(stats.read_cursor)
        last_offset = self._slot_offset(stats.write_cursor - 1)
        first, _, _ = SLOT_HEADER.unpack(self.view.read(first_offset, SLOT_HEADER.size))
        last, _, _ = SLOT_HEADER.unpack(self.view.read(last_offset, SLOT_HEADER.size))
        if not self.last_seq < first <= last <= stats.last_attempt_seq:
            raise ContractError("invalid_slot_header")
        return first, last

    def _slot_offset(self, cursor):
        return RING_HEADER_BYTES + (cursor % self.layout.capacity) * self.layout.slot_bytes

    def take(self, limit, expected_counts):
        read = self.view.load(READ_CURSOR_OFFSET)
        write = self.view.load(WRITE_CURSOR_OFFSET)
        if not 0 <= write - read <= self.layout.capacity:
            raise ContractError("invalid_ring_cursor")
        end = min(read + limit, write)
        batch = []
        seq = self.last_seq
        for cursor in range(read, end):
            offset = self._slot_offset(cursor)
            next_seq, length, reserved = SLOT_HEADER.unpack(self.view.read(offset, SLOT_HEADER.size))
            if next_seq <= seq or reserved or not SAMPLE_HEADER.size <= length <= (
                    self.layout.slot_bytes - SLOT_HEADER.size):
                raise ContractError("invalid_slot_header")
            payload = self.view.read(offset + SLOT_HEADER.size, length)
            cycle = CycleIdentity(*self.scope, next_seq)
            batch.append(decode_sample(payload, cycle, expected_counts))
            seq = next_seq
        if batch:
            self.view.store(READ_CURSOR_OFFSET, end)
            self.last_seq = seq
        return batch


class NativeTransport:
    """为一个原生通信进程提供单写者、单读者数据通路和独立控制字。

    管理服务可并行等待采样通知、接收控制消息和刷新健康租约。
    一个 transport 对应一个子进程。连接换代通过同一管道协商。
    """

    def __init__(self, api, atomic, token, run_id, bus_id, *, before_hello_ack=None):
        self._api, self._atomic = api, atomic
        self._before_hello_ack = before_hello_ack
        self._base = "Local\\ecv-" + token
        self._peer = run_id, bus_id
        self._pipe = self._control = self._event = self._ring = self._hello = None
        self._closed = False
        self._read_lock, self._write_lock = threading.Lock(), threading.Lock()
        self._sample_lock, self._control_lock = threading.Lock(), threading.Lock()
        self._event_lock, self._close_lock = threading.Lock(), threading.Lock()
        self._incoming = bytearray()
        self._frame_size = self._read_error = None
        self._retired = deque()
        self._retired_stats = deque(maxlen=16)
        self._retired_discards = deque(maxlen=16)
        self._retired_source_drops = 0
        self._rollover_discarded_samples = 0

    @classmethod
    def open(cls, token, expected_run_id, expected_bus_id, timeout=5.0, *, atomic_library=None,
             write_generation=1, progress_ns=None, before_hello_ack=None):
        """初始化控制页，并在确认首次或换代 HELLO 前运行目录登记回调。

        回调是接收 HELLO 副本的同步短函数。在换代期间，接收者串行执行此
        回调。回调只登记对应代次的目录与配置，传输操作由调用者随后执行。
        初始租约默认使用打开调用时刻。
        """
        if before_hello_ack is not None and not callable(before_hello_ack):
            raise TypeError("before_hello_ack must be callable")
        if progress_ns is None:
            progress_ns = time.perf_counter_ns()
        if type(token) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
            raise ContractError("invalid_ipc_token")
        run_id, bus_id = identifier(expected_run_id), identifier(expected_bus_id)
        deadline = _deadline(timeout)
        api = _WinApi()
        atomic = _Atomic(atomic_library or _default_atomic_library())
        client = cls(api, atomic, token, run_id, bus_id, before_hello_ack=before_hello_ack)
        try:
            client._pipe = _Pipe(api, "\\\\.\\pipe\\ecv-" + token, deadline)
            frame = client._read_one(deadline)
            if not frame:
                raise TimeoutError("Native named pipe did not send HELLO")
            kind, hello = frame
            if kind != FrameKind.HELLO:
                raise ContractError("hello_required")
            client._adopt_hello(hello, deadline, initial_lease=(write_generation, progress_ns))
        except BaseException:
            client.close()
            raise
        return client

    @property
    def current_scope(self):
        hello = self._hello
        return self._scope(hello) if hello is not None else None

    @property
    def handshake(self):
        hello = self._hello
        return dict(hello) if hello is not None else None

    @property
    def closed(self):
        return self._closed

    @property
    def peer_disconnected(self):
        return self._read_error is not None

    @staticmethod
    def _scope(payload):
        return payload["run_id"], payload["bus_id"], payload["connection_epoch"]

    def _check_open(self):
        if self._closed:
            raise BrokenPipeError("Native transport was closed")

    def _read_one(self, deadline):
        while not self._closed:
            size = self._frame_size if self._frame_size is not None else FRAME_HEADER.size
            try:
                incoming = self._pipe.read_available(size - len(self._incoming), deadline)
            except TimeoutError:
                return None
            if incoming:
                self._incoming.extend(incoming)
                if len(self._incoming) == size:
                    if self._frame_size is not None:
                        data = bytes(self._incoming)
                        self._incoming.clear()
                        self._frame_size = None
                        return decode_frame(data)
                    self._frame_size = FRAME_HEADER.size + frame_body_length(bytes(self._incoming))
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(_POLL_SECONDS, remaining))
        self._check_open()

    def _adopt_hello(self, hello, deadline, *, initial_lease=None):
        scope = self._scope(hello)
        if scope[:2] != self._peer or scope == self.current_scope:
            raise ContractError("hello_scope_mismatch")
        if hello["clock_hz"] != _NANOSECONDS:
            raise ContractError("hello_clock_mismatch")
        layout = RingLayout(*scope, hello["capacity"], hello["slot_bytes"], hello["first_cycle_seq"])
        if layout.slot_bytes < SAMPLE_HEADER.size + SLOT_HEADER.size:
            raise ContractError("ring_slot_too_small")
        ring = _ReadRing(self._api, self._atomic, self._base, layout)
        try:
            if self._control is None:
                self._control = _MappedView(self._api, self._atomic, self._base + "-control", _CONTROL_BYTES)
                control = self._control.read(0, _CONTROL_HEADER.size)
                if _CONTROL_HEADER.unpack(control) != (b"ECVH", 1, _CONTROL_BYTES):
                    raise ContractError("control_mapping_mismatch")
                self._event = _require_handle(self._api.OpenEventW(0x00100000, False, self._base + "-samples"))
                self.heartbeat(*initial_lease)
            # Hold no writer, sample, or control lock while calling the service.
            if self._before_hello_ack is not None:
                result = self._before_hello_ack(dict(hello))
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError("before_hello_ack must run synchronously")
            with self._lock_writer(deadline):
                self._check_open()
                try:
                    self._pipe.write(encode_frame(FrameKind.HELLO, hello), deadline)
                except OSError:
                    self._pipe.cancel()
                    raise
                with self._sample_lock:
                    if self._ring is not None:
                        self._retired.append(self._ring)
                    self._ring, self._hello = ring, hello
                    if len(self._retired) > _RETIRED_RING_LIMIT:
                        self._finish_retired(self._retired[0], reason="retired_ring_limit")
        except BaseException:
            ring.close()
            raise

    def read_messages(self, timeout=0.0, limit=64):
        """返回已接收的控制帧并确认接收水位。换代 HELLO 不计入水位。"""
        deadline = _deadline(timeout)
        integer(limit, 1)
        batch = []
        received = 0
        try:
            with self._read_lock:
                self._check_open()
                for _ in range(limit):
                    if self._read_error is not None:
                        raise self._read_error
                    try:
                        frame = self._read_one(deadline if not batch else time.monotonic())
                    except OSError as exc:
                        self._read_error = exc
                        if batch:
                            break
                        raise
                    if frame is None:
                        break
                    kind, payload = frame
                    if kind == FrameKind.HELLO:
                        self._adopt_hello(payload, max(time.monotonic() + 1.0, deadline))
                    elif kind not in (FrameKind.RESULT, FrameKind.EVENT):
                        raise ContractError("unexpected_server_frame")
                    elif self._scope(payload)[:2] != self._peer:
                        raise ContractError("message_scope_mismatch")
                    else:
                        received += 1
                    batch.append(frame)
                if received:
                    with self._control_lock:
                        for _ in range(received):
                            self._control.increment(_CONTROL_RECEIVED_FRAMES)
        except BaseException:
            if self._read_error is None:
                self.close()
            raise
        return batch

    @contextmanager
    def _lock_writer(self, deadline):
        remaining = min(threading.TIMEOUT_MAX, max(0, deadline - time.monotonic()))
        if not self._write_lock.acquire(timeout=remaining):
            raise _UnstartedWriteTimeout("Native named pipe write timed out awaiting the writer")
        try:
            yield
        finally:
            self._write_lock.release()

    def _send(self, kind, data, scope, timeout):
        deadline = _deadline(timeout)
        encoded = encode_frame(kind, data)
        failure = None
        with self._lock_writer(deadline):
            self._check_open()
            if self._read_error is not None:
                raise self._read_error
            if scope[:2] != self._peer or (kind != FrameKind.QUERY and scope != self.current_scope):
                raise ContractError("stale_epoch")
            try:
                self._pipe.write(encoded, deadline)
            except _UnstartedWriteTimeout:
                raise
            except OSError as exc:
                # Deny another writer before releasing the lock if a frame may be incomplete.
                self._pipe.cancel()
                failure = exc
        if failure is not None:
            # A partial write is an incomplete frame. The peer must close it.
            self.close()
            raise failure

    def send_command(self, command: Command, timeout=1.0):
        if not isinstance(command, Command):
            raise TypeError("expected Command")
        data = command.as_dict()
        self._send(FrameKind.COMMAND, data, self._scope(data), timeout)

    def query(self, command_id, timeout=1.0, *, connection_epoch=None):
        """在原连接代次查回执。保留期限和结果由原生账本决定。"""
        self._check_open()
        run_id, bus_id, current_epoch = self.current_scope
        epoch = current_epoch if connection_epoch is None else connection_epoch
        data = dict(run_id=run_id, bus_id=bus_id, connection_epoch=epoch, command_id=command_id)
        self._send(FrameKind.QUERY, data, (run_id, bus_id, epoch), timeout)

    def wait_samples(self, timeout=0.0):
        """等待批量采样通知，超时后仍可查环游标。"""
        deadline = _deadline(timeout)
        with self._event_lock:
            self._check_open()
            while not self._closed:
                wait = self._api.WaitForSingleObject(self._event, min(10, _milliseconds(deadline)))
                if wait == 0:
                    return True
                if wait != 258:  # WAIT_TIMEOUT
                    raise ctypes.WinError(ctypes.get_last_error())
                if time.monotonic() >= deadline:
                    return False
            self._check_open()

    def _finish_retired(self, ring, *, reason=None):
        try:
            stats = ring.stats()  # The producer is already using the new scope.
            discard = None
            if reason is not None:
                first, last = ring.pending_range(stats)
                discard = RetiredRingDiscard(stats, reason, first, last)
                self._retired_discards.append(discard)
            self._retired_stats.append(stats)
            self._retired_source_drops += stats.source_drops
            self._rollover_discarded_samples += stats.pending_slots
            return discard
        finally:
            self._retired.remove(ring)
            ring.close()

    def discard_retired(self, scope, *, reason):
        """显式释放不可恢复的旧环，记录未读槽序号范围和原因。"""
        identifier(reason)
        with self._sample_lock:
            self._check_open()
            for ring in self._retired:
                if ring.scope == scope:
                    return self._finish_retired(ring, reason=reason)
            raise ContractError("retired_ring_unavailable")

    def read_samples(self, limit=256, *, expected_counts_by_scope=None):
        """读取一个作用域中的一批周期。提供目录时，先等待该代次的目录。"""
        integer(limit, 1)
        with self._sample_lock:
            self._check_open()
            while self._retired and not self._retired[0].stats().pending_slots:
                self._finish_retired(self._retired[0])
            ring = self._retired[0] if self._retired else self._ring
            counts = None
            if expected_counts_by_scope is not None:
                counts = expected_counts_by_scope.get(ring.scope)
                if counts is None:
                    return []
            batch = ring.take(limit, counts)
            if self._retired and not ring.stats().pending_slots:
                self._finish_retired(ring)
            return batch

    def ring_stats(self):
        with self._sample_lock:
            self._check_open()
            return self._ring.stats()

    def retired_ring_stats(self):
        with self._sample_lock:
            return tuple(self._retired_stats)

    def retired_ring_discards(self):
        with self._sample_lock:
            return tuple(self._retired_discards)

    @property
    def dropped_samples(self):
        with self._sample_lock:
            self._check_open()
            return self._retired_source_drops + sum(ring.stats().source_drops for ring in self._retired) + (
                self._ring.stats().source_drops
            )

    @property
    def rollover_discarded_samples(self):
        with self._sample_lock:
            return self._rollover_discarded_samples

    def heartbeat(self, write_generation, progress_ns):
        """提交管理服务观察到的 QPC 进度。相同时间戳不会延长租约。"""
        integer(write_generation, 1)
        integer(progress_ns, 1)
        with self._control_lock:
            self._check_open()
            if write_generation < self._control.load(_CONTROL_WRITE_GENERATION):
                raise ContractError("stale_write_generation")
            if progress_ns < self._control.load(_CONTROL_LEASE):
                raise ContractError("stale_service_progress")
            if progress_ns > time.perf_counter_ns():
                raise ContractError("future_service_progress")
            self._control.store(_CONTROL_WRITE_GENERATION, write_generation)
            self._control.store(_CONTROL_LEASE, progress_ns)
            return progress_ns

    def emergency(self):
        with self._control_lock:
            self._check_open()
            return self._control.increment(_CONTROL_EMERGENCY)

    @property
    def emergency_acknowledged(self):
        with self._control_lock:
            self._check_open()
            return self._control.load(_CONTROL_ACK_EMERGENCY)

    def stop(self):
        """提交不会被普通命令积压阻塞的停止标记。"""
        with self._control_lock:
            self._check_open()
            self._control.store(_CONTROL_STOP, 1)

    def close(self):
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            if self._pipe is not None:
                self._pipe.cancel()
            with self._read_lock, self._write_lock, self._sample_lock, self._control_lock, self._event_lock:
                if self._pipe is not None:
                    self._pipe.close()
                if self._ring is not None:
                    self._ring.close()
                for ring in self._retired:
                    ring.close()
                self._retired.clear()
                if self._control is not None:
                    self._control.close()
                if self._event is not None:
                    self._api.CloseHandle(self._event)
                    self._event = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
