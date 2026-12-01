"""Test the P1 worker's exchange and protection contract with a scripted bus."""
from contextlib import nullcontext
import multiprocessing as mp
from queue import Queue
import time

import viewer.worker as worker_module
from viewer.worker import LEASE_NS, Worker


class ModelBus:
    def __init__(self):
        self.expected = 3
        self.devices = []
        self.last_send_ns = self.last_receive_ns = None
        self.outcomes = iter(())
        self.exchanges = []
        self.closed = []
        self.actions = []

    def exchange(self, targets):
        self.last_send_ns = time.perf_counter_ns()
        self.last_receive_ns = None
        self.exchanges.append(list(targets))
        self.actions.append("pdo")
        outcome = next(self.outcomes, self.expected)
        if isinstance(outcome, Exception):
            raise outcome
        self.last_receive_ns = time.perf_counter_ns()
        return outcome

    def read(self):
        return [], []

    def check_op(self):
        return True

    def cancel_counters(self, reason):
        self.actions.append("cancel")

    def diagnostic_snapshot(self):
        self.actions.append("diagnostic")
        return {}

    def close(self, safe=True):
        self.actions.append("close")
        self.closed.append(safe)
        return safe


def mount(worker):
    bus = worker.bus = ModelBus()
    worker.channels["ao"] = [{"id": "output"}]
    worker.values = [0.0]
    worker.connection = "OP"
    worker.expected = bus.expected
    worker.good_since = time.perf_counter_ns() - 1_200_000_000
    return bus


def model(*, events=None, results=None, emergency=None):
    now = time.perf_counter_ns()
    worker = Worker(Queue(), Queue() if events is None else events, Queue(), mp.Array("q", [1, now]),
                    mp.Event(), emergency=emergency, health_lease=mp.Value("q", now), results=results,
                    run_id="test-run", bus_id="test-bus")
    return worker, mount(worker)


def request(worker, action, sequence, **args):
    return dict(id=f"http-{sequence}", action=action, args=dict(args, internal=True), owner=1,
                run_id=worker.run_id, bus_id=worker.bus_id, connection_epoch=worker.connection_epoch,
                command_id=sequence, write_generation=1, deadline_ns=time.perf_counter_ns()+1_000_000_000,
                emergency_seq=worker.emergency_seq)


def test_exchange_exception_freezes_original_cycle_and_confirms_separate_protection(monkeypatch):
    monkeypatch.setattr(worker_module, "Hardware", ModelBus)
    worker, bus = model(results=Queue())
    now = time.perf_counter_ns()
    worker.owner, worker.web_channels = 1, {0}
    worker.values[0] = 0.2
    previous = worker.cycle(now)
    worker.command(request(worker, "set_output", 1, channel=1, voltage=0.5), now)
    bus.outcomes = iter([RuntimeError("lost return"), 3])
    failed = worker.cycle(now+1_000_000, planned_ns=now+900_000)

    assert bus.actions[:4] == ["pdo", "pdo", "cancel", "pdo"]
    assert bus.actions[-1] == "close" and "diagnostic" not in bus.actions
    event = worker.events.get_nowait()["details"]
    answer = worker.results.get_nowait()
    for name in ("run_id", "bus_id", "connection_epoch", "cycle_seq", "occurred_ns"):
        assert failed[name] == event[name]
    assert failed["cycle_seq"] == previous["cycle_seq"] + 1
    assert failed["planned_ns"] == now+900_000
    assert failed["host_send_ns"] > previous["host_send_ns"] and failed["return_ns"] is None
    assert failed["wkc"] is None and event["wkc"] is None and failed["cycle_outcome"] == "exchange_error"
    assert failed["output_confirmation"]["requested"] == [.5]
    assert failed["output_confirmation"]["last_ack"] == [.2]
    assert failed["output_confirmation"]["state"] == "unknown"
    assert event["safety_receipt"]["state"] == "acknowledged" and event["safety_receipt"]["requested"] == [0.0]
    assert answer["id"] == "http-1" and not answer["ok"] and answer["outcome"] == "unknown"
    assert worker.results.empty() and worker.status()["output_confirmation"]["state"] == "unknown"
    assert worker.owners() == ["locked"]


def test_interrupted_observation_restarts_time_and_count_without_exceeding_threshold():
    worker, bus = model()
    worker.settings["faults"].update(consecutive=2, duration_ms=300)
    now = time.perf_counter_ns()
    bus.outcomes = iter([0, 3, 0])
    assert worker.cycle(now)["health"] == "TOLERATING"
    assert worker.cycle(now+1_000_000)["health"] == "RECOVERING"
    assert worker.cycle(now+2_000_000)["health"] == "TOLERATING"
    for j in range(100):
        assert worker.cycle(now+(j+3)*1_000_000)["health"] == "RECOVERING"
    assert worker.recovery.stats()["consecutive"] == 100
    assert worker.cycle(now+103_000_000)["health"] == "NORMAL"
    assert worker.recovery.stats()["invalid"] == 2
    assert worker.bus is bus and not bus.closed


def test_lost_ack_is_queryable_and_retries_do_not_repeat_action():
    events, results = Queue(maxsize=1), Queue(maxsize=1)
    worker, bus = model(events=events, results=results)
    worker.event("one")
    worker.event("dropped")
    assert worker.lost_events == 1
    results.put_nowait({"placeholder": True})
    now = time.perf_counter_ns()
    worker.owner, worker.web_channels = 1, {0}
    output = request(worker, "set_output", 1, channel=1, voltage=0.2)
    worker.command(output, now)
    worker.command(output, now)
    worker.cycle(now)
    assert worker.lost_results == 1 and bus.exchanges == [[.2]]
    assert results.get_nowait() == {"placeholder": True}
    worker.command(request(worker, "command_result", 2, command_id=1,
                           connection_epoch=worker.connection_epoch), now)
    recovered = results.get_nowait()["result"]
    assert recovered["state"] == "final" and recovered["response"]["ok"]
    worker.command(output, now)
    assert results.get_nowait()["ok"] and not worker.pending_acks
    worker.command(dict(output, args=dict(internal=True, channel=1, voltage=0.9)), now)
    assert not results.get_nowait()["ok"] and worker.values == [.2]


def test_emergency_generation_supersedes_queued_output_and_expired_command():
    emergency = mp.Value("q", 0)
    worker, _ = model(emergency=emergency, results=Queue())
    worker.owner, worker.web_channels, worker.values = 1, {0}, [.5]
    stale = request(worker, "set_output", 1, channel=1, voltage=.9)
    with emergency.get_lock():
        emergency.value += 2
    assert worker.take_emergency() and worker.emergency_seq == 2
    assert worker.values == [0.0] and not worker.take_emergency()
    now = time.perf_counter_ns()
    worker.command(stale, now)
    assert not worker.results.get_nowait()["ok"]
    expired = request(worker, "arm", 2, channels=[1])
    worker.command(dict(expired, deadline_ns=now), now)
    assert not worker.results.get_nowait()["ok"]
    assert worker.owners() == ["locked"]


def test_service_health_loss_while_locked_stops_reconnect_and_cleans_up(monkeypatch):
    health = mp.Value("q", time.perf_counter_ns() - LEASE_NS)
    cleaned = mp.Event()
    steps = {}

    class PreparedWorker(Worker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.desired, self.reconnect_at = True, time.perf_counter_ns()
            mount(self)
            steps["worker"] = self
            steps["bus"] = self.bus

    monkeypatch.setattr(worker_module, "Worker", PreparedWorker)
    monkeypatch.setattr(worker_module, "ConsoleStop", lambda callback: nullcontext())
    monkeypatch.setattr(worker_module, "console_message", lambda message: None)
    monkeypatch.setattr(worker_module, "log_stop", lambda event, **data: steps.update(data))
    worker_module.run_worker(Queue(), Queue(), Queue(), mp.Array("q", 2), mp.Event(), cleaned,
                             health_lease=health, run_id="test-run", bus_id="test-bus")

    assert cleaned.is_set() and steps["bus"].closed == [True]
    assert steps["reason"] == "service_lease_lost" and steps["zero"] == "confirmed"
    assert not steps["worker"].desired and not steps["worker"].reconnect_at
    assert not steps["bus"].exchanges


def test_tcp_disconnected_card_policy_survives_missing_return():
    worker, bus = model(results=Queue())
    worker.settings["faults"]["consecutive"] = 4
    worker.settings["faults"]["policies"]["tcp"]["output"] = dict(action="value", voltage=0.25)
    worker.bridge_generation, worker.control_mode = 1, "TCP"
    worker.bridge_cards = {"card": dict(token="client", outputs=[0], armed=True)}
    worker.values[0] = .5
    now = time.perf_counter_ns()
    worker.cycle(now)
    worker.command(request(worker, "bridge_release", 1, card="card", token="client"), now)
    bus.outcomes = iter([0, 0, 3])
    for offset in (1_000_000, 2_000_000, 3_000_000):
        worker.cycle(now+offset)
    answer = worker.results.get_nowait()
    assert answer["ok"] and answer["outcome"] == "unknown"
    assert answer["result"]["policy_registered"] and not answer["result"]["policy_confirmed"]
    assert bus.exchanges[-3:] == [[.25], [.25], [.25]] and worker.owners() == ["locked"]


def test_maintenance_read_is_bracketed_by_confirmed_zero_and_leaves_output_locked():
    class MaintenanceBus(ModelBus):
        def state_poll_step(self, deadline):
            raise AssertionError("state poll is outside the maintenance command")

        def diagnostic_poll_step(self, deadline, *, maintenance=False):
            assert maintenance and deadline > time.perf_counter_ns()
            assert self.exchanges[-1] == [0.0]
            self.actions.append("read")
            return dict(status="ok", register="watchdog")

        def diagnostic_cached(self):
            return {"watchdog": 0}

    worker, _ = model(results=Queue())
    worker.bus = bus = MaintenanceBus()
    worker.owner, worker.web_channels, worker.values = 1, {0}, [.5]
    now = time.perf_counter_ns()
    worker.cycle(now)
    worker.command(request(worker, "maintenance_read", 1, target="diagnostic"), time.perf_counter_ns())

    answer = worker.results.get_nowait()
    assert answer["ok"] and answer["result"]["protection"]["state"] == "acknowledged"
    assert bus.actions == ["pdo", "cancel", "pdo", "read", "pdo"]
    assert bus.exchanges == [[.5], [0.0], [0.0]] and worker.owners() == ["locked"]
