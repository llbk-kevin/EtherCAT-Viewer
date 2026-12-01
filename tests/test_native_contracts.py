import json
import struct

import pytest

from viewer.contracts import (
    BoundedCommandLedger, Command, ContractError, CycleIdentity, EVENT_VERSION, FRAME_HEADER, FrameKind,
    MAX_PAYLOAD, OutputConfirmation, PROTOCOL_VERSION, RING_LAYOUT_VERSION, RecoveryObservation,
    RingLayout, SampleRingModel, decode_frame, encode_frame, frame_body_length,
)
from viewer.contracts.ring import LAST_ATTEMPT_OFFSET, READ_CURSOR_OFFSET, WRITE_CURSOR_OFFSET


SCOPE = dict(run_id="run", bus_id="产线 A", connection_epoch="epoch")


def ident(n):
    return CycleIdentity(**SCOPE, cycle_seq=n)


def command(n, **changes):
    fields = dict(SCOPE, command_id=n, write_generation=1, deadline_ns=100,
                  action="set_output", args={"channel_id": "模块:AO1", "voltage": 0.5})
    return Command(**(fields | changes))


def test_lost_reply_keeps_last_ack_and_records_followup_zero_separately():
    first, fault, recovered = map(ident, (1, 2, 3))
    confirmed = OutputConfirmation().request(0.5, first).observe(first, acknowledged=True)
    uncertain = confirmed.request(1, fault).observe(fault, acknowledged=False)
    assert uncertain.requested == 1
    assert (uncertain.state, uncertain.last_ack, uncertain.last_ack_cycle) == ("unknown", 0.5, first)
    protection = uncertain.request(0, fault, safety=True)
    with pytest.raises(ContractError, match="invalid_receipt"):
        protection.observe(fault, acknowledged=True)
    unknown_zero = protection.observe(fault, acknowledged=False, safety=True)
    assert unknown_zero.safety_state == "unknown" and unknown_zero.last_ack == 0.5
    later = unknown_zero.request(0, recovered, safety=True).observe(recovered, acknowledged=True, safety=True)
    assert later.last_ack == later.safety_requested == 0
    assert later.safety_state == later.state == "acknowledged"
    assert later.as_dict()["safety_cycle"] == recovered.as_dict()
    assert uncertain.state == "unknown" and uncertain.safety_state == "not_requested"
    with pytest.raises(ContractError, match="stale_cycle"):
        later.request(1, first)
    new_epoch = CycleIdentity("run", "产线 A", "next", 1)
    with pytest.raises(ContractError, match="stale_cycle"):
        later.request(0, new_epoch)


@pytest.mark.parametrize("value", [True, float("nan"), float("inf"), "1", 10**1000])
def test_invalid_output_target_is_rejected(value):
    with pytest.raises(ContractError):
        OutputConfirmation().request(value, ident(1))


def test_whole_pdo_vector_is_immutable_and_requires_the_same_channel_layout():
    target = [0.5, 1]
    first, second = ident(1), ident(2)
    pending = OutputConfirmation().request(target, first)
    target[0] = 9
    confirmed = pending.observe(first, acknowledged=True)
    assert confirmed.last_ack == (0.5, 1)
    serialized = confirmed.as_dict()
    serialized["last_ack"][0] = 7
    assert confirmed.last_ack[0] == 0.5
    with pytest.raises(ContractError, match="output_layout_changed"):
        confirmed.request([1], second)
    assert OutputConfirmation().request([], first).observe(first, acknowledged=True).as_dict()["last_ack"] == []


@pytest.mark.parametrize("seq", [0, -1, 1.0, True, 2**64])
def test_identity_requires_unsigned_positive_fixed_width_sequence(seq):
    with pytest.raises(ContractError):
        ident(seq)


def test_recovery_requires_both_thresholds_and_unknown_is_counted_separately():
    observation = RecoveryObservation(window_size=128)
    for i in range(100):
        assert not observation.observe(True, i * 1_000_000)
    assert observation.observe(True, 100_000_000)
    assert not observation.observe(False, 101_000_000)
    assert not observation.observe(True, 201_000_000)
    assert not observation.observe(None, 202_000_000)
    stats = observation.stats()
    assert (stats["invalid"], stats["unknown"], stats["consecutive"], stats["duration_ns"]) == (1, 1, 0, 0)
    assert not observation.observe(True, 500_000_000)
    assert not observation.observe(True, 1_000_000_000)
    with pytest.raises(ContractError, match="clock_reversed"):
        observation.observe(True, 1)
    window = RecoveryObservation(2, 0, 2)
    for valid in (False, None, True, True):
        window.observe(valid, 1)
    assert window.stats() == dict(consecutive=2, ready=True, duration_ns=0, window_size=2,
                                  observed=2, valid=2, invalid=0, unknown=0)


def test_ledger_coalesces_pending_and_answers_lost_reply_without_reexecution():
    ledger = BoundedCommandLedger(**SCOPE, capacity=2)
    original = {"channel_id": "A", "voltage": 1}
    cmd = command(1, args=original)
    original["voltage"] = 2
    duplicate = command(1, args=dict(voltage=1, channel_id="A"))
    clock = dict(now_ns=0, write_generation=1)
    assert ledger.admit(cmd, **clock).created
    assert not ledger.admit(duplicate, **clock).created
    with pytest.raises(ContractError, match="id_conflict"):
        ledger.admit(command(1, args=original), **clock)
    assert ledger.start(duplicate, **clock)
    assert not ledger.start(cmd, **clock)
    ledger.complete(1, {"outcome": "unknown", "cycle_seq": 10})
    result = ledger.admit(cmd, now_ns=200, write_generation=2)
    result.result["outcome"] = "changed"
    assert ledger.lookup(1).result["outcome"] == "unknown"
    assert not ledger.start(cmd, **clock)
    with pytest.raises(ContractError, match="not_executing"):
        ledger.complete(1, {})


def test_ledger_capacity_and_high_water_keep_pending_and_prevent_evicted_replay():
    ledger = BoundedCommandLedger(**SCOPE, capacity=2)
    clock = dict(now_ns=0, write_generation=1)
    first, second, third = map(command, (1, 2, 3))
    ledger.admit(first, **clock)
    ledger.admit(second, **clock)
    with pytest.raises(ContractError, match="ledger_full"):
        ledger.admit(third, **clock)
    assert ledger.start(second, **clock)
    ledger.complete(2, dict(outcome="acknowledged"))
    assert ledger.admit(third, **clock).created
    assert ledger.lookup(1).state == "pending"
    with pytest.raises(ContractError, match="expired_id"):
        ledger.admit(second, **clock)
    with pytest.raises(ContractError, match="expired_id"):
        ledger.lookup(2)
    with pytest.raises(ContractError, match="unknown_id"):
        ledger.lookup(4)


def test_epoch_deadline_and_revocation_apply_at_execution_boundary():
    ledger = BoundedCommandLedger(**SCOPE)
    clock = dict(now_ns=2, write_generation=1)
    with pytest.raises(ContractError, match="stale_epoch"):
        ledger.admit(command(1, connection_epoch="old"), **clock)
    with pytest.raises(ContractError, match="deadline_expired"):
        ledger.admit(command(1, deadline_ns=2), **clock)
    with pytest.raises(ContractError, match="expired_id"):
        ledger.admit(command(1, deadline_ns=2000), **clock)
    second, third, fourth = map(command, (2, 3, 4))
    for cmd in (second, third, fourth):
        ledger.admit(cmd, **clock)
    assert not ledger.start(second, now_ns=100, write_generation=1)
    assert ledger.lookup(2).result["reason"] == "deadline_expired"
    assert ledger.start(third, **clock)
    ledger.revoke(2)
    assert ledger.lookup(3).result["outcome"] == "unknown"
    assert ledger.lookup(4).result["outcome"] == "rejected"
    fifth = command(5, write_generation=2)
    ledger.admit(fifth, now_ns=1, write_generation=2)
    assert not ledger.start(fifth, now_ns=2, write_generation=3)
    assert ledger.lookup(5).result["reason"] == "stale_generation"


def hello():
    return dict(SCOPE, protocol_version=PROTOCOL_VERSION, event_version=EVENT_VERSION,
                ring_layout_version=RING_LAYOUT_VERSION, clock_hz=10_000_000,
                capacity=2, slot_bytes=32, first_cycle_seq=41)


def test_frame_versions_utf8_and_exact_little_endian_header():
    request = command(1).as_dict()
    for kind, payload in (
        (FrameKind.HELLO, hello()), (FrameKind.COMMAND, request),
        (FrameKind.QUERY, dict(SCOPE, command_id=1)),
        (FrameKind.RESULT, dict(SCOPE, command_id=1, state="pending", result=None)),
        (FrameKind.RESULT, dict(SCOPE, command_id=1, state="final", result={"outcome": "unknown"})),
        (FrameKind.EVENT, dict(SCOPE, event_version=1, event_seq=1, occurred_ns=0,
                               cycle_seq=None, name="connection", details={})),
    ):
        frame = encode_frame(kind, payload)
        assert frame[:8] == b"ECVP" + struct.pack("<HH", 1, kind)
        assert frame_body_length(frame[:12]) == len(frame) - 12
        assert decode_frame(frame) == (kind, payload)
    for key in ("protocol_version", "event_version", "ring_layout_version"):
        with pytest.raises(ContractError, match="version_mismatch"):
            encode_frame(FrameKind.HELLO, hello() | {key: 2})
    for bad in (request | {"command_id": True}, request | {"args": []},
                request | {"action": ""}, request | {"extra": 1}):
        with pytest.raises(ContractError):
            encode_frame(FrameKind.COMMAND, bad)


def test_frame_rejects_trailing_data_length_duplicates_types_and_nonfinite_numbers():
    p = command(1).as_dict()
    packet = encode_frame(FrameKind.COMMAND, p)
    for bad in (packet[:-1], packet + b"x", packet[:6], packet[:4] + b"\x02" + packet[5:],
                FRAME_HEADER.pack(b"ECVP", 1, 998, 20),
                FRAME_HEADER.pack(b"ECVP", 1, FrameKind.COMMAND, MAX_PAYLOAD + 1)):
        with pytest.raises(ContractError):
            decode_frame(bad)
    raw = json.dumps(p).encode()
    for body in (raw[:-1] + b',"bus_id":"duplicate"}', b'{"x":"\xff"}',
                 raw.replace(b"0.5", b"NaN"), raw.replace(b"0.5", b"1e999"),
                 raw.replace(b"0.5", b"18446744073709551616")):
        with pytest.raises(ContractError):
            decode_frame(FRAME_HEADER.pack(b"ECVP", 1, FrameKind.COMMAND, len(body)) + body)
    nested = []
    for _ in range(17):
        nested = [nested]
    for bad in (nested, [0] * 65537, float("nan"), b"bytes", "\ud800"):
        with pytest.raises(ContractError):
            command(1, args={"value": bad})
    with pytest.raises(ContractError, match="payload_too_large"):
        command(1, args={"large": ["a" * 65536] * 65})
    assert len(command(1, args={"table": [0.0] * 65536}).args["table"]) == 65536


def test_ring_header_scope_lengths_alignment_and_generation():
    layout = RingLayout(**SCOPE, capacity=2, slot_bytes=32, first_cycle_seq=41)
    header = layout.initial_header()
    assert len(header) == 320 and layout.mapping_bytes == 384
    assert header[:8] == b"ECVR" + struct.pack("<HH", 1, 320)
    assert READ_CURSOR_OFFSET % 8 == WRITE_CURSOR_OFFSET % 8 == LAST_ATTEMPT_OFFSET % 8 == 0
    assert struct.unpack_from("<Q", header, LAST_ATTEMPT_OFFSET)[0] == 40
    layout.verify(header, mapping_bytes=384)
    other = RingLayout("run", "产线 A", "new epoch", 2, 32, 41)
    for wrong in (header[:128], other.initial_header(), b"NOPE" + header[4:]):
        with pytest.raises(ContractError, match="ring_mismatch"):
            layout.verify(wrong, mapping_bytes=384)
    with pytest.raises(ContractError, match="ring_mismatch"):
        layout.verify(header, mapping_bytes=383)
    for cap, width in ((0, 32), (2, 25), (True, 32), (1 << 20, 1 << 20)):
        with pytest.raises(ContractError):
            RingLayout(**SCOPE, capacity=cap, slot_bytes=width)


def test_ring_drop_new_reuse_tail_loss_and_malformed_offer_do_not_change_valid_data():
    model = SampleRingModel(RingLayout(**SCOPE, capacity=2, slot_bytes=32, first_cycle_seq=41))
    for n in (41, 42):
        assert model.offer(ident(n), bytes([n]))
    assert not model.offer(ident(43), b"gap")
    assert model.take() == (ident(41), bytes([41]))
    with pytest.raises(ContractError, match="invalid_slot_payload"):
        model.offer(ident(44), bytes(17))
    with pytest.raises(ContractError, match="stale_epoch"):
        model.offer(CycleIdentity("run", "other", "epoch", 44), b"")
    with pytest.raises(ContractError, match="unexpected_sequence"):
        model.offer(ident(45), b"")
    assert model.offer(ident(44), b"new")
    assert not model.offer(ident(45), b"tail gap")
    assert model.take() == (ident(42), bytes([42]))
    assert model.take() == (ident(44), b"new")
    assert model.take() is None
    assert (model.last_attempt, model.dropped, model.write_cursor, model.read_cursor) == (45, 2, 3, 3)


def test_slot_bytes_match_native_layout_and_reject_wrong_lengths_or_reserved_bits():
    layout = RingLayout(**SCOPE, capacity=1, slot_bytes=32)
    valid = layout.pack_slot(7, b"abc")
    assert valid == struct.pack("<QII", 7, 3, 0) + b"abc" + bytes(13)
    assert layout.unpack_slot(valid) == (7, b"abc")
    for broken in (valid[:-1], struct.pack("<QII", 0, 0, 0) + bytes(16),
                   struct.pack("<QII", 7, 17, 0) + bytes(16), struct.pack("<QII", 7, 3, 1) + bytes(16)):
        with pytest.raises(ContractError):
            layout.unpack_slot(broken)
