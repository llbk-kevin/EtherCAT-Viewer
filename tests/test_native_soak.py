import json
from queue import Queue

import pytest

from viewer import settings, soak
from viewer.settings import Settings, bus_defaults, defaults, stored_bus


GUID = "07733390-E892-452A-A7BD-C4837B8090E9"
IFACE = fr"\Device\NPF_{{{GUID}}}"


def saved(tmp_path, monkeypatch, **changes):
    config = bus_defaults("target", "测试台")
    config["hardware"].update(interface=IFACE.lower(), period_ms=5)
    config["topology"].update(modules=[{"id": "terminal", "name": "EL4134"}], bus_id="target",
                              fingerprint="confirmed-signature", confirmed=True)
    config["topology"]["channels"]["ao"] = [{"id": "terminal:AO1"}]
    config["faults"]["policies"]["bus"]["terminal:AO1"] = {"action": "hold", "voltage": 0}
    if changes.get("nonzero_policy"):
        config["faults"]["policies"]["bus"]["terminal:AO1"] = {"action": "value", "voltage": .25}
    if changes.get("unconfirmed"):
        config["topology"]["confirmed"] = False
    doc = defaults()
    doc["buses"].append(stored_bus(config))  # The active bus isn't the first bus.
    doc["revision"] = 11
    p = tmp_path / "settings.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(settings, "settings_path", lambda: p)
    monkeypatch.setattr(soak, "check_adapter", lambda name: {"interface": IFACE} if name == IFACE else pytest.fail(name))
    return Settings(), p


def test_config_selects_bus_preserves_file_and_fault_policy(monkeypatch, tmp_path):
    store, p = saved(tmp_path, monkeypatch)
    before = p.read_bytes()
    config, overrides = soak.prepare_configuration(store, "target", GUID.lower())
    assert config["hardware"]["interface"] == IFACE
    assert config["id"] == "target" and config["revision"] == 11 and config["hardware"]["period_ms"] == 10
    assert not config["faults"]["auto_reconnect"]
    assert config["faults"]["policies"]["bus"]["terminal:AO1"] == {"action": "hold", "voltage": 0}
    assert overrides == {"hardware/period_ms": [5, 10], "faults/auto_reconnect": [True, False]}
    assert p.read_bytes() == before
    with pytest.raises(ValueError, match="网卡不一致"):
        soak.prepare_configuration(store, "target", "11111111-1111-1111-1111-111111111111")


@pytest.mark.parametrize(("changes", "error"), [({"unconfirmed": True}, "确认本总线"), ({"nonzero_policy": True}, "非零电压")])
def test_unsafe_or_unconfirmed_configuration_fails_before_opening_adapter(monkeypatch, tmp_path, changes, error):
    store, _ = saved(tmp_path, monkeypatch, **changes)
    monkeypatch.setattr(soak, "check_adapter", lambda *a: pytest.fail("validated adapter for an unsafe configuration"))
    with pytest.raises(ValueError, match=error):
        soak.prepare_configuration(store, "target", GUID)


class Clock:
    def __init__(self):
        self.now = 1_000_000_000
        self.tick = lambda: None

    def perf_counter_ns(self):
        return self.now

    def monotonic(self):
        return self.now / 1e9

    def sleep(self, seconds):
        self.now += max(1, round(seconds * 1e9))
        self.tick()


class Runtime:
    def __init__(self, run_id, config, shutdown_log, clock, fault):
        self.run_id, self.bus_id = run_id, config["id"]
        self.current_scope = (run_id, self.bus_id, run_id)
        self.source, self.events, self.telemetry, self.results = (Queue(16) for _ in range(4))
        self.clock, self.log, self.fault = clock, shutdown_log, fault
        self.exitcode = self.shutdown_record = None
        self.fatal_error = ""
        self.beats, self.actions = [], []
        self.alive = self.connected = self.stopping = False
        self.seq = self.generated = self.last = 0
        self.clock.tick = self.tick

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def heartbeat(self, gen, now):
        assert gen == 1 and now == self.clock.now
        self.beats.append(now)

    def submit(self, request):
        assert request["write_generation"] == 1 and request["deadline_ns"] > self.clock.now
        self.actions.append(request["action"])
        assert request["action"] in ("configure", "connect")
        state = {"connection": "DISCONNECTED"}
        if request["action"] == "connect":
            self.connected = True
            self.current_scope = (self.run_id, self.bus_id, "epoch-op")
            state = dict(connection="OP", output_owners=["locked"], devices=[], expected_wkc=2)
            if self.fault == "review":
                state.update(connection="REVIEW", reason="拓扑变化")
                self.connected = False
        self.results.put_nowait(dict(id=request["id"], command_id=request["command_id"], run_id=self.run_id,
                                     ok=True, result=state))

    def tick(self):
        if self.connected and self.clock.now-self.last >= 10_000_000:
            self.emit()

    def emit(self):
        self.last = self.clock.now
        self.seq += 1
        self.generated += 1
        bad = self.fault == "wkc" and self.seq == 2
        if self.fault == "gap" and self.generated == 2:
            self.seq += 1
        request = 1 if self.fault == "nonzero" and self.seq == 2 else 0
        sample = dict(run_id=self.run_id, bus_id=self.bus_id, connection_epoch=self.current_scope[2],
                      cycle_seq=self.seq, expected_wkc=2, wkc=0 if bad else 2, host_send_ns=self.clock.now,
                      cycle_outcome="bad_wkc" if bad else "ok", missed_slots=0,
                      interval_ms=20 if bad else 10, roundtrip_ms=1.25 if bad else .2,
                      ao=[None if bad else request], output_confirmation=dict(requested=[request],
                      state="unknown" if bad else "acknowledged"))
        packet = dict(samples=[sample], status={"source_drops": int(self.fault == "gap")})
        self.source.put_nowait(packet)
        self.telemetry.put_nowait(packet)

    def stop(self):
        self.stopping = True

    def join(self, timeout):
        if not self.alive or not self.stopping:
            return
        if self.connected:
            self.clock.now = self.last + 10_000_000
            self.emit()  # This row becomes available only during native exit/drain.
        record = dict(run_id=self.run_id, bus_id=self.bus_id, connection_epoch=self.current_scope[2],
                      was_online=self.connected, zero_acknowledged=self.fault != "zero_lost",
                      reason="requested", cycle_seq=self.seq, source_drops=0)
        self.shutdown_record = dict(record)
        self.log.parent.mkdir(parents=True,exist_ok=True)
        if self.fault != "log_lost":
            self.log.write_text(json.dumps(record)+"\n", encoding="utf-8")
        self.alive = False
        self.exitcode = 0


@pytest.mark.parametrize("fault", ["", "wkc", "gap", "nonzero", "zero_lost", "log_lost", "review"])
def test_native_soak_report_includes_tail_and_all_failed_cycles(tmp_path, monkeypatch, fault):
    store, path = saved(tmp_path, monkeypatch)
    original = path.read_bytes()
    config, overrides = soak.prepare_configuration(store, "target", GUID)
    clock = Clock()
    monkeypatch.setattr(soak, "time", clock)
    constructed = []
    def factory(run_id, cfg, *, shutdown_log):
        runtime = Runtime(run_id, cfg, shutdown_log, clock, fault)
        constructed.append(runtime)
        return runtime

    report = soak.run_soak(config, 1, tmp_path / "logs", overrides, runtime_factory=factory)
    runtime, = constructed
    assert runtime.actions == ["configure", "connect"] and not runtime.is_alive()
    assert path.read_bytes() == original
    assert report["passed"] == (not fault)
    assert report["cycles"] == runtime.generated and report["tail_cycles"] == int(fault != "review")
    assert json.loads((tmp_path / "logs/zero-soak.json").read_text(encoding="utf-8")) == report
    saved_run = tmp_path / "logs" / "zero-soak" / report["run_id"] / "report.json"
    assert json.loads(saved_run.read_text(encoding="utf-8")) == report
    assert report["full_business"] is False
    if not fault:
        assert report["observed_hz"] == pytest.approx(100.)
    if fault == "wkc":
        assert report["wkc"] == {"2": runtime.generated - 1, "0": 1}
        assert [r["cycle_seq"] for r in report["samples"]] == [1, 2, 3, 4, 5]
    if fault == "review":
        assert "拓扑变化" in report["error"] and report["cycles"] == 0
    elif fault in ("", "wkc", "gap", "zero_lost", "log_lost"):
        assert len(set(runtime.beats)) >= 190 and report["cycles"] >= 100
        assert report["roundtrip_ms"]["count"] == report["cycles"]
        assert report["wkc_errors"] == int(fault == "wkc")
        assert report["roundtrip_ms"]["max"] == (1.25 if fault == "wkc" else .2)
        assert report["sequence_gaps"] == int(fault == "gap")
        assert report["source_drops"] == int(fault == "gap")
        assert report["zero_ack"] == (fault not in ("zero_lost", "log_lost"))
    else:
        assert report["nonzero_outputs"] == 1 and "非零输出" in report["error"]


@pytest.mark.parametrize("duration", [0, 28801])
def test_soak_duration_bound_precedes_native_launch(tmp_path, duration):
    with pytest.raises(ValueError, match="28800"):
        soak.run_soak({}, duration, tmp_path, {}, runtime_factory=lambda *a, **k: pytest.fail("started process"))


@pytest.mark.parametrize("period", [1, 2, 5, 10, 33, 50])
def test_probe_period_and_receive_budget_are_per_run(period, tmp_path, monkeypatch):
    store, file = saved(tmp_path, monkeypatch)
    before = file.read_bytes()
    config, overrides = soak.prepare_configuration(store, "target", GUID, period_ms=period, receive_timeout_us=700)
    assert config["hardware"]["period_ms"] == period
    assert overrides["hardware/receive_timeout_us"] == [2000, 700]
    assert not config["faults"]["auto_reconnect"] and before == file.read_bytes()
    obs = soak.Observation("run", config, 1, overrides)
    assert obs.capacity >= 11000 / period
    assert not obs.report["timeout_exceeds_period"]


def test_long_probe_is_bounded_and_never_confused_with_load_acceptance(tmp_path, monkeypatch):
    store, _ = saved(tmp_path, monkeypatch)
    config, overrides = soak.prepare_configuration(store, "target", GUID, period_ms=1)
    obs = soak.Observation("r", config, 28800, overrides)
    assert obs.long and obs.report["timeout_exceeds_period"] and not obs.report["full_business"]
    for x in [0.1, 0.25, 1.20001, 4.0, 5.0002, 120.01, 77777.123]:
        obs.intervals.append(x)
    stats = obs.intervals.summary()
    assert stats["count"] == 7 and stats["median"] == 4 and stats["max"] == stats["p99"] == 77777.123
    assert len(obs.intervals.bins) == 7
    for i in range(1, 5000):
        obs._retain({"cycle_seq": i})
        obs._retain({"cycle_seq": i})
    assert len(obs.windows) == 4096 and obs.report["omitted_context_rows"] == 903
    with pytest.raises(ValueError, match="120000"):
        soak.run_soak(config, 121, tmp_path, overrides, trace=True)
    with pytest.raises(ValueError, match="900"):
        soak.run_soak(config, 1, tmp_path, overrides, spin_tail_us=901)


def test_trace_arguments_only_on_explicit_request(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(soak.subprocess, "Popen", lambda args: seen.append(args))
    target = tmp_path / "trace.ecvt"
    soak.launch_probe(["core"], trace=None, spin_tail_us=0)
    soak.launch_probe(["core"], trace=target, spin_tail_us=900)
    assert seen[0] == ["core"]
    assert seen[1] == ["core", "--timing-trace", str(target), "--trace-capacity", "131072",
                       "--soem-trace", "1", "--spin-tail-us", "900"]


def test_invalid_timestamp_and_unknown_receipt_are_unusable_but_report_survives(tmp_path, monkeypatch):
    store, _ = saved(tmp_path, monkeypatch)
    config, overrides = soak.prepare_configuration(store, "target", GUID)
    clock = Clock()
    fake = Runtime("run", config, tmp_path/"record.jsonl", clock, "")
    fake.emit()
    packet = fake.source.get_nowait()
    packet["samples"][0].update(interval_ms=float("nan"), host_send_ns=None, ao=[None])
    obs = soak.Observation("run", config, 1, overrides)
    obs.packet(packet, False)
    report = obs.finish(fake, fake.log, True)
    assert not report["passed"] and report["observed_hz"] is None
    assert report["invalid_timestamps"] == 2 and report["unknown_output_receipts"] == 1
    json.dumps(report, allow_nan=False)


def test_probe_environment_reports_actual_binary_not_user_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import hashlib
    exe = tmp_path / "core.exe"
    dll = tmp_path / "other.dll"
    exe.write_bytes(b"exe")
    dll.write_bytes(b"dll")
    monkeypatch.setattr(soak, "native_binaries", lambda: SimpleNamespace(executable=exe, atomic_dll=dll))
    info = soak.environment({"driver_version":"1.2.3"})
    assert info["adapter"]["driver_version"] == "1.2.3"
    assert info["executable_sha256"] == hashlib.sha256(b"exe").hexdigest()
    assert str(tmp_path) not in str(info)
