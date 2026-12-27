from queue import Empty, Queue
from collections import OrderedDict
from pathlib import Path
import asyncio
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest

from viewer.contracts import ContractError, CycleIdentity, FrameKind
from viewer.native.service_runtime import NativeRuntime
from viewer.native.transport import NativeSample, RingStats, SampleConnection, SampleError, SampleHealth, SampleReceipt
from viewer.settings import bus_defaults


class FakeProcess:
    pid = 31337

    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        return self.returncode

    def terminate(self):
        self.returncode = 1


class FakeTransport:
    def __init__(self, process):
        self.process = process
        self.inbound = Queue()
        self.raw = Queue()
        self.connected = Event()
        self.closed = False
        self.shutdown_sent = False
        self.dropped_samples = self.rollover_discarded_samples = 0
        self.emergency_acknowledged = 0
        self.current_scope = "test-run", "test-bus", "test-run"
        self.generation = 1
        self.leases = []
        self.sent = []
        self.rotate_next = False
        self.callback = None
        self.tail = None
        self.defer_result = set()
        self.ledger = {}
        self.queries = []
        self.queried_states = {}
        self.stall_pipe = False
        self.pipe_entered, self.pipe_release = Event(), Event()
        self.stall_samples = False
        self.samples_entered, self.samples_release = Event(), Event()
        self.sample_reads = 0
        self.retired_stats = []
        self.retire_after_read = None
        self.last_active_seq = 0

    def open(self, token, run_id, bus_id, *, before_hello_ack, write_generation, progress_ns, **kwargs):
        self.generation = write_generation
        self.callback = before_hello_ack
        self.callback(self.scope_dict())
        self.status(1)
        self.connected.set()
        return self

    def scope_dict(self, scope=None):
        return dict(zip(("run_id", "bus_id", "connection_epoch"), scope or self.current_scope))

    def status(self, sequence):
        state = dict(self.scope_dict(), connection="DISCONNECTED", health="NORMAL", ready=False,
                     session=0, event_seq=sequence, output_generation_floor=0)
        self.inbound.put((FrameKind.EVENT, dict(self.scope_dict(), name="status", details=state)))

    def read_messages(self, timeout, limit):
        if self.stall_pipe:
            self.pipe_entered.set()
            self.pipe_release.wait(4)
        try:
            return [self.inbound.get(timeout=timeout)]
        except Empty:
            return []

    def wait_samples(self, timeout):
        time.sleep(timeout)
        return False

    def read_samples(self, limit, expected_counts_by_scope):
        self.sample_reads += 1
        if self.stall_samples:
            self.samples_entered.set()
            self.samples_release.wait(4)
        if self.current_scope not in expected_counts_by_scope:
            return []
        try:
            sample = self.raw.get_nowait()
        except Empty:
            return []
        assert expected_counts_by_scope[sample.scope] == (0, 0, 0)
        if self.retire_after_read is not None and sample.scope == self.retire_after_read.scope:
            self.retired_stats.append(self.retire_after_read)
            self.retire_after_read = None
        if sample.scope == self.current_scope:
            self.last_active_seq = sample.cycle_seq
        return [sample]

    def retired_ring_stats(self):
        return tuple(self.retired_stats)

    def ring_stats(self):
        seq = self.last_active_seq
        return RingStats(self.current_scope, seq, seq, seq, 0)

    def heartbeat(self, generation, progress):
        self.generation = generation
        self.leases.append(progress)

    def emergency(self):
        self.emergency_acknowledged += 1
        return self.emergency_acknowledged

    def send_command(self, command, timeout):
        if self.rotate_next:
            self.rotate_next = False
            scope = self.current_scope[:2] + ("new-epoch",)
            self.callback(self.scope_dict(scope))
            self.current_scope = scope
            self.status(1)
            raise ContractError("stale_epoch")
        assert self.current_scope[2] == command.connection_epoch
        assert self.generation == command.write_generation
        self.sent.append(command)
        data = dict(self.scope_dict(), connection="DISCONNECTED", health="NORMAL", ready=False,
                    session=0, event_seq=1, output_generation_floor=0)
        key = command.connection_epoch, command.command_id
        body = dict(ok=True, error=None, outcome="completed", result=data)
        self.ledger[key] = body
        if key not in self.defer_result:
            self.inbound.put((FrameKind.RESULT, dict(self.scope_dict(), command_id=command.command_id, state="final", result=body)))

    def query(self, command_id, timeout, *, connection_epoch):
        key = connection_epoch, command_id
        self.queries.append(key)
        state = self.queried_states.get(key, "final")
        body = (self.ledger.get(key, dict(ok=False, error="unknown_id", outcome="rejected", result=None))
                if state == "final" else None)
        self.inbound.put((FrameKind.RESULT, dict(self.scope_dict(), connection_epoch=connection_epoch,
                                               command_id=command_id, state=state, result=body)))

    def stop(self):
        if self.shutdown_sent:
            return
        self.shutdown_sent = True
        if self.tail is not None:
            self.raw.put(self.tail)
        data = dict(self.scope_dict(), reason="requested", zero_acknowledged=True, protection={"state": "acknowledged"})
        self.inbound.put((FrameKind.EVENT, dict(self.scope_dict(), name="shutdown", event_version=1, event_seq=3,
                                              cycle_seq=1, occurred_ns=time.perf_counter_ns(), details=data)))
        self.process.returncode = 0

    def close(self):
        self.closed = True


def setup_runtime(tmp_path):
    executable = tmp_path / "含 空格" / "ethercat-core.exe"
    executable.parent.mkdir()
    executable.touch()
    executable.with_name("viewer-atomic.dll").touch()
    process = FakeProcess()
    transport = FakeTransport(process)
    launch = []

    def spawn(args, **kwargs):
        launch.append((args, kwargs))
        return process

    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=executable,
                            process_factory=spawn, transport_factory=transport.open,
                            shutdown_log=tmp_path/"logs"/"backend-shutdown.jsonl")
    runtime.heartbeat(1, time.perf_counter_ns())
    runtime.start()
    assert runtime.is_alive() and transport.connected.wait(1)
    return runtime, transport, launch


def request(runtime, action, sequence, *, generation=1, emergency=0, **args):
    return dict(id=f"http-{sequence}", run_id=runtime.run_id, bus_id=runtime.bus_id,
                connection_epoch=runtime.current_scope[2], command_id=sequence, action=action, args=args,
                write_generation=generation, emergency_seq=emergency, deadline_ns=time.perf_counter_ns()+2_000_000_000)


def wait_until(check, timeout=1):
    deadline = time.monotonic()+timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(.005)
    return False


def test_runtime_launches_one_native_process_routes_results_and_drains_shutdown(tmp_path):
    runtime, transport, launch = setup_runtime(tmp_path)
    try:
        assert runtime.pid == 31337 and len(launch) == 1
        args, _ = launch[0]
        assert Path(args[0]).name == "ethercat-core.exe" and Path(args[0]).parent.name == "含 空格"
        assert args[args.index("--bus-id")+1] == "test-bus"
        runtime.submit(request(runtime, "configure", 1, config=bus_defaults("test-bus", "保存配置")))
        answer = runtime.results.get(timeout=1)
        assert answer["id"] == "http-1" and answer["ok"]
        assert answer["result"]["run_id"] == "test-run"
        ticket = runtime.emergency()
        assert wait_until(lambda: runtime.emergency_acknowledged == ticket)
        assert runtime.output_generation_floor == 1
        now = time.perf_counter_ns()
        runtime.heartbeat(2, now)
        runtime.submit(request(runtime, "web_presence", 2, generation=2, emergency=ticket, present=True))
        assert runtime.results.get(timeout=1)["ok"]
        assert transport.sent[-1].write_generation == 2
    finally:
        runtime.stop()
        runtime.join(2)
    assert not runtime.is_alive() and runtime.exitcode == 0 and transport.closed
    assert runtime.shutdown_record["zero_acknowledged"] and not runtime.fatal_error
    assert runtime.events.get(timeout=1)["kind"] == "diagnostic"


def test_only_protection_is_rebased_after_a_prewrite_scope_change(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        transport.rotate_next = True
        runtime.submit(request(runtime, "set_output", 1, channel=1, voltage=.25))
        rejected = runtime.results.get(timeout=1)
        assert not rejected["ok"] and rejected["error"] == "stale_epoch" and not transport.sent

        transport.rotate_next = True
        # This second run changes the scope again inside send_command before it copies bytes.
        transport.current_scope = "test-run", "test-bus", "test-run"
        runtime.submit(request(runtime, "disconnect", 2))
        answer = runtime.results.get(timeout=1)
        assert answer["ok"] and answer["id"] == "http-2" and answer["connection_epoch"] == "new-epoch"
        assert [cmd.action for cmd in transport.sent] == ["disconnect"]
    finally:
        runtime.stop()
        runtime.join(2)


def test_automatic_lease_renewal_ceases_when_the_pipe_does_not_progress(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.native.service_runtime._IO_HEALTH_NS", 100_000_000)
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        assert wait_until(lambda: len(transport.leases) > 0)
        transport.stall_pipe = True
        assert transport.pipe_entered.wait(1)
        deadline = time.monotonic()+.18
        while time.monotonic() < deadline:
            runtime.heartbeat(1, time.perf_counter_ns())
            time.sleep(.005)
        last = transport.leases[-1]
        for _ in range(4):
            runtime.heartbeat(1, time.perf_counter_ns())
            time.sleep(.01)
        assert transport.leases[-1] == last
    finally:
        transport.stall_pipe = False
        transport.pipe_release.set()
        runtime.stop()
        runtime.join(2)


def test_successful_empty_pipe_polls_keep_lease_during_three_second_setup(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        deadline = time.monotonic()+3.2
        while time.monotonic() < deadline:
            runtime.heartbeat(1, time.perf_counter_ns())
            time.sleep(.01)
        assert len(transport.leases) > 10
        assert time.perf_counter_ns()-transport.leases[-1] < 200_000_000
    finally:
        runtime.stop()
        runtime.join(2)


def test_query_does_not_consume_full_native_ledger_and_delivers_both_waiters(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        epoch = runtime.current_scope[2]
        key = epoch, 1
        transport.defer_result.add(key)
        runtime.submit(request(runtime, "web_presence", 1, present=True))
        assert wait_until(lambda: key in transport.ledger)
        for number in range(2, 257):
            transport.ledger[(epoch, number)] = transport.ledger[key]
        transport.queried_states[key] = "started"
        runtime.submit(request(runtime, "command_result", 257, command_id=1, connection_epoch=epoch))
        started = runtime.results.get(timeout=1)
        assert started["id"] == "http-257" and started["result"] == {"state": "started", "response": None}
        transport.queried_states[key] = "final"
        runtime.submit(request(runtime, "command_result", 258, command_id=1, connection_epoch=epoch))
        original = runtime.results.get(timeout=1)
        query = runtime.results.get(timeout=1)
        assert original["id"] == "http-1" and original["ok"]
        assert query["id"] == "http-258" and query["result"] == {"state": "final", "response": original}
        assert len(transport.ledger) == 256 and key in transport.ledger
        assert transport.queries == [key, key] and [command.action for command in transport.sent] == ["web_presence"]
    finally:
        runtime.stop()
        runtime.join(2)


def test_query_preserves_scan_evidence_without_mixing_it_into_status(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        epoch = runtime.current_scope[2]
        identity = transport.scope_dict()
        evidence = dict(identity, setup_operation="scan", access_errors=[
            dict(operation="SDO read", position=2, index=0x1A02, sub=7, raw_wkc=0),
        ])
        transport.ledger[epoch, 1] = dict(ok=True, outcome="completed", error=None, setup_evidence=evidence,
                                         result=dict(identity, connection="REVIEW", event_seq=2))
        runtime.submit(request(runtime, "command_result", 2, command_id=1, connection_epoch=epoch))
        answer = runtime.results.get(timeout=1)
        assert answer["result"]["state"] == "final"
        response = answer["result"]["response"]
        assert response["setup_evidence"] == evidence
        assert response["result"]["connection"] == runtime.view.status()["connection"] == "REVIEW"
        for snapshot in (response["result"], runtime.view.status()):
            assert "setup_evidence" not in snapshot and "access_errors" not in snapshot
    finally:
        runtime.stop()
        runtime.join(2)


@pytest.mark.parametrize("rejected", [False, True])
def test_http_scan_ledger_keeps_native_setup_receipt(tmp_path, monkeypatch, rejected):
    from fastapi import HTTPException, Request
    from viewer.buses import BusManager
    from viewer.requests import RequestLedger
    from viewer.server import Command, Service, command_result, commands

    runtime, transport, _ = setup_runtime(tmp_path)
    original_send = transport.send_command

    def scan_reply(command, timeout):
        if command.action != "scan":
            return original_send(command, timeout)
        scope = transport.current_scope[:2] + ("scanned-epoch",)
        identity = transport.scope_dict(scope)
        transport.callback(identity)
        transport.current_scope = scope
        evidence = dict(identity, setup_operation="scan", access_errors=[
            dict(operation="SDO read", position=2, index=0x1A02, sub=7, raw_wkc=0),
        ])
        snapshot = None if rejected else dict(identity, connection="REVIEW", event_seq=2, session=0)
        body = dict(ok=not rejected, outcome="rejected" if rejected else "completed",
                    error="object access failed" if rejected else None, result=snapshot, setup_evidence=evidence)
        key = command.connection_epoch, command.command_id
        transport.ledger[key] = body
        transport.inbound.put((FrameKind.RESULT, dict(identity, connection_epoch=key[0],
                                                      command_id=key[1], state="final", result=body)))

    def attach_worker(service):
        service.worker = runtime
        service.run_id = runtime.run_id
        service.command_seq = 0
        for name in ("commands", "events", "telemetry", "source", "results"):
            setattr(service, name, getattr(runtime, name))

    monkeypatch.setattr(transport, "send_command", scan_reply)
    monkeypatch.setattr(Service, "start_worker", attach_worker)
    monkeypatch.setattr("viewer.buses.check_adapter", lambda _: None)

    async def scenario():
        manager = BusManager.__new__(BusManager)
        manager.http_requests = RequestLedger()
        manager.lock = asyncio.Lock()
        manager.known_sessions = {"page"}
        settings = SimpleNamespace(data=bus_defaults(runtime.bus_id, "测试"), error=None)
        journal = SimpleNamespace(error="", persistence_error="", log=lambda *a, **kw: None, list=lambda **kw: [])
        service = Service(settings=settings, journal=journal, hub=manager)
        manager.runtimes = {runtime.bus_id: service}
        service.clients = {"page": asyncio.Queue(maxsize=2)}
        service.controller = "page"
        incoming = Request(dict(type="http", query_string=b"bus_id=test-bus",
                                app=SimpleNamespace(state=SimpleNamespace(service=manager)),
                                headers=[(b"host", b"localhost"), (b"origin", b"http://localhost"),
                                         (b"x-viewer-session", b"page")]))
        old_scope = runtime.current_scope
        scan = Command(id="scan-id", sequence=1, action="scan",
                       args=dict(bus_id=runtime.bus_id, connection_epoch=old_scope[2], interface="adapter"))
        pump = asyncio.create_task(service.pump())
        try:
            if rejected:
                with pytest.raises(HTTPException) as found:
                    await asyncio.wait_for(commands(scan, incoming), 2)
                assert found.value.status_code == 409
                receipt = found.value.detail["receipt"]
                lookup = await command_result(scan.id, incoming)
                assert lookup == dict(state="failed", error=found.value.detail)
                assert receipt["outcome"] == "rejected"
            else:
                answer = await asyncio.wait_for(commands(scan, incoming), 2)
                receipt = answer["receipt"]
                assert await command_result(scan.id, incoming) == dict(state="complete", response=answer)
                assert answer["result"]["connection"] == "REVIEW"
                assert "setup_evidence" not in answer["result"] and "access_errors" not in answer["result"]
            assert receipt["connection_epoch"] == old_scope[2]
            evidence = receipt["setup_evidence"]
            assert evidence["connection_epoch"] == "scanned-epoch"
            assert evidence["access_errors"][0]["raw_wkc"] == 0
            for snapshot in (service.status, runtime.view.status()):
                assert "setup_evidence" not in snapshot and "access_errors" not in snapshot
        finally:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        runtime.stop()
        runtime.join(2)


def plain_sample(scope, seq):
    now = time.perf_counter_ns()
    return NativeSample(identity=CycleIdentity(*scope, seq), scheduled_seq=seq, missed_slots=0, planned_ns=now,
                        send_ns=now, receive_ns=now, finished_ns=now, published_ns=now,
                        last_ack_seq=seq, dc_time_ns=None, wkc=3, expected_wkc=3,
                        health=SampleHealth.HEALTHY, connection=SampleConnection.OPERATIONAL,
                        error=SampleError.NONE, output=SampleReceipt.ACKNOWLEDGED, safety=SampleReceipt.NOT_REQUESTED,
                        safety_cycle_seq=None, period_ns=1_000_000, interval_ns=1_000_000, parsing_ns=0,
                        management_ns=0, command_ns=0, safety_attempted=False, safety_send_ns=0,
                        safety_receive_ns=0, safety_wkc=None, ai=(), ao=(), typed=())


def test_retired_ring_samples_go_to_history_and_stop_drains_final_current_rows(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        old = transport.current_scope
        new = old[:2] + ("new-epoch",)
        transport.callback(transport.scope_dict(new))
        transport.current_scope = new
        transport.status(2)
        transport.raw.put(plain_sample(old, 7))
        transport.raw.put(plain_sample(new, 1))
        transport.tail = plain_sample(new, 2)
        assert wait_until(transport.raw.empty)
    finally:
        runtime.stop()
        runtime.join(2)

    def packets(queue):
        while not queue.empty():
            yield queue.get_nowait()

    packets_for_history = [p for p in packets(runtime.telemetry) if p["samples"]]
    assert any(p["scope"] == old and p["retired"] and p["samples"][0]["cycle_seq"] == 7 for p in packets_for_history)
    assert [row["cycle_seq"] for p in packets_for_history if p["scope"] == new for row in p["samples"]] == [1, 2]
    assert all(p["scope"] == new for p in packets(runtime.source) if p["samples"])


def test_retired_tail_precedes_new_samples_even_at_telemetry_batch_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.native.service_runtime._MAX_TELEMETRY_SAMPLES", 2)
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    old = transport.current_scope
    new = old[:2] + ("new-epoch",)
    runtime._before_hello_ack(transport.scope_dict(old))
    runtime._before_hello_ack(transport.scope_dict(new))
    transport.current_scope = new
    telemetry = OrderedDict()

    runtime._stage([plain_sample(old, 7)], telemetry)
    assert runtime.telemetry.empty()
    runtime._stage([plain_sample(new, 1), plain_sample(new, 2)], telemetry)

    ending = runtime.telemetry.get_nowait()
    starting = runtime.telemetry.get_nowait()
    assert ending["retired"] and ending["scope"] == old and ending["samples"][0]["cycle_seq"] == 7
    assert not starting["retired"] and starting["scope"] == new
    assert [sample["cycle_seq"] for sample in starting["samples"]] == [1, 2]


@pytest.mark.parametrize("connection", ["REVIEW", "FAULT"])
def test_retirement_marker_follows_old_tail_without_new_pdo_even_after_queue_full(tmp_path, connection):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    runtime.telemetry = Queue(1)
    old = transport.current_scope
    new = old[:2] + ("new-epoch",)
    runtime._before_hello_ack(transport.scope_dict(old))
    runtime._before_hello_ack(transport.scope_dict(new))
    transport.current_scope = new
    runtime.view.adopt_status(dict(transport.scope_dict(), connection=connection, event_seq=1))
    telemetry = OrderedDict()
    runtime.telemetry.put_nowait({"filler": True})
    transport.retire_after_read = RingStats(old, 7, 7, 7, 0)
    transport.raw.put(plain_sample(old, 7))

    assert runtime._read_and_stage(telemetry) == 1
    assert runtime.telemetry.get_nowait() == {"filler": True}
    assert runtime._read_and_stage(telemetry) == 0
    ending = runtime.telemetry.get_nowait()
    assert ending["retired_scope_drained"] == "complete" and ending["scope"] == old and ending["retired"]
    assert [sample["cycle_seq"] for sample in ending["samples"]] == [7]
    runtime._flush_telemetry(telemetry)
    status = runtime.telemetry.get_nowait()
    assert status["scope"] == new and status["samples"] == [] and status["status"]["connection"] == connection
    assert runtime._read_and_stage(telemetry) == 0 and runtime.telemetry.empty()


def test_discarded_retired_ring_is_marked_missing(tmp_path):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    old = transport.current_scope
    runtime._before_hello_ack(transport.scope_dict())
    transport.current_scope = old[:2] + ("new-epoch",)
    runtime._before_hello_ack(transport.scope_dict())
    transport.retired_stats.append(RingStats(old, 7, 5, 8, 1))
    assert runtime._read_and_stage(OrderedDict()) == 0
    mark = runtime.telemetry.get_nowait()
    assert mark["retired_scope_drained"] == "missing" and mark["samples"] == []
    assert mark["retired_tail"] == {"ring_drops": 1, "unread_slots": 2, "telemetry_drops": 0}


def test_retirement_marker_counts_previous_telemetry_queue_loss(tmp_path):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    runtime.telemetry = Queue(1)
    old = transport.current_scope
    runtime._before_hello_ack(transport.scope_dict())
    runtime.telemetry.put_nowait({"filler": True})
    runtime._publish_telemetry(old, runtime.view.samples([plain_sample(old, 1)]))
    assert runtime.telemetry.get_nowait() == {"filler": True}

    transport.current_scope = old[:2] + ("new-epoch",)
    runtime._before_hello_ack(transport.scope_dict())
    transport.retired_stats.append(RingStats(old, 1, 1, 1, 0))
    assert runtime._read_and_stage(OrderedDict()) == 0
    marker = runtime.telemetry.get_nowait()
    assert marker["retired_scope_drained"] == "missing"
    assert marker["retired_tail"] == {"ring_drops": 0, "unread_slots": 0, "telemetry_drops": 1}


@pytest.mark.parametrize("terminal", ["FAULT", "DISCONNECTED"])
def test_same_scope_terminal_status_waits_for_last_pdo_watermark(tmp_path, terminal):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    scope = transport.current_scope
    identity = transport.scope_dict()
    runtime._before_hello_ack(identity)
    telemetry = OrderedDict()
    runtime.view.adopt_status(dict(identity, connection="DISCONNECTED", cycle_seq=0, event_seq=1))
    assert runtime._read_and_stage(telemetry) == 0 and runtime.telemetry.empty()

    runtime.view.adopt_status(dict(identity, connection="OP", cycle_seq=21, event_seq=2, devices=[], hardware_details=[]))
    transport.raw.put(plain_sample(scope, 21))
    assert runtime._read_and_stage(telemetry) == 1
    runtime.view.adopt_status(dict(identity, connection=terminal, cycle_seq=22, event_seq=3))
    assert runtime._read_and_stage(telemetry) == 0 and runtime.telemetry.empty()

    transport.raw.put(plain_sample(scope, 22))
    assert runtime._read_and_stage(telemetry) == 1
    marker = runtime.telemetry.get_nowait()
    assert marker["scope"] == scope and marker["scope_end"] == "active_terminal"
    assert not marker["retired"]  # The final PDO still belongs to the current timing window.
    assert marker["retired_scope_drained"] == "complete"
    assert [row["cycle_seq"] for row in marker["samples"]] == [21, 22]
    assert transport.process.poll() is None
    assert runtime._read_and_stage(telemetry) == 0 and runtime.telemetry.empty()


def test_status_only_publishes_new_capture_and_late_config_applies_once(tmp_path):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus"), executable=tmp_path/"unused.exe")
    scope = runtime.current_scope
    identity = dict(run_id=scope[0],bus_id=scope[1],connection_epoch=scope[2])
    runtime._before_hello_ack(identity)
    base = dict(identity,connection="DISCONNECTED",session=0,event_seq=4,cycle_seq=0)
    first = dict(base,status_revision=10,period_ms=10)
    runtime._handle_message(FrameKind.EVENT,dict(name="status",details=first))
    runtime._flush_telemetry(OrderedDict())
    assert runtime.telemetry.get_nowait()["status"]["status_revision"] == 10
    assert runtime.source.get_nowait()["status"]["status_revision"] == 10

    later = dict(base,status_revision=13,period_ms=2)
    runtime._handle_message(FrameKind.EVENT,dict(name="status",details=later))
    runtime._flush_telemetry(OrderedDict())
    empty = runtime.telemetry.get_nowait()
    assert empty["status"]["status_revision"] == 13 and not empty["samples"]
    assert runtime.source.get_nowait()["status"]["status_revision"] == 13

    applied = bus_defaults("test-bus")
    applied["hardware"]["period_ms"] = 2
    config_receipt = dict(base,status_revision=12,period_ms=2)
    request = dict(action="runtime_config",args={"config":applied})
    assert runtime._normalise_response(dict(ok=True,result=config_receipt),request)["result"]["status_revision"] == 12
    assert runtime.view.config["hardware"]["period_ms"] == 2

    old_config = bus_defaults("test-bus")
    duplicate_config = dict(action="runtime_config",args={"config":old_config})
    runtime._normalise_response(dict(ok=True,result=config_receipt),duplicate_config)
    runtime._normalise_response(dict(ok=True,result=dict(base,status_revision=11)),duplicate_config)
    assert runtime.view.config["hardware"]["period_ms"] == 2
    assert runtime.view.status()["status_revision"] == 13


@pytest.mark.parametrize("orderly, expected", [(True, "complete"), (False, "unknown")])
def test_terminal_worker_marks_current_scope_without_a_following_epoch(tmp_path, orderly, expected):
    runtime, transport, _ = setup_runtime(tmp_path)
    if orderly:
        runtime.stop()
    else:
        transport.process.returncode = 1
    runtime.join(2)
    assert not runtime.is_alive()
    packets = []
    while not runtime.telemetry.empty():
        packets.append(runtime.telemetry.get_nowait())
    marker, = [p for p in packets if "retired_scope_drained" in p]
    assert marker["scope"] == transport.current_scope and marker["samples"] == []
    assert marker["retired_scope_drained"] == expected


def test_shutdown_handoff_keeps_old_tail_staged_just_before_new_hello(tmp_path, monkeypatch):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    old = transport.current_scope
    new = old[:2] + ("new-epoch",)
    runtime._before_hello_ack(transport.scope_dict(old))
    polls = 0

    def wait_samples(timeout):
        nonlocal polls
        polls += 1
        if polls == 2:
            transport.raw.put(plain_sample(old, 1))

    def mark(name):
        if name == "samples" and polls == 2:
            runtime._before_hello_ack(transport.scope_dict(new))
            transport.current_scope = new
            transport.retired_stats.append(RingStats(old, 1, 1, 1, 0))
            runtime.shutdown_record = {"reason": "requested"}
            runtime._io_stop.set()

    monkeypatch.setattr(transport, "wait_samples", wait_samples)
    monkeypatch.setattr(runtime, "_mark", mark)
    monkeypatch.setattr("viewer.native.service_runtime.time.monotonic", lambda: 1.)
    runtime._sample_loop()
    runtime._drain_sample_tail()

    packets = []
    while not runtime.telemetry.empty():
        packets.append(runtime.telemetry.get_nowait())
    ended, = [p for p in packets if p["scope"] == old and "retired_scope_drained" in p]
    assert ended["retired_scope_drained"] == "complete"
    assert [row["cycle_seq"] for row in ended["samples"]] == [1]


def test_hello_between_catalog_snapshot_and_ring_read_defers_new_scope(tmp_path, monkeypatch):
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=tmp_path/"unused.exe")
    transport = FakeTransport(FakeProcess())
    runtime._transport = transport
    runtime._before_hello_ack(transport.scope_dict())
    new_scope = transport.current_scope[:2] + ("new-epoch",)
    current_counts = runtime.view.expected_counts

    def concurrent_hello():
        old_catalogs = current_counts()
        runtime._before_hello_ack(transport.scope_dict(new_scope))
        transport.current_scope = new_scope
        return old_catalogs

    monkeypatch.setattr(runtime.view, "expected_counts", concurrent_hello)
    assert runtime._read_samples() == []
    monkeypatch.setattr(runtime.view, "expected_counts", current_counts)
    transport.raw.put(plain_sample(new_scope, 1))
    assert runtime._read_samples()[0].scope == new_scope


def test_shutdown_does_not_start_a_second_consumer_when_reader_is_stalled(tmp_path):
    runtime, transport, _ = setup_runtime(tmp_path)
    try:
        transport.stall_samples = True
        assert transport.samples_entered.wait(1)
        count = transport.sample_reads
        runtime.stop()
        runtime.join(2)
        assert not runtime.is_alive() and runtime.tail_drain_state == "unknown"
        assert transport.sample_reads == count and not transport.closed
        assert runtime._with_metrics({})["tail_drain_incomplete"] == 1
    finally:
        transport.stall_samples = False
        transport.samples_release.set()
    assert wait_until(lambda: transport.closed)


def test_explicit_executable_requires_its_own_atomic_dll(tmp_path):
    exe = tmp_path/"fixture.exe"
    exe.touch()
    runtime = NativeRuntime("test-run", bus_defaults("test-bus", "测试"), executable=exe)
    with pytest.raises(FileNotFoundError, match="viewer-atomic.dll"):
        runtime._paths()


@pytest.mark.parametrize("locator", ["explicit", "environment", "packaged", "source"])
def test_resolved_native_executable_rejects_atomic_dll_at_another_path(tmp_path, monkeypatch, locator):
    import viewer.native.paths as native_paths

    monkeypatch.delenv("ETHERCAT_NATIVE_EXECUTABLE", raising=False)
    monkeypatch.setattr(sys, "frozen", locator == "packaged", raising=False)
    source_root = tmp_path / "viewer" / "native"
    matched = tmp_path / "build" / "native" / "Release" if locator == "source" else source_root
    matched.mkdir(parents=True)
    executable, paired = matched / "ethercat-core.exe", matched / "viewer-atomic.dll"
    executable.touch()
    paired.touch()
    foreign = tmp_path / "viewer-atomic.dll"
    foreign.touch()
    if locator == "environment":
        monkeypatch.setenv("ETHERCAT_NATIVE_EXECUTABLE", str(executable))
    elif locator == "packaged":
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    elif locator == "source":
        monkeypatch.setattr(native_paths, "__file__", str(source_root / "paths.py"))
    config = bus_defaults("test-bus", "测试")
    exe = executable if locator == "explicit" else None

    runtime = NativeRuntime("test-run", config, executable=exe, atomic_library=foreign)
    with pytest.raises(ValueError, match="同目录.*viewer-atomic.dll"):
        runtime._paths()
    runtime = NativeRuntime("test-run", config, executable=exe, atomic_library=paired)
    assert runtime._paths() == (executable, paired)
