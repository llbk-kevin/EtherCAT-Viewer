"""工作进程只控制自己的总线，发现阶段和计数握手使用测试硬件。"""
from copy import deepcopy
import json
import multiprocessing as mp
import os
from pathlib import Path
from queue import Queue
import time

import pytest

import viewer.worker as worker_module
from viewer.settings import validate_bus
from viewer.worker import Worker


class NativeHardware:
    signature = "two-stations"
    issues = []

    def __init__(self, interface, bus_id="", topology=None):
        self.interface = interface
        self.devices = [dict(name=name) for name in
                        ("EK1100", "EL3104", "EL4134", "EK1100", "EL3104", "EL4134", "EL5152", "EL3202")]
        self.channels = {
            "ai": [dict(id=f"{bus_id}/input-{n}", kind="voltage_input", unit="V") for n in range(8)],
            "ao": [dict(id=f"{bus_id}/output-{n}", kind="voltage_output", unit="V") for n in range(8)],
            "typed": [dict(id=f"{bus_id}/counter-1", kind="counter", unit="count"),
                      dict(id=f"{bus_id}/temperature-1", kind="temperature", unit="°C")],
        }
        self.fingerprint = self.signature
        self.topology = dict(channels=self.channels, devices=self.devices, fingerprint=self.fingerprint,
                             stations=[dict(id="station-a"), dict(id="station-b")], modules=[],
                             issues=list(self.issues), confirmed=False)
        self.mapping = dict(fingerprint=self.fingerprint)
        self.configured = self.exchanges = self.reads = 0
        self.expected, self.watchdog = 7, 600
        self.last_send_ns = self.last_receive_ns = 0
        self.parameter_values = {}
        self.typed_samples = []
        self.counters = {}
        self.current_count = 123
        self.closed = False

    def configure(self, config):
        assert config["topology"]["confirmed"]
        assert config["topology"]["fingerprint"] == self.fingerprint
        self.configured += 1

    def exchange(self, voltages):
        assert self.configured, "PREOP discovery must never exchange outputs"
        assert len(voltages) == 8
        self.exchanges += 1
        self.last_send_ns = time.perf_counter_ns()
        self.last_receive_ns = self.last_send_ns + 10000
        return self.expected

    def read(self):
        self.reads += 1
        for state in self.counters.values():
            if state["state"] == "pending" and self.reads >= state["complete_at"]:
                self.current_count = state["value"]
                state["state"] = "complete"
        self.typed_samples = [
            dict(self.channels["typed"][0], value=self.current_count, raw=self.current_count, valid=True, flags={}),
            dict(self.channels["typed"][1], value=None, raw=32767, valid=False, flags={"error": True}),
        ]
        return [0] * 8, [{} for _ in range(8)]

    def request_counter(self, channel_id, value):
        if channel_id != self.channels["typed"][0]["id"]:
            raise ValueError("不是计数通道")
        self.counters[channel_id] = dict(state="pending", value=value, complete_at=self.reads+2)

    def counter_status(self):
        return self.counters

    def cancel_counters(self, reason):
        for state in self.counters.values():
            if state["state"] == "pending":
                state.update(state="failed", error=reason)

    def check_op(self):
        return True

    def diagnostic_snapshot(self):
        return {}

    def parameter_poll_start(self):
        pass

    def parameter_poll_step(self):
        return None

    def close(self, safe=True):
        self.closed = True
        return bool(self.configured and safe)


@pytest.fixture
def worker(monkeypatch):
    monkeypatch.setattr(worker_module, "Hardware", NativeHardware)
    # Topology schema and physical PDO validation have their own tests.
    monkeypatch.setattr(worker_module, "validate", deepcopy)
    obj = Worker(Queue(), Queue(), Queue(), mp.Array("q", 2), mp.Event())
    obj.settings["id"] = "bus-a"
    obj.settings["name"] = "总线 A"
    return obj


def drain(worker):
    rows = []
    while not worker.events.empty():
        rows.append(worker.events.get_nowait())
    return rows


def command(worker, action, *, ident="request", **args):
    now = time.perf_counter_ns()
    worker.lease[:] = [1, now]
    worker.command(dict(id=ident, action=action, args=args, owner=1), now)
    return [r for r in drain(worker) if r.get("kind") == "result"]


def connect(worker):
    worker.scan("adapter-a")
    worker.confirm_topology(worker.topology["fingerprint"])
    worker.connect("adapter-a")
    worker.good_since = time.perf_counter_ns()-2_000_000_000
    drain(worker)


def test_scan_confirm_connect_keeps_discovery_out_of_output_cycle(worker):
    worker.scan("adapter-a")
    bus = worker.bus
    assert worker.connection == "REVIEW" and len(worker.devices) == 8
    worker.cycle(time.perf_counter_ns())
    assert bus.exchanges == bus.configured == 0
    with pytest.raises(ValueError, match="变化"):
        worker.confirm_topology("old-scan")
    checked = worker.confirm_topology(worker.topology["fingerprint"])
    assert checked["topology"]["confirmed"] and bus.configured == 0
    worker.connect("adapter-a")
    assert worker.connection == "OP" and worker.bus is bus and bus.configured == 1
    worker.cycle(time.perf_counter_ns())
    assert bus.exchanges == 1 and worker.expected == 7
    assert worker.values == [0] * 8 and worker.owners() == ["locked"] * 8


def test_confirm_topology_initializes_new_names_and_retains_existing_stable_ids(worker, monkeypatch):
    monkeypatch.setattr(worker_module, "validate", validate_bus)
    worker.scan("adapter-a")
    config = worker.confirm_topology(worker.topology["fingerprint"])
    counter = "bus-a/counter-1"
    temperature = "bus-a/temperature-1"
    assert config["channels"][counter] == config["channels"][temperature] == {"name": ""}
    worker.settings["channels"][counter]["name"] = "主轴"
    worker.settings["channels"][temperature]["name"] = "旧探头"

    class ChangedHardware(NativeHardware):
        signature = "updated-stations"

        def __init__(self, interface, bus_id="", topology=None):
            super().__init__(interface, bus_id, topology)
            self.channels["typed"][1] = dict(id=f"{bus_id}/temperature-2", kind="temperature", unit="°C")

    monkeypatch.setattr(worker_module, "Hardware", ChangedHardware)
    worker.scan("adapter-a")
    config = worker.confirm_topology(worker.topology["fingerprint"])
    assert config["channels"][counter] == {"name": "主轴"}
    assert config["channels"]["bus-a/temperature-2"] == {"name": ""}
    assert temperature not in config["channels"]
    assert worker.bus.exchanges == worker.bus.configured == 0


def test_connect_rejects_adapter_changed_after_scan(worker):
    worker.scan("adapter-a")
    worker.confirm_topology(worker.topology["fingerprint"])
    with pytest.raises(ValueError, match="网卡与本次扫描不一致"):
        worker.connect("adapter-b")
    assert worker.interface == "adapter-a" and worker.bus.configured == 0


def test_unknown_or_changed_topology_waits_for_review(worker, monkeypatch):
    connect(worker)
    worker.close_bus()
    worker.connection = "DISCONNECTED"
    monkeypatch.setattr(NativeHardware, "signature", "changed-order")
    worker.connect("adapter-a")
    assert worker.connection == "REVIEW" and worker.bus.configured == 0
    assert not worker.desired and not worker.reconnect_at
    worker.topology["issues"] = ["未知型号"]
    with pytest.raises(ValueError, match="未支持"):
        worker.confirm_topology("changed-order")


def test_stable_channel_and_epoch_are_required_for_web_output(worker):
    connect(worker)
    channel = worker.channels["ao"][5]["id"]
    old_epoch = worker.connection_epoch
    assert not command(worker, "arm", channel_ids=[channel], connection_epoch="expired")[0]["ok"]
    assert not command(worker, "arm", channel_ids=["bus-b/output-5"], connection_epoch=old_epoch)[0]["ok"]
    assert not command(worker, "arm", channels=[6])[0]["ok"]
    assert command(worker, "arm", channel_ids=[channel], connection_epoch=old_epoch) == []
    worker.cycle(time.perf_counter_ns())
    assert any(r.get("ok") for r in drain(worker))
    assert worker.web_channels == {5}
    worker.close_bus()
    worker.connection = "DISCONNECTED"
    worker.connect("adapter-a")
    assert worker.connection_epoch != old_epoch
    assert not command(worker, "set_output", channel_id=channel, connection_epoch=old_epoch, voltage=.5)[0]["ok"]
    assert worker.values == [0] * 8


def test_counter_ack_waits_for_handshake_and_temperature_keeps_invalid(worker):
    connect(worker)
    channel = worker.channels["typed"][0]["id"]
    assert command(worker, "encoder_preset", channel_id=channel, connection_epoch=worker.connection_epoch,
                   value=2147483600) == []
    first = worker.cycle(time.perf_counter_ns())
    assert not [r for r in drain(worker) if r.get("kind") == "result"]
    second = worker.cycle(time.perf_counter_ns())
    result = [r for r in drain(worker) if r.get("kind") == "result"]
    assert len(result) == 1 and result[0]["ok"]
    assert second["typed"][0]["value"] == 2147483600
    assert second["typed"][1]["value"] is None and second["typed"][1]["valid"] is False
    assert first["bus_id"] == second["bus_id"] == "bus-a"
    assert second["valid"] == [True] * 8 and worker.connection == "OP"
    command(worker, "zero")
    worker.cycle(time.perf_counter_ns())
    assert worker.bus.current_count == 2147483600


def test_global_zero_cancels_pending_counter_without_resetting_value(worker):
    connect(worker)
    channel = worker.channels["typed"][0]["id"]
    command(worker, "encoder_preset", channel_id=channel, connection_epoch=worker.connection_epoch, value=10)
    results = command(worker, "zero", ident="zero")
    assert len(results) == 1 and results[0]["id"] == "request" and not results[0]["ok"]
    worker.cycle(time.perf_counter_ns())
    assert worker.bus.current_count == 123 and not worker.pending_counters


def test_global_zero_cancels_pending_output_ack(worker):
    connect(worker)
    channel = worker.channels["ao"][1]["id"]
    command(worker, "arm", channel_ids=[channel], connection_epoch=worker.connection_epoch)
    cancelled = command(worker, "zero", ident="zero-request")
    assert len(cancelled) == 1 and cancelled[0]["id"] == "request" and not cancelled[0]["ok"]
    worker.cycle(time.perf_counter_ns())
    completed = [r for r in drain(worker) if r.get("kind") == "result"]
    assert len(completed) == 1 and completed[0]["id"] == "zero-request" and completed[0]["ok"]
    assert worker.owners() == ["locked"] * 8


def test_live_configuration_cannot_replace_hardware_identity(worker):
    connect(worker)
    for change in (lambda c: c.update(id="other-bus"),
                   lambda c: c["hardware"].update(interface="other-interface"),
                   lambda c: c["topology"].update(fingerprint="other-topology")):
        candidate = deepcopy(worker.settings)
        change(candidate)
        with pytest.raises(ValueError, match="身份或拓扑"):
            worker.runtime_config(candidate)
    assert worker.connection == "OP" and worker.settings["id"] == "bus-a"


def test_two_workers_have_independent_epochs_outputs_and_faults(worker):
    connect(worker)
    second = Worker(Queue(), Queue(), Queue(), mp.Array("q", 2), mp.Event())
    second.settings["id"] = "bus-b"
    connect(second)
    assert worker.connection_epoch != second.connection_epoch
    assert worker.channels["ao"][0]["id"] != second.channels["ao"][0]["id"]
    second.period_ms = 20
    worker.fault("总线 A 链路断开")
    sample = second.cycle(time.perf_counter_ns())
    assert worker.connection == "FAULT" and second.connection == "OP"
    assert sample["period_ms"] == 20 and sample["bus_id"] == "bus-b"


def run_test_worker(commands, events, telemetry, lease, stop, bus_id, period):
    """仅测试入口注入硬件替身，生产入口始终使用真实 Hardware。"""
    worker_module.Hardware = NativeHardware
    worker_module.validate = deepcopy
    worker = Worker(commands, events, telemetry, lease, stop)
    worker.settings["id"] = bus_id
    worker.settings["hardware"]["period_ms"] = period
    worker.period_ms = period
    worker.scan(bus_id)
    worker.confirm_topology(worker.topology["fingerprint"])
    worker.connect(bus_id)
    try:
        worker.run()
    finally:
        worker.lock()
        worker.close_bus()


def test_spawn_processes_keep_independent_schedules_and_stop_boundaries():
    context = mp.get_context("spawn")
    instances = []
    for bus_id, period in (("process-a", 10), ("process-b", 25)):
        commands, events, telemetry = context.Queue(8), context.Queue(64), context.Queue(32)
        lease, stop = context.Array("q", [1,time.perf_counter_ns()]), context.Event()
        process = context.Process(target=run_test_worker,
                                  args=(commands,events,telemetry,lease,stop,bus_id,period))
        instances.append(dict(process=process, commands=commands, events=events,
                              telemetry=telemetry, lease=lease, stop=stop))
        process.start()
    def next_packet(instance):
        for row in instances:
            row["lease"][:] = [1,time.perf_counter_ns()]
        return instance["telemetry"].get(timeout=5)
    try:
        packets = []
        for instance in instances:
            packet = next_packet(instance)
            while not packet["samples"]:
                packet = next_packet(instance)
            packets.append(packet)
        assert packets[0]["status"]["bus_id"] == "process-a"
        assert packets[1]["status"]["bus_id"] == "process-b"
        assert packets[0]["samples"][-1]["period_ms"] == 10
        assert packets[1]["samples"][-1]["period_ms"] == 25
        assert packets[0]["status"]["connection_epoch"] != packets[1]["status"]["connection_epoch"]
        instances[0]["commands"].put(dict(id="change-a",action="set_period",args=dict(period_ms=15),owner=1))
        deadline = time.monotonic()+3
        while time.monotonic() < deadline:
            changed = next_packet(instances[0])
            if changed["status"]["period_ms"] == 15:
                break
        assert changed["status"]["period_ms"] == 15
        assert next_packet(instances[1])["status"]["period_ms"] == 25
        instances[0]["stop"].set()
        instances[0]["process"].join(3)
        assert instances[0]["process"].exitcode == 0
        previous_seq = packets[1]["samples"][-1]["seq"]
        alive = next_packet(instances[1])
        while not alive["samples"] or alive["samples"][-1]["seq"] <= previous_seq:
            alive = next_packet(instances[1])
        assert instances[1]["process"].is_alive() and alive["status"]["connection"] == "OP"
    finally:
        for instance in instances:
            instance["stop"].set()
            instance["process"].join(3)
            if instance["process"].is_alive():
                instance["process"].terminate()
                instance["process"].join(2)
            for key in ("commands","events","telemetry"):
                instance[key].close()
                instance[key].cancel_join_thread()


def run_orphan_test_worker(outcome, ready, stop, cleaned):
    worker_module.Hardware = NativeHardware
    worker_module.validate = deepcopy
    context = mp.get_context("spawn")
    class PreparedWorker(Worker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.settings["id"] = "orphan-test"
            self.scan("adapter-a")
            self.confirm_topology(self.topology["fingerprint"])
            self.connect("adapter-a")
            self.values = [.5] * 8
            # 已锁定但仍持有网卡的进程也必须检测后端死亡。
            assert not self.owner and not self.bridge_generation
            ready.set()

        def close_bus(self, safe=True):
            if self.parent_lost:
                assert safe and self.values == [0.0] * 8
                hardware = self.bus
                result = super().close_bus(safe)
                assert hardware.closed
                return result
            return super().close_bus(safe)
    worker_module.Worker = PreparedWorker
    worker_module.console_message = lambda *_args: None
    worker_module.log_stop = lambda event, **data: Path(outcome).write_text(
        json.dumps(dict(event=event,**data)),encoding="utf-8")
    worker_module.run_worker(Queue(),Queue(),Queue(),context.Array("q",[1,time.perf_counter_ns()]),
                             stop,cleaned)


def run_abrupt_parent(outcome, ready, stop, cleaned):
    context = mp.get_context("spawn")
    child = context.Process(target=run_orphan_test_worker,args=(outcome,ready,stop,cleaned))
    child.start()
    if not ready.wait(8):
        stop.set()
        child.join(3)
        raise RuntimeError("测试通信进程启动超时")
    os._exit(23)


def test_spawn_worker_cleans_up_when_backend_parent_exits(tmp_path):
    context = mp.get_context("spawn")
    ready, stop, cleaned = context.Event(),context.Event(),context.Event()
    outcome = tmp_path/"orphan-cleanup.json"
    parent = context.Process(target=run_abrupt_parent,args=(str(outcome),ready,stop,cleaned))
    parent.start()
    try:
        parent.join(12)
        assert parent.exitcode == 23
        assert cleaned.wait(5), "后端异常退出后，通信进程必须自行清理"
        result = json.loads(outcome.read_text(encoding="utf-8"))
        assert result == dict(event="worker_stop",zero="confirmed",reason="parent_exit")
    finally:
        stop.set()
        if parent.is_alive():
            parent.terminate()
            parent.join(2)
