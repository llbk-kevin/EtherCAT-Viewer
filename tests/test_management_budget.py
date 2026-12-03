import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from test_hardware_settings import bus, defaults
from viewer.hardware_management import decode_counters
from viewer.worker import Worker


@pytest.fixture()
def hardware():
    device = bus()
    device.configure(defaults())
    return device


def observe_io(hardware, monkeypatch):
    calls = []
    for slave in hardware.master.slaves:
        for method in ("_fprd", "sdo_read"):
            original = getattr(slave, method)

            def read(*args, original=original, method=method, **kwargs):
                calls.append((method, *args))
                return original(*args, **kwargs)

            monkeypatch.setattr(slave, method, read)
    return calls


def test_state_deadline_is_retryable_and_op_check_reads_state_once(hardware, monkeypatch):
    reads = []
    monkeypatch.setattr(hardware.master, "read_state", lambda: reads.append(1))
    assert hardware.check_op() and reads == [1]
    slave = hardware.master.slaves[0]
    monkeypatch.setattr(slave, "_fprd", lambda *args: bytes([4, 0, 0, 0, 0x1B, 0]))
    calls = observe_io(hardware, monkeypatch)
    hardware.state_poll_start()
    first = hardware.state_poll_step(time.perf_counter_ns())
    assert (first["position"], first["status"], first["op"], first["device_ns"]) == (1, "deferred", None, 0)
    assert not calls
    hardware.state_poll_start()
    actual = hardware.state_poll_step(time.perf_counter_ns() + 10_000_000)
    assert len(calls) == 1
    assert (actual["position"], actual["status"], actual["op"], actual["al_status"]) == (1, "ok", False, 0x1B)
    assert hardware.devices[0]["state"] == "0x04"
    unknown = hardware.state_poll_step(time.perf_counter_ns() + 10_000_000)
    assert unknown["status"] == "error" and unknown["op"] is None
    assert hardware.devices[1]["state"] is None


def test_parameter_round_has_only_one_access_per_step(hardware, monkeypatch):
    calls = observe_io(hardware, monkeypatch)
    rows = []
    while True:
        before = len(calls)
        result = hardware.parameter_poll_step(time.perf_counter_ns() + 100_000_000)
        if result is None:
            break
        assert len(calls) == before + 1
        assert result["total_ns"] >= result["wait_ns"] + result["device_ns"]
        rows.append(result)
    for suffix in ("/filter", "/watchdog_ms", ":AO1"):
        field = [r for r in rows if r["path"].endswith(suffix)]
        assert [r["status"] for r in field] == ["partial", "ok"]
        assert field[0]["value"] is None
    assert hardware.parameter_values["modules/fixture-ao/watchdog_ms"] == 600


def test_blocking_sdo_waits_for_explicit_zero_maintenance(hardware, monkeypatch):
    calls = observe_io(hardware, monkeypatch)
    result = hardware.parameter_poll_step(time.perf_counter_ns() + 1_000_000)
    assert result["status"] == "needs_maintenance" and result["maintenance_pending"] and not calls
    assert result["expected_budget_ns"] == 22_000_000
    assert result["last_success_value"] == "sm" and result["freshness"] == "stale"
    # 其余 SDO 待维护时普通轮询仍能读 ESC 看门狗。
    while hardware.parameter_poll_step(time.perf_counter_ns() + 1_000_000):
        pass
    assert [c[1] for c in calls] == [0x0400, 0x0420]
    hardware.parameter_poll_start()
    wide = lambda: time.perf_counter_ns() + 100_000_000
    assert hardware.parameter_poll_step(wide())["sub"] is None
    assert not any(c[0] == "sdo_read" for c in calls)
    hardware.exchange([1, 0, 0, 0])
    with pytest.raises(ValueError, match="零值"):
        hardware.parameter_poll_step(wide(), maintenance=True)
    hardware.exchange(hardware.zero_values)
    short = hardware.parameter_poll_step(time.perf_counter_ns(), maintenance=True)
    assert short["status"] == "deferred" and short["device_ns"] == 0 and short["maintenance_pending"]
    result = hardware.parameter_poll_step(wide(), maintenance=True)
    assert (result["path"], result["status"], result["value"]) == ("fixture-ai/sync", "ok", "sm")
    assert not result["maintenance_pending"]
    assert [c[0] for c in calls].count("sdo_read") == 1


def test_failed_second_read_preserves_last_complete_value(hardware, monkeypatch):
    ai = hardware.ai_modules[0][0]
    last_success = hardware.management.queues["parameter"].success["modules/fixture-ai/filter"]
    ai.parameters[0x8000, 6] = 1
    original = ai.sdo_read

    def fail_code(index, sub, size):
        if (index, sub) == (0x8000, 0x15):
            raise TimeoutError("邮箱超时")
        return original(index, sub, size)

    monkeypatch.setattr(ai, "sdo_read", fail_code)
    hardware.master.sdo_read_timeout = 123456
    assert hardware.parameter_poll_step()["field"] == "sync"
    assert hardware.parameter_poll_step()["status"] == "partial"
    result = hardware.parameter_poll_step()
    assert result["status"] == "error" and result["freshness"] == "stale"
    assert result["value"] is None
    assert (result["last_success_ns"], result["last_success_value"]) == last_success
    assert hardware.parameter_values[result["path"]] == "off"
    assert hardware.master.sdo_read_timeout == 123456


def test_failed_maintenance_receipt_keeps_device_or_queued_last_success(hardware):
    worker = Worker.__new__(Worker)
    worker.bus, worker.settings = hardware, defaults()
    worker.parameter_readback = {"fields": {}, "values": {}}
    worker.parameter_failures, worker.parameter_drift = set(), set()
    worker.event = lambda *args, **kw: None
    path = "fixture-ai/sync"
    worker.parameter_result(dict(path=path, status="needs_maintenance", last_success_ns=10, last_success_value="sm"))
    error = dict(path=path, status="error", error="TimeoutError", value=None, time_ns=50, duration_ms=2)
    receipt = worker.parameter_result(error)
    assert receipt["error"] == "TimeoutError"
    assert (receipt["last_success_ns"], receipt["last_success_value"]) == (10, "sm")
    receipt = worker.parameter_result(dict(error, last_success_ns=40, last_success_value="dc"))
    assert (receipt["last_success_ns"], receipt["last_success_value"]) == (40, "dc")


def test_typed_readbacks_do_not_mix_online_and_maintenance_observations(hardware):
    while hardware.parameter_poll_step() is not None:
        pass
    values = {(0x8000, 3): 0, (0x8010, 3): 1, (0x8000, 0x19): 2, (0x8010, 0x19): 3,
              (0x8000, 0x1A): 0, (0x8010, 0x1A): 1, (0x8000, 0x15): 4}
    seen = []
    def read(index, sub, size):
        seen.append((index, sub))
        return values[index, sub].to_bytes(size, "little")

    encoder = SimpleNamespace(name="EL5152", sdo_read=read)
    rtd = SimpleNamespace(name="EL3202", sdo_read=read)
    hardware.master.slaves.extend([encoder, rtd])
    hardware.typed_modules = [[encoder, {"id": "enc", "kind": "counter"}, None],
                              [rtd, {"id": "rtd", "kind": "temperature"}, None]]
    hardware.parameter_poll_start()
    while True:
        step = hardware.parameter_poll_step()
        if step["path"] == "modules/rtd/sensor_types":
            break
    assert hardware.parameter_values["modules/enc/counter_modes"] == ["encoder", "counter"]
    assert step["status"] == "partial" and seen[-1] == (0x8000, 0x19)
    assert hardware.parameter_poll_step(time.perf_counter_ns())["status"] == "needs_maintenance"
    values[0x8000, 0x19] = 6
    partial = hardware.parameter_poll_step(time.perf_counter_ns() + 100_000_000, maintenance=True)
    assert partial["status"] == "partial" and partial["maintenance_pending"]
    assert seen[-1] == (0x8000, 0x19)
    complete = hardware.parameter_poll_step(time.perf_counter_ns() + 100_000_000, maintenance=True)
    assert not complete["maintenance_pending"]
    assert complete["value"] == [6, 3] and seen[-1] == (0x8010, 0x19)
    while hardware.parameter_poll_step() is not None:
        pass
    assert hardware.parameter_values["modules/rtd/wire_modes"] == [0, 1]
    assert hardware.parameter_values["modules/rtd/filter"] == 4


def test_register_read_latency_and_snapshot_publication(hardware, monkeypatch):
    clock = [time.perf_counter_ns()]
    monkeypatch.setattr(time, "perf_counter_ns", lambda: clock[0])
    slave = hardware.master.slaves[0]
    def delayed(address, size, timeout):
        assert timeout == 500
        clock[0] += 750_000
        return bytes([8, 0, 0, 0, 0, 0]) if address == 0x130 else bytes(size)

    monkeypatch.setattr(slave, "_fprd", delayed)
    hardware.diagnostic_poll_start()
    before = hardware.diagnostic_cached()
    clock[0] += 300_000
    result = hardware.diagnostic_poll_step(clock[0] + 600_000)
    assert result["status"] == "ok" and result["deadline_missed"]
    assert (result["wait_ns"], result["device_ns"], result["total_ns"]) == (300_000, 750_000, 1_050_000)
    after = hardware.diagnostic_cached()
    assert before["slaves"][0]["al_state"] is None and before["slaves"][0]["fields"] == {}
    assert after["slaves"][0]["al_state"] == 8
    assert before["pending"] == after["pending"] + 1


def test_esc_blocks_decode_distinct_counters_and_keep_last_success(hardware, monkeypatch):
    slave = hardware.master.slaves[0]
    regs = {
        0x0130: bytes([8, 0, 0, 0, 0, 0]), 0: bytes([0x11, 0, 0, 0, 0, 0, 0, 0x0B]),
        0x0300: bytes(range(14)), 0x0310: bytes([5, 0, 0, 0]), 0x0440: bytes([1, 0xFF, 200, 255]),
    }
    def read(address, size, timeout):
        if address in regs and regs[address] is None:
            raise TimeoutError()
        return regs.get(address, bytes(size))

    monkeypatch.setattr(slave, "_fprd", read)
    first = hardware.diagnostic_snapshot()["slaves"][0]
    errors = first["counter_changes"]["errors"]
    assert [(r["register"], r["name"], r["port"]) for r in errors[8:10]] == [
        (0x308, "forwarded_rx_error", 0), (0x309, "forwarded_rx_error", 1)]
    assert errors[10]["availability"] == "unsupported" and errors[10]["value"] is None
    assert [r["name"] for r in errors[12:]] == ["processing_unit_error", "pdi0_error"]
    assert first["process_data_watchdog_status"] == "active_or_disabled"
    assert [r["register"] for r in first["counter_changes"]["watchdog"]] == [0x442, 0x443]
    regs[0x0310] = None
    regs[0x0440] = bytes([0, 0, 255, 255])
    second = hardware.diagnostic_snapshot()["slaves"][0]
    assert second["lost_link"] is None and second["fields"]["lost_link"]["last_success_value"][0] == 5
    assert second["process_data_watchdog_status"] == "expired"
    exhausted = second["counter_changes"]["watchdog"]
    assert [r["delta"] for r in exhausted] == [None, None]
    assert [r["minimum_delta"] for r in exhausted] == [55, 0]
    regs[0x0310] = bytes([2, 0, 0, 0])
    loss = hardware.diagnostic_snapshot()["slaves"][0]["counter_changes"]["lost_link"][0]
    assert loss["state"] == "decreased" and loss["reset_suspected"] and loss["delta"] is None
    assert loss["previous_ns"] == first["fields"]["lost_link"]["time_ns"]
    assert loss["previous"] == 5


def test_unverified_register_support_cannot_report_zero_errors():
    for esc in (None, [0x12, 0, 0, 0, 0, 0, 0, 0x0B]):
        counters = decode_counters("errors", [0]*14, None, 1, None, esc)
        assert all(r["value"] is None for r in counters[12:])


def test_management_and_pdo_share_the_owner_thread(hardware):
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pytest.raises(RuntimeError, match="通信线程"):
            executor.submit(hardware.parameter_poll_step).result()
        with pytest.raises(RuntimeError, match="通信线程"):
            executor.submit(hardware.exchange, hardware.zero_values).result()


def test_exchange_evidence_is_per_attempt(hardware, monkeypatch):
    assert hardware.exchange(hardware.zero_values) == hardware.expected
    assert hardware.last_zero_ack
    def fail():
        raise RuntimeError("发送调用失败")
    monkeypatch.setattr(hardware.master, "send_processdata", fail)
    with pytest.raises(RuntimeError, match="发送"):
        hardware.exchange(hardware.zero_values)
    assert hardware.last_send_ns and hardware.last_receive_ns is None
    assert hardware.last_wkc is None and not hardware.last_zero_ack
