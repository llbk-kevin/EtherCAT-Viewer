from copy import deepcopy
import csv
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import time
from types import SimpleNamespace

import pytest

from viewer.alarms import ChannelAlarms
from viewer.contracts import ContractError, CycleIdentity, OutputConfirmation
from viewer.native.service_view import NativeServiceView, sample_view
from viewer.native.transport import (
    NativeAi, NativeAo, NativeSample, NativeTyped, SAMPLE_HEADER, SampleConnection, SampleError,
    SampleHealth, SampleReceipt, SampleTypedKind, decode_sample,
)
from viewer.settings import bus_defaults, validate_bus
from viewer.topology import PRODUCTS, confirm, descriptor


def catalog_config():
    config = bus_defaults("view-bus", "原生映射测试")
    config["topology"]["channels"] = {
        "ai": [{"id": "ai-1"}],
        "ao": [{"id": "ao-1"}],
        "typed": [{"id": "count-1", "kind": "counter", "unit": "count", "bit_width": 32},
                  {"id": "temp-1", "kind": "temperature", "unit": "°C"}],
    }
    return config


def raw_sample(*, epoch="epoch-a", seq=3):
    return NativeSample(
        identity=CycleIdentity("run-a", "view-bus", epoch, seq), scheduled_seq=seq+2, missed_slots=2,
        planned_ns=1_000_000, send_ns=1_001_000, receive_ns=1_141_000, finished_ns=1_150_000,
        published_ns=1_160_000, last_ack_seq=seq, dc_time_ns=None, wkc=7, expected_wkc=7,
        health=SampleHealth.HEALTHY, connection=SampleConnection.OPERATIONAL, error=SampleError.NONE,
        output=SampleReceipt.ACKNOWLEDGED, safety=SampleReceipt.NOT_REQUESTED, safety_cycle_seq=None,
        period_ns=1_000_000, interval_ns=1_110_000, parsing_ns=4_000, management_ns=30_000, command_ns=500,
        safety_attempted=False, safety_send_ns=0, safety_receive_ns=0, safety_wkc=None,
        ai=(NativeAi(500, 3 << 2, 3 << 2, True, 1 << 9, .05, None),),
        ao=(NativeAo(.2, .23, .20001, .2, None),),
        typed=(NativeTyped(SampleTypedKind.COUNTER, 32, 1 << 8, 1 << 8, True, 2_147_483_600, 2_147_483_600,
                           2_147_483_600, 0.0, 12_345, None),
               NativeTyped(SampleTypedKind.TEMPERATURE, 16, 2, 2, False, 32767, 32767, None, .1, None, None)),
    )


def test_native_sample_preserves_validity_provenance_and_integer_values():
    config = catalog_config()
    sample = sample_view(raw_sample(), config["topology"]["channels"], config["channels"], 2)

    assert sample["raw"] == [500] and sample["ai"] == [.05] and sample["valid"] == [True]
    assert sample["flags"] == [{"limit1": 3, "status": 512}]
    assert sample["ao"] == [.20001] and sample["ao_valid"]
    assert sample["output_confirmation"]["last_ack"] == [.2]
    assert sample["typed"][0]["channel_id"] == "count-1"
    assert sample["typed"][0]["flags"] == {"input_a": True, "input_b": None}
    assert type(sample["typed"][0]["value"]) is int and sample["typed"][0]["value"] == 2_147_483_600
    assert sample["typed"][1]["value"] is None and sample["typed"][1]["flags"]["overrange"]
    assert sample["time_ns"] == sample["host_send_ns"] and sample["planned_ns"] != sample["time_ns"]
    assert sample["roundtrip_ms"] == .14 and sample["missed_slots"] == 2


def test_lost_frame_keeps_historical_target_and_separate_safety_ack():
    config = catalog_config()
    raw = replace(raw_sample(), receive_ns=0, wkc=None, error=SampleError.EXCHANGE_ERROR,
                  connection=SampleConnection.DISCONNECTED, health=SampleHealth.FAULT,
                  output=SampleReceipt.UNKNOWN, safety=SampleReceipt.ACKNOWLEDGED, safety_cycle_seq=3,
                  safety_attempted=True, safety_send_ns=1_155_000, safety_receive_ns=1_158_000, safety_wkc=7,
                  last_ack_seq=2, ao=(NativeAo(.5, .56, .20001, .2, 0.),))
    sample = sample_view(raw, config["topology"]["channels"], config["channels"], 2)

    assert sample["wkc"] is None and sample["return_ns"] is None and sample["roundtrip_ms"] is None
    assert sample["ao"] == [None] and not sample["ao_valid"]
    assert sample["raw"] == [None] and sample["typed"][0]["raw"] is None
    confirmation = sample["ordinary_output_confirmation"]
    assert confirmation["requested"] == [.5] and confirmation["state"] == "unknown"
    assert confirmation["last_ack"] == [.2] and confirmation["last_ack_cycle"]["cycle_seq"] == 2
    assert confirmation["safety_state"] == "not_requested"
    assert sample["last_exchange_confirmation"]["state"] == "acknowledged"
    assert sample["last_exchange_confirmation"]["last_ack"] == [0.]
    assert sample["output_confirmation"]["state"] == "unknown"
    assert sample["output_confirmation"]["last_ack"] == [0.]
    assert sample["safety_receipt"]["state"] == "acknowledged" and sample["safety_receipt"]["wkc"] == 7
    assert sample["safety_receipt"]["requested"] == [0.] and sample["health"] == "FAULT"


def test_parse_failure_with_good_wkc_preserves_rtd_alarm_until_confirmed_normal():
    from test_typed_bridge import drain_data, session
    from viewer.server import csv_rows

    config = catalog_config()
    catalog = config["topology"]["channels"]
    alarms = ChannelAlarms()
    bridge = session()
    bridge.bridge.bus_id = config["id"]
    bridge.bridge.channels = catalog
    bridge.bridge.source_status["period_ms"] = 1
    bridge.card.config["typed"] = ["temp-1"]
    bridge.start_typed_stream(["temp-1"], 1000)
    start = time.perf_counter_ns()

    def row(seq, *, error=SampleError.NONE, normal=False):
        wire = raw_sample(seq=seq)
        stamp = start + seq * 1_000_000
        if normal:
            wire = replace(wire, typed=(wire.typed[0], replace(wire.typed[1], raw=249, raw_bits=249,
                                                               value=24.9, valid=True, flags=0)))
        wire = replace(wire, planned_ns=stamp, send_ns=stamp, receive_ns=stamp+1000, finished_ns=stamp+2000,
                       error=error)
        return sample_view(wire, catalog, config["channels"], 1)

    alarm, failed, normal = row(1), row(2, error=SampleError.EXCHANGE_ERROR), row(3, normal=True)
    opened, = alarms.observe(alarm, catalog)
    assert opened["flags"] == ["overrange"] and not opened["restored"]
    assert failed["wkc"] == failed["expected_wkc"] == 7
    assert failed["typed"][1]["flags"] is None and failed["typed"][1]["valid"] is False
    assert not alarms.observe(failed, catalog)
    restored, = alarms.observe(normal, catalog)
    assert restored["restored"] and restored["cycle_seq"] == 3 and restored["previous_flags"] == ["overrange"]

    failed_csv = next(csv.reader(io.StringIO(csv_rows([failed]))))
    typed_csv = json.loads(next(cell for cell in failed_csv if cell.startswith("[{")))
    assert typed_csv[1]["flags"] is None

    bridge.feed([alarm])
    bridge.flush_typed()
    _, first = drain_data(bridge)[0]
    assert first["values"][0]["flags"] == {"overrange": True}
    bridge.feed([failed, normal])
    bridge.flush_typed()
    ((_, following),) = drain_data(bridge)
    assert following["source_sequence"] == 3 and following["source_gap_before"]["reason"] == "invalid"
    assert following["values"][0]["valid"] and following["values"][0]["flags"] == {"overrange": False}


def test_hello_prefills_scope_catalogue_and_old_catalogue_survives_reconfiguration():
    config = catalog_config()
    view = NativeServiceView("run-a", config)
    hello = raw_sample().identity.as_dict()
    view.before_hello_ack(hello)
    assert view.expected_counts()[raw_sample().scope] == (1, 1, 2)

    # Applying a new disconnected configuration prepares the following scope without changing a retired one.
    view.before_hello_ack(dict(hello, connection_epoch="epoch-b"))
    changed = deepcopy(config)
    changed["topology"]["channels"]["ai"] = []
    view.update_config(changed)
    assert view.expected_counts()[raw_sample().scope] == (1, 1, 2)
    assert view.expected_counts()[("run-a", "view-bus", "epoch-b")] == (0, 1, 2)
    assert view.samples([raw_sample()])[0]["connection_epoch"] == "epoch-a"
    with pytest.raises(ContractError, match="mixed_ring_scope"):
        view.samples([raw_sample(), raw_sample(epoch="epoch-b")])


def test_review_validates_observed_topology_without_replacing_host_config():
    config = bus_defaults("view-bus", "发现测试")
    view = NativeServiceView("run-a", config)
    identity = raw_sample().identity.as_dict()
    view.before_hello_ack(identity)
    devices = [descriptor(SimpleNamespace(id=product, man=2, rev=0x00140000, name=model), position)
               for position, (product, (model, _, _)) in enumerate(PRODUCTS.items(), 1)]
    reported = dict(identity, connection="REVIEW", interface="adapter", discovery=devices, event_seq=1)
    review = view.adopt_status(reported)["topology"]
    expected = confirm(review)
    ident = expected["channels"]["typed"][0]["id"]
    config["topology"] = expected
    config["hardware"]["interface"] = "adapter"
    config["channels"][ident] = {"name": "核对期间已保存"}
    candidate = validate_bus(config)

    view.verify_review(raw_sample().scope, review["fingerprint"], candidate)
    assert candidate["channels"][ident]["name"] == "核对期间已保存"
    view.update_config(candidate, scope=raw_sample().scope, confirmed_review=True)
    status = view.adopt_status(dict(reported, topology=candidate["topology"], fingerprint=review["fingerprint"], event_seq=2))
    assert status["topology"]["confirmed"]


def test_review_exposes_eight_discovered_devices_and_the_failed_pdo_read():
    config = bus_defaults("view-bus", "发现测试")
    view = NativeServiceView("run-a", config)
    identity = raw_sample().identity.as_dict()
    view.before_hello_ack(identity)
    products = {model: product for product, (model, _, _) in PRODUCTS.items()}
    models = ("EK1100", "EL3104", "EL4134", "EK1100", "EL3104", "EL4134", "EL5152", "EL3202")
    discovered = [descriptor(SimpleNamespace(id=products[model], man=2, rev=0x00140000, name=model), position)
                  for position, model in enumerate(models, 1)]
    discovered[0].update(state="0x00", al_status="0x0000")
    failure = "slave 5 SDO read 0x1A04:0x02 size/WKC mismatch"
    discovered[4].update(state="0x02", al_status="0x0000", issues=[failure])
    reported = dict(identity, connection="REVIEW", interface="adapter", discovery=discovered,
                    devices=[], reason="拓扑需要人工核对，输出保持锁定", event_seq=2)

    status = view.adopt_status(reported)
    assert status["discovery_descriptors"] == discovered
    assert len(status["devices"]) == 8 and status["discovery"]["devices"] == status["devices"]
    assert len({device["station_id"] for device in status["devices"]}) == 2
    assert status["devices"][0]["state"] is None and status["devices"][0]["al_status"] is None
    module = status["devices"][4]
    assert module["position"] == 5 and module["state"] == "0x02" and module["station_index"] == 2
    assert module["module_id"] == status["topology"]["modules"][4]["id"] and module["issues"] == [failure]
    assert status["discovery"]["issues"] == [f"从站 5 EL3104：{failure}"]
    assert status["discovery"]["can_confirm"] is False
    assert status["discovery"]["review_reason"] == reported["reason"]
    assert view.adopt_status(dict(reported, event_seq=1))["devices"] == status["devices"]
    assert view.adopt_status(dict(reported, connection="DISCONNECTED", event_seq=3))["discovery"] is None


@pytest.mark.parametrize("earlier_cycle,versioned", [(100,True),(101,True),(100,False)])
def test_same_scope_status_keeps_newer_owner_when_older_capture_arrives(earlier_cycle, versioned):
    view = NativeServiceView("run-a", catalog_config())
    scope = raw_sample().scope
    view.before_hello_ack(raw_sample().identity.as_dict())
    base = dict(run_id=scope[0],bus_id=scope[1],connection_epoch=scope[2],session=1,
                connection="OP",devices=[],hardware_details=[],event_seq=83)
    old = dict(base,cycle_seq=earlier_cycle,output_owners=["web"],targets=[1],status_captured_ns=100)
    new = dict(base,cycle_seq=101,output_owners=["locked"],targets=[0],status_captured_ns=200)
    if versioned:
        old["status_revision"],new["status_revision"] = 51,52
    view.adopt_status(new)
    former_receipt = view.adopt_status(old)
    assert former_receipt["cycle_seq"] == earlier_cycle and former_receipt["targets"] == [1]
    assert view.status()["cycle_seq"] == 101 and view.status()["output_owners"] == ["locked"]
    assert view.status()["targets"] == [0]
    if versioned:
        view.adopt_status(dict(old,status_revision=52,event_seq=83))
        assert view.status()["targets"] == [0]


def test_source_status_takes_only_later_pdo_from_the_authoritative_session():
    view = NativeServiceView("run-a", catalog_config())
    identity = raw_sample().identity.as_dict()
    scope = raw_sample().scope
    view.before_hello_ack(identity)
    view.adopt_status(dict(identity,session=1,status_revision=10,cycle_seq=3,connection="OP",ready=False,
                           health="RECOVERING",devices=[],hardware_details=[],wkc=None,expected_wkc=7,
                           ao=[0],output_confirmation={"state":"unknown"}))
    same, higher = view.samples([raw_sample(seq=3),raw_sample(seq=4)])
    assert view.source_status(scope,same)["output_confirmation"]["state"] == "unknown"
    assert view.source_status(scope,dict(higher,session=0))["cycle_seq"] == 3
    assert view.source_status(scope,dict(higher,connection_epoch="retired"))["cycle_seq"] == 3
    state = view.source_status(scope,higher)
    assert state["cycle_seq"] == 4 and state["wkc"] == 7 and not state["ready"]

    terminal = dict(identity,session=1,status_revision=11,cycle_seq=4,connection="DISCONNECTED",
                    ready=False,wkc=None,ao=[0],output_confirmation={"state":"unknown"})
    view.adopt_status(terminal)
    tail, = view.samples([raw_sample(seq=4)])
    assert tail["session"] == 1
    state = view.source_status(scope,tail,previous=state)
    assert state["connection"] == "DISCONNECTED" and state["wkc"] is None


def test_unreadable_management_field_is_counted_and_only_warns_once(monkeypatch):
    class Undecodable:
        def __init__(self, *_args, **_kwargs):
            pass

        def apply_event(self, event):
            raise ContractError("unknown_management_path")

        def snapshot(self, *, connected):
            return {}

    monkeypatch.setattr("viewer.native.service_view.NativeManagementCache", Undecodable)
    view = NativeServiceView("run-a", catalog_config())
    identity = raw_sample().identity.as_dict()
    view.before_hello_ack(identity)
    event = dict(identity, event_version=1, event_seq=1, name="management", occurred_ns=1,
                 details=dict(path="/1/new-register", category="diagnostic"))
    assert view.management_event(event) == []
    assert view.adopt_status(dict(identity, connection="OP", devices=[], hardware_details=[], event_seq=2))["connection"] == "OP"
    first = view.take_buffered_alerts()
    assert len(first) == 1 and first[0]["details"]["decode_error"] == "unknown_management_path"
    assert view.management_event(dict(event, event_seq=3)) == []
    assert view.status()["management_decode_errors"] == 2
    assert view.samples([raw_sample()])[0]["ao_valid"]


@pytest.mark.parametrize("error", [KeyError("signed"), TypeError("unhashable path")])
def test_malformed_management_field_does_not_leave_adapter(monkeypatch, error):
    class BrokenField:
        def __init__(self, *_args, **_kwargs):
            pass

        def apply_event(self, event):
            raise error

        def snapshot(self, *, connected):
            return {}

    monkeypatch.setattr("viewer.native.service_view.NativeManagementCache", BrokenField)
    view = NativeServiceView("run-a", catalog_config())
    identity = raw_sample().identity.as_dict()
    view.before_hello_ack(identity)
    view.adopt_status(dict(identity, connection="OP", devices=[], hardware_details=[], event_seq=2))
    event = dict(identity, event_version=1, event_seq=3, name="management", occurred_ns=1,
                 details=dict(path=["not", "a field key"], category="diagnostic"))
    alert, = view.management_event(event)
    assert alert["details"]["decode_error"] == "invalid_management_event"
    assert view.status()["connection"] == "OP"


def test_actual_engine_wire_ordinary_current_and_safety_confirmation_are_consistent():
    default = Path(__file__).resolve().parents[1] / "build" / "native" / "Release" / "test_engine.exe"
    fixture = Path(os.environ.get("ETHERCAT_VIEWER_ENGINE_FIXTURE", default))
    if not fixture.is_file() and "ETHERCAT_VIEWER_ENGINE_FIXTURE" not in os.environ:
        pytest.skip("build test_engine.exe to run the native confirmation fixture")
    probe = subprocess.run([fixture, "--wire-fixture"], capture_output=True, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=True)
    views = []
    offset = 0
    catalog = {"ai": [], "ao": [{"id": "AO"}], "typed": []}
    while offset < len(probe.stdout):
        size, = struct.unpack_from("<I", probe.stdout, offset)
        end = offset+4+size
        body = probe.stdout[offset+4:end]
        seq = SAMPLE_HEADER.unpack_from(body)[7]
        sample = decode_sample(body, CycleIdentity("run", "bus", "wire", seq), (0, 1, 0))
        row = sample_view(sample, catalog, {}, 1)
        for field in ("output_confirmation", "ordinary_output_confirmation", "last_exchange_confirmation"):
            values = dict(row[field])
            for key in ("attempt_cycle", "last_ack_cycle", "safety_cycle"):
                if values[key] is not None:
                    values[key] = CycleIdentity(**values[key])
            assert OutputConfirmation(**values).as_dict() == row[field]
        views.append(row)
        offset = end

    first, next_cycle, lost, fault = views
    assert first["safety_receipt"]["state"] == "acknowledged" and first["safety_receipt"]["requested"] == [0.]
    assert next_cycle["safety_receipt"] is None and next_cycle["output_confirmation"]["safety_cycle"]["cycle_seq"] == 1
    assert lost["output_confirmation"]["state"] == "unknown" and lost["wkc"] == -1
    assert fault["ordinary_output_confirmation"]["state"] == "unknown"
    assert fault["ordinary_output_confirmation"]["last_ack"] == [1.]
    assert fault["last_exchange_confirmation"]["state"] == "acknowledged"
    assert fault["last_exchange_confirmation"]["requested"] == [-.5]
    assert fault["output_confirmation"]["state"] == "unknown" and fault["output_confirmation"]["last_ack"] == [-.5]
    assert fault["safety_receipt"]["wkc"] == 3 and fault["safety_receipt"]["requested"] == [-.5]
    match_frontend_contract(views)


def match_frontend_contract(views):
    """真实 C++ 模型帧经管理层、CSV 和扩展状态接口进入同一个 Vue 回放用例。"""
    import asyncio
    from test_bridge_integrity import bridge_with_cards
    from test_bridge_metadata import request
    from viewer.bridge import protocol
    from viewer.recording import csv_header, csv_rows

    captured = ",".join(csv_header(0, 1)) + "\n" + csv_rows(views, "offline-engine").replace("\r\n", "\n")
    shared = Path(__file__).parent / "frontend/receipt-sequence.csv"
    assert shared.read_text(encoding="utf-8") == captured

    async def check_status():
        bridge, (client,) = bridge_with_cards("extended")
        bridge.bus_id = "bus"
        client.card.config.update(ao=["ao0"], ao_writable=[False])
        for row in views:
            bridge.source_status = dict(row, connection="OP")
            bridge.last_source_ns = time.perf_counter_ns()
            reply = await request(client, protocol.STATUS)
            source = reply["source"]
            assert source["cycle_seq"] == row["cycle_seq"]
            assert source["output_confirmation"] == row["output_confirmation"]
            assert source["safety_receipt"] == row["safety_receipt"]
            # 历史目标和保护回执均不能把失效周期变成有效电压。
            assert reply["cards"][0]["physical_ao"] == row["ao"]

    asyncio.run(check_status())
