from copy import deepcopy

import pytest

from viewer.contracts import ContractError
from viewer.native.management import NativeManagementCache
from viewer.native.service_view import NativeServiceView
from viewer.pdo import raw_voltage
from viewer.settings import bus_defaults


def setup_cache():
    config = bus_defaults("bench")
    modules = [dict(id=key, kind=kind, name=model, position=p) for p, (key, kind, model) in enumerate(
        (("coupler", "coupler", "EK1100"), ("ai", "ai", "EL3104"), ("ao", "ao", "EL4134"),
         ("encoder", "counter", "EL5152"), ("rtd", "temperature", "EL3202")), 1)]
    config["topology"]["modules"] = modules
    config["channels"]["ao:AO1"] = dict(calibration=dict(enabled=True, gain=1, offset=.02))
    description = dict(
        devices=[dict(position=m["position"], module_id=m["id"], name=m["name"], state="0x08", al_status="0x0000")
                 for m in modules],
        hardware_details=[dict(m, sync_mode=1) for m in modules if m["kind"] != "coupler"],
        parameter_values={"ai/sync": "sm", "ao/sync": "sm", "hardware/sync": "sm", "modules/ai/filter": "off"},
    )
    return NativeManagementCache(config, description, run_id="run", connection_epoch="epoch"), config, description


def event(seq, category, field, path, p, address, sub, size, *, values=None, status="ok", part=0,
          count=1, raw=None, previous=None, previous_ns=None, parked=False, error=None):
    stamp = 1_000_000_000 + seq*10_000
    return dict(name="management", event_seq=seq, event_version=1, run_id="run", bus_id="bench",
                connection_epoch="epoch", occurred_ns=stamp+20, cycle_seq=seq*5,
                details=dict(category=category, field=field, path=path, position=p, address=address, sub=sub,
                             size=size, signed=field=="policy" and sub==0x13, part_index=part, part_count=count,
                             read_round=seq, status=status, error=error, value=raw, raw_value=raw, values=values,
                             last_success_values=values if status=="ok" else previous,
                             last_success_ns=stamp+10 if status=="ok" else previous_ns, maintenance_pending=parked,
                             queued_ns=stamp-5200, time_ns=stamp, device_ns=200, wait_ns=5000, total_ns=5200,
                             duration_ms=.001, freshness="fresh" if status=="ok" else "unknown"))


def test_interlock_proof_is_raw_calibrated_and_never_replaces_a_later_poll():
    cache, config, _ = setup_cache()
    config["faults"]["policies"]["bus"]["ao:AO1"] = dict(action="value", voltage=-.5)
    cache.update_config(config)
    path = "faults/policies/bus/ao:AO1"
    proof = {"ao:AO1": dict(time_ns=1_000_020_000, raw=raw_voltage(-.02) & 0xffff)}
    row, = cache.apply_substitute_reads(proof)
    assert row["value"] == dict(action="zero", voltage=0)
    saved = cache.snapshot()["parameter_readback"]
    assert saved["fields"][path]["last_success_ns"] == proof["ao:AO1"]["time_ns"]
    older = event(1, "parameter", "policy", path, 3, 0x8000, 0x13, 2,
                  part=1, count=2, values=[0, raw_voltage(-.52) & 0xffff])
    assert cache.apply_event(older) is None
    assert cache.apply_substitute_reads(proof) == []
    failure = event(3, "parameter", "policy", path, 3, 0x8000, 5, 1, status="error", count=2)
    assert cache.apply_event(failure)["status"] == "error"
    assert cache.apply_substitute_reads(proof) == []
    assert cache.snapshot()["parameter_readback"]["fields"][path]["status"] == "error"
    restored = {"ao:AO1": dict(time_ns=1_000_040_000, raw=raw_voltage(-.52) & 0xffff)}
    row, = cache.apply_substitute_reads(restored)
    assert row["value"] == dict(action="value", voltage=-.5)
    assert saved["values"][path]["action"] == "zero"
    assert cache.snapshot()["parameter_readback"]["values"][path]["action"] == "value"


def test_pending_grant_cannot_change_the_saved_policy_or_look_like_readback_drift():
    _, config, description = setup_cache()
    path = "faults/policies/bus/ao:AO1"
    configured = dict(action="value", voltage=-.5)
    config["faults"]["policies"]["bus"]["ao:AO1"] = configured
    view = NativeServiceView("run", config)
    scope = dict(run_id="run", bus_id="bench", connection_epoch="epoch")
    view.before_hello_ack(scope)
    current = dict(**scope, **description, connection="OP", event_seq=1, status_revision=1,
                   manual_zero_channels=["ao:AO1"], zero_interlock_pending=False)
    def proof(t, volts):
        return {"substitute_reads": {"ao:AO1": {"raw": raw_voltage(volts) & 0xffff, "time_ns": t}}}
    current["parameter_readback"] = proof(100, -.02)
    locked = view.adopt_status(current)["parameter_readback"]
    assert locked["effective_policies"]["ao:AO1"] == locked["values"][path] == {"action": "zero", "voltage": 0}
    assert view.management_event(event(2, "parameter", "policy", path, 3, 0x8000, 0x13, 2,
                                       values=[0, raw_voltage(-.02)&0xffff], part=1, count=2)) == []
    current.update(event_seq=3, status_revision=2, zero_interlock_pending=True)
    assert view.adopt_status(current)["parameter_readback"]["values"][path]["action"] == "zero"
    alert, = view.management_event(event(4, "parameter", "policy", path, 3, 0x8000, 5, 1,
                                         status="error", count=2))
    assert alert["message"] == "设备参数读取失败"
    current.update(event_seq=5, status_revision=3, manual_zero_channels=[], zero_interlock_pending=False,
                   parameter_readback=proof(2_000_000_000, -.52))
    active = view.adopt_status(current)["parameter_readback"]
    recovered, = view.take_buffered_alerts()
    assert recovered["message"] == "设备参数读取已恢复"
    assert recovered["details"]["occurred_ns"] == 2_000_000_000
    assert recovered["details"]["cycle_seq"] is None
    assert recovered["details"]["event_version"] == 1
    assert active["values"][path] == active["effective_policies"]["ao:AO1"] == configured
    assert locked["values"][path]["action"] == "zero"
    assert config["faults"]["policies"]["bus"]["ao:AO1"] == configured


def test_composites_use_all_native_parts_and_preserve_configured_zero_and_sync():
    cache, _, _ = setup_cache()
    early = cache.snapshot()
    assert early["parameter_readback"]["values"]["hardware/sync"] == "sm"
    path = "modules/ai/filter"
    result = cache.apply_event(event(1, "parameter", "ai_filter", path, 2, 0x8000, 6, 1,
                                     count=2, raw=1, status="partial", parked=True))
    assert result["value"] is None and result["last_success_value"] == "off"
    assert result["last_success_ns"] is None and result["maintenance_pending"]
    result = cache.apply_event(event(2, "parameter", "ai_filter", path, 2, 0x8000, 0x15, 2,
                                     count=2, part=1, raw=1, values=[1, 1]))
    assert result["value"] == "fir60" and result["raw_value"] == 1
    sync = event(3, "parameter", "sync", "ao/sync", 3, 0x1C32, 1, 2, raw=3, values=[3])
    cache.apply_event(sync)
    snap = cache.snapshot()
    assert snap["parameter_readback"]["values"]["hardware/sync"] == "mixed"
    assert snap["hardware_details"][1]["sync_mode"] == 3
    assert early["parameter_readback"]["values"][path] == "off" and early["hardware_details"][1]["sync_mode"] == 1
    raw_zero = raw_voltage(-.02) & 0xffff
    policy = event(4, "parameter", "policy", "faults/policies/bus/ao:AO1", 3, 0x8000, 0x13, 2,
                   count=2, part=1, raw=raw_zero, values=[0, raw_zero])
    assert cache.apply_event(policy)["value"] == {"action": "zero", "voltage": 0}
    watchdog = event(5, "parameter", "watchdog_ms", "modules/ao/watchdog_ms", 3, 0x0420, None, 2,
                     count=2, part=1, raw=[112, 23], values=[[194, 9], [112, 23]])
    assert cache.apply_event(watchdog)["value"] == 600


@pytest.mark.parametrize(("field", "module", "position", "sub", "width", "values", "expected"), [
    ("counter_modes", "encoder", 4, 3, 1, [1, 0], ["counter", "encoder"]),
    ("sensor_types", "rtd", 5, 0x19, 2, [6, 2], [6, 2]),
    ("wire_modes", "rtd", 5, 0x1A, 2, [0, 1], [0, 1]),
])
def test_missing_completion_can_be_recovered_as_last_success(field, module, position, sub, width, values, expected):
    cache, _, _ = setup_cache()
    path = f"modules/{module}/{field}"
    error = event(30, "parameter", field, path, position, 0x8000, sub, width,
                  count=2, status="error", error="邮箱超时", previous_ns=90000, previous=values)
    result = cache.apply_event(error)
    assert result["value"] is None and result["error"] == "邮箱超时"
    assert (result["last_success_value"], result["last_success_ns"]) == (expected, 90000)
    snap = cache.snapshot()["parameter_readback"]
    assert snap["values"][path] == expected and snap["fields"][path]["freshness"] == "stale"
    invalid = event(31, "parameter", field, path, position, 0x8010, sub, width,
                    count=2, part=1, raw=values[1], values=[values[0]])
    result = cache.apply_event(invalid)
    assert result["status"] == "error" and result["last_success_ns"] == 90000
    assert cache.snapshot()["parameter_readback"]["values"][path] == expected


def test_esc_state_counter_lifetime_and_stale_watchdog():
    cache, _, _ = setup_cache()
    def diag(seq, field, register, size, values, **kw):
        return cache.apply_event(event(seq, "diagnostic", field, "1/"+field, 1, register, None, size,
                                       values=[values] if values is not None else None, raw=values, **kw))
    al = event(1, "state", "al", "1/al", 1, 0x0130, None, 6, values=[[8, 0, 0, 0, 0, 0]])
    assert cache.apply_event(al)["op"]
    diag(2, "esc", 0, 8, [0x11, 0, 0, 0, 0, 0, 0, 0x0B])
    diag(3, "errors", 0x300, 14, [0]*8+[254, 0, 0, 0, 0, 0])
    first = cache.snapshot()
    diag(4, "errors", 0x300, 14, [0]*8+[255, 0, 0, 0, 0, 0])
    counts = cache.snapshot()["diagnostic"]["slaves"][0]["counter_changes"]["errors"]
    assert counts[8]["name"] == "forwarded_rx_error" and counts[8]["minimum_delta"] == 1
    assert counts[8]["saturated"] and counts[8]["delta"] is None
    assert first["diagnostic"]["slaves"][0]["counter_changes"]["errors"][8]["value"] == 254
    diag(5, "watchdog", 0x440, 4, [1, 255, 3, 2])
    assert cache.snapshot()["diagnostic"]["slaves"][0]["process_data_watchdog_status"] == "active_or_disabled"
    diag(6, "watchdog", 0x440, 4, None, status="error", error="超时")
    row = cache.snapshot()["diagnostic"]["slaves"][0]
    assert "process_data_watchdog_status" not in row and "watchdog" not in row["counter_changes"]
    assert row["fields"]["watchdog"]["last_success_value"] == [1, 255, 3, 2] and row["watchdog"] is None
    failed = event(7, "state", "al", "1/al", 1, 0x0130, None, 6, status="error", error="WKC")
    assert cache.apply_event(failed)["op"] is None
    assert cache.snapshot()["devices"][0]["state"] is None and first["devices"][0]["state"] == "0x08"


def test_epoch_order_and_layout_mismatches_cannot_overwrite_state():
    cache, config, desc = setup_cache()
    read = event(20, "parameter", "sync", "ai/sync", 2, 0x1C33, 1, 2, raw=0, values=[0])
    for key in ("run_id", "bus_id", "connection_epoch"):
        assert cache.apply_event(dict(read, **{key: "other"})) is None
    assert cache.apply_event(read)["value"] == "freerun"
    assert cache.apply_event(read) is None
    late = event(12, "parameter", "filter", "modules/rtd/filter", 5, 0x8000, 0x15, 2, raw=4, values=[4])
    assert cache.apply_event(late)["value"] == 4
    assert cache.snapshot()["management_status"]["parameter"]["event_seq"] == 20
    corrupted = deepcopy(late)
    corrupted["event_seq"] = 21
    corrupted["details"]["position"] = 4
    with pytest.raises(ContractError, match="layout"):
        cache.apply_event(corrupted)
    desc["parameter_readback"] = {"values": desc.pop("parameter_values"), "connected": True}
    fresh = NativeManagementCache(config, desc, run_id="run", connection_epoch="next")
    assert fresh.apply_event(read) is None
    config["hardware"]["period_ms"] = 5
    fresh.update_config(config)
    off = fresh.snapshot(connected=False)["parameter_readback"]
    assert not off["connected"] and off["values"]["hardware/period_ms"] == 5 and not off["fields"]


def test_sdo_diagnostic_partial_scope_and_blocked_maintenance():
    cache, _, _ = setup_cache()
    def counter(seq, status, value=None, parked=False):
        return cache.apply_event(event(seq, "diagnostic", "missed_events", "2/missed_events", 2, 0x1C33, 0x0B, 2,
                                       values=[value] if value is not None else None, status=status, parked=parked))
    counter(1, "needs_maintenance", parked=True)
    assert cache.snapshot()["diagnostic"]["needs_maintenance"] == 1
    counter(2, "ok", 5)
    assert cache.snapshot()["hardware_details"][0]["sync_counters"]["missed_events"] == 5
    counter(3, "unavailable")
    snap = cache.snapshot()
    assert not snap["diagnostic"]["needs_maintenance"]
    assert snap["hardware_details"][0]["sync_counters"]["missed_events"] is None


def test_invalid_device_mode_and_unknown_duration_preserve_evidence():
    cache, _, _ = setup_cache()
    bad = event(2, "parameter", "sync", "ai/sync", 2, 0x1C33, 1, 2, raw=99, values=[99])
    result = cache.apply_event(bad)
    assert result["status"] == "error" and result["value"] is None
    assert result["last_success_value"] == "sm" and result["last_success_ns"] is None
    snap = cache.snapshot()
    assert snap["parameter_readback"]["values"]["hardware/sync"] == "sm"
    assert snap["management_status"]["parameter"]["cycle_seq"] == bad["cycle_seq"]
    failure = event(3, "diagnostic", "lost_link", "1/lost_link", 1, 0x310, None, 4, status="error")
    failure["details"].update(device_ns=None, duration_ms=None)
    assert cache.apply_event(failure)["error"]
    assert cache.snapshot()["diagnostic"]["unknown_device_durations"] == 1


def test_deferred_summary_keeps_original_observation_and_cannot_mark_the_field_fresh():
    from viewer.native.service_view import NativeServiceView

    _, config, description = setup_cache()
    view = NativeServiceView("run", config)
    scope = dict(run_id="run", bus_id="bench", connection_epoch="epoch")
    view.before_hello_ack(scope)
    initial = dict(description, **scope, connection="OP", session=1, status_revision=1,
                   cycle_seq=1, ready=False, health="RECOVERING")
    view.adopt_status(initial)
    first = event(10, "state", "al", "1/al", 1, 0x0130, None, 6, status="deferred")
    first["details"].update(raw_wkc=1, raw_value=[8, 0, 0, 0, 0, 0], deadline_missed=True)
    view.management_event(first)

    # A newer status counts real attempts; it is not a new field observation.
    counters = dict(observed=19, reported=1, pending=18, unreported_at_rotation=0, coalesced=18)
    view.adopt_status(dict(initial, status_revision=2, cycle_seq=90,
                           management_deferred_events=counters))
    waiting = view.status()
    old_field = waiting["management_status"]["state"]
    assert waiting["management_deferred_events"] == counters
    assert old_field["time_ns"] == first["details"]["time_ns"]
    assert old_field["occurred_ns"] == first["occurred_ns"]
    assert old_field["status"] == "deferred" and old_field["op"] is None
    assert old_field["value"] is None and not waiting["ready"]

    closed = event(20, "state", "al", "1/al", 1, 0x0130, None, 6, status="deferred")
    summary = dict(count=18, first_cycle_seq=55, last_cycle_seq=100,
                   first_occurred_ns=first["occurred_ns"] + 1,
                   last_occurred_ns=closed["occurred_ns"], max_lateness_ns=800_000,
                   path="1/al", part_index=0, raw_wkc=1, deadline_missed=True)
    closed["details"].update(raw_wkc=1, raw_value=[8, 0, 0, 0, 0, 0],
                              deadline_missed=True, deferred_summary=[summary])
    view.management_event(closed)
    published = view.status()["management_status"]["state"]
    assert published["deferred_summary"] == [summary]
    assert published["cycle_seq"] == closed["cycle_seq"]
    assert published["time_ns"] == closed["details"]["time_ns"]
    assert published["op"] is None and published["freshness"] == "unknown"
    summary["count"] = -1
    assert view.status()["management_status"]["state"]["deferred_summary"][0]["count"] == 18
    assert old_field["time_ns"] == first["details"]["time_ns"]


def test_each_native_ao_accepts_sm2_registers_and_retains_failed_readback():
    _, config, desc = setup_cache()
    config["topology"]["modules"].append(dict(id="ao2", kind="ao", name="EL4134", position=6))
    desc["devices"].append(dict(position=6, module_id="ao2", name="EL4134"))
    desc["hardware_details"].append(dict(id="ao2", kind="ao", name="EL4134", position=6))
    cache = NativeManagementCache(config, desc, run_id="run", connection_epoch="epoch")
    # 原生 EVENT 的 0x0814..0x0816 分别是 SM2 控制、状态和激活字节。
    data = [100, 18, 1]
    for pos in (3, 6):
        read = event(pos, "diagnostic", "sm2_control", f"{pos}/sm2_control", pos, 0x0814, None, 3,
                     raw=data, values=[data])
        read["details"]["watchdog_readback"] = {"state": "enabled", "min_timeout_ns": 600000000}
        receipt = cache.apply_event(read)
        assert receipt["value"] == data and receipt["watchdog_readback"]["state"] == "enabled"
    snap = cache.snapshot()
    assert all(snap["diagnostic"]["slaves"][i]["sm2_control"] == data for i in (2, 5))
    failed = event(8, "diagnostic", "sm2_control", "3/sm2_control", 3, 0x0814, None, 3,
                   status="error", error="超时")
    assert cache.apply_event(failed)["last_success_value"] == data
    assert cache.snapshot()["diagnostic"]["slaves"][2]["sm2_control"] is None
    assert snap["diagnostic"]["slaves"][2]["sm2_control"] == data
    ai = event(9, "diagnostic", "sm2_control", "2/sm2_control", 2, 0x0814, None, 3, raw=data, values=[data])
    with pytest.raises(ContractError, match="unknown_management_path"):
        cache.apply_event(ai)
