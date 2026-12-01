"""EtherCAT 管理服务与通信内核之间的 v1 契约。"""
from .ledger import Admission, BoundedCommandLedger
from .protocol import (
    EVENT_VERSION, FRAME_HEADER, FrameKind, MAX_PAYLOAD, PROTOCOL_VERSION, RING_LAYOUT_VERSION,
    Command, ContractError, decode_frame, encode_frame, frame_body_length,
)
from .ring import RingLayout, SampleRingModel
from .state import CycleIdentity, OutputConfirmation, RecoveryObservation

__all__ = [
    "Admission", "BoundedCommandLedger", "Command", "ContractError", "CycleIdentity", "EVENT_VERSION",
    "FRAME_HEADER", "FrameKind", "MAX_PAYLOAD", "OutputConfirmation", "PROTOCOL_VERSION",
    "RING_LAYOUT_VERSION", "RecoveryObservation", "RingLayout", "SampleRingModel",
    "decode_frame", "encode_frame", "frame_body_length",
]
