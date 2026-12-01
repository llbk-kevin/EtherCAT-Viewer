"""单写者、单读者采样环的二进制布局及进程内行为模型。"""
from dataclasses import dataclass
import hashlib
import struct

from .protocol import ContractError, RING_LAYOUT_VERSION, identifier, integer, json_bytes
from .state import CycleIdentity


RING_MAGIC = b"ECVR"
RING_HEADER_BYTES = 320
MAX_RING_BYTES = 128 * 1024 * 1024
RING_PREFIX = struct.Struct("<4sHHIIQ32s")
SLOT_HEADER = struct.Struct("<QII")  # 周期序号、有效负载长度、保留位零
WRITE_CURSOR_OFFSET = 64
READ_CURSOR_OFFSET = 128
LAST_ATTEMPT_OFFSET = 192
DROP_COUNT_OFFSET = 256


@dataclass(frozen=True, slots=True)
class RingLayout:
    run_id: str
    bus_id: str
    connection_epoch: str
    capacity: int
    slot_bytes: int
    first_cycle_seq: int = 1

    def __post_init__(self):
        for item in (self.run_id, self.bus_id, self.connection_epoch):
            identifier(item)
        integer(self.capacity, 1, 1 << 20)
        integer(self.slot_bytes, SLOT_HEADER.size + 8, 1024 * 1024)
        integer(self.first_cycle_seq, 1)
        if self.slot_bytes % 8 or self.mapping_bytes > MAX_RING_BYTES:
            raise ContractError("invalid_ring_layout")

    @property
    def mapping_bytes(self):
        return RING_HEADER_BYTES + self.capacity * self.slot_bytes

    def prefix(self):
        identity = dict(run_id=self.run_id, bus_id=self.bus_id, connection_epoch=self.connection_epoch)
        tag = hashlib.sha256(json_bytes(identity)).digest()
        return RING_PREFIX.pack(RING_MAGIC, RING_LAYOUT_VERSION, RING_HEADER_BYTES,
                                self.capacity, self.slot_bytes, self.first_cycle_seq, tag)

    def initial_header(self):
        header = bytearray(self.prefix().ljust(RING_HEADER_BYTES, b"\0"))
        struct.pack_into("<Q", header, LAST_ATTEMPT_OFFSET, self.first_cycle_seq - 1)
        return bytes(header)

    def verify(self, header, *, mapping_bytes):
        if (type(header) is not bytes or len(header) != RING_HEADER_BYTES
                or header[:RING_PREFIX.size] != self.prefix()
                or integer(mapping_bytes) != self.mapping_bytes):
            raise ContractError("ring_mismatch")

    def pack_slot(self, cycle_seq, payload):
        integer(cycle_seq, self.first_cycle_seq)
        if type(payload) is not bytes or len(payload) > self.slot_bytes - SLOT_HEADER.size:
            raise ContractError("invalid_slot_payload")
        return (SLOT_HEADER.pack(cycle_seq, len(payload), 0) + payload).ljust(self.slot_bytes, b"\0")

    def unpack_slot(self, slot):
        if type(slot) is not bytes or len(slot) != self.slot_bytes:
            raise ContractError("invalid_slot_size")
        seq, length, reserved = SLOT_HEADER.unpack_from(slot)
        if seq < self.first_cycle_seq or reserved or length > self.slot_bytes - SLOT_HEADER.size:
            raise ContractError("invalid_slot_header")
        return seq, slot[SLOT_HEADER.size:SLOT_HEADER.size + length]


class SampleRingModel:
    """用于单线程参考实现和测试；游标更新仅表达跨进程原子操作需实现的顺序。"""
    def __init__(self, layout):
        if type(layout) is not RingLayout:
            raise ContractError("invalid_ring_layout")
        self.layout = layout
        self.slots = [None] * layout.capacity
        self.read_cursor = self.write_cursor = self.dropped = 0
        self.last_attempt = layout.first_cycle_seq - 1

    def offer(self, cycle, payload):
        layout = self.layout
        if type(cycle) is not CycleIdentity or cycle.scope != (layout.run_id, layout.bus_id, layout.connection_epoch):
            raise ContractError("stale_epoch")
        if cycle.cycle_seq != self.last_attempt + 1:
            raise ContractError("unexpected_sequence")
        slot = layout.pack_slot(cycle.cycle_seq, payload)
        self.last_attempt = cycle.cycle_seq
        if self.write_cursor - self.read_cursor == layout.capacity:
            self.dropped += 1
            return False
        self.slots[self.write_cursor % layout.capacity] = slot
        self.write_cursor += 1
        return True

    def take(self):
        if self.read_cursor == self.write_cursor:
            return None
        index = self.read_cursor % self.layout.capacity
        seq, payload = self.layout.unpack_slot(self.slots[index])
        self.slots[index] = None
        self.read_cursor += 1
        cycle = CycleIdentity(self.layout.run_id, self.layout.bus_id, self.layout.connection_epoch, seq)
        return cycle, payload
