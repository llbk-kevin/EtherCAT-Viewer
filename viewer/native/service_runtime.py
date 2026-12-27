"""One native EtherCAT process and bounded IPC readers in the main Python process."""
from collections import OrderedDict, deque
import os
from pathlib import Path
from queue import Empty, Full, Queue
import secrets
import subprocess
from threading import Event, Lock, Thread
import time

from ..contracts import Command, ContractError, FrameKind
from ..contracts.state import status_order
from .service_view import NativeServiceView, diagnostic_event, scope_of
from .transport import NativeTransport


_SOURCE_INTERVAL = .005
_STATUS_INTERVAL = .05
_STARTUP_TIMEOUT = 5.0
_IO_HEALTH_NS = 1_000_000_000
_MAX_INFLIGHT = 512
_MAX_QUERY_WAITERS = 256
_MAX_TELEMETRY_SAMPLES = 2048
_MAX_PENDING_RETIREMENTS = 16
_PROTECTIVE = frozenset(("zero", "disconnect"))


class _Inbox(Queue):
    """Wake one pipe writer without letting device writes fill its protection queue."""
    def __init__(self, capacity, wake):
        super().__init__(capacity)
        self._wake = wake

    def _put(self, item):
        super()._put(item)
        self._wake.set()


def _offer(queue, packet):
    try:
        queue.put_nowait(packet)
    except Full:
        return False
    return True


class NativeRuntime:
    def __init__(self, run_id, bus_config, *, shutdown_log=None, executable=None, atomic_library=None,
                 process_factory=subprocess.Popen, transport_factory=NativeTransport.open):
        self.run_id, self.bus_id = run_id, bus_config["id"]
        self._wake = Event()
        self.commands, self.protections = _Inbox(8, self._wake), _Inbox(32, self._wake)
        self.events, self.telemetry, self.source, self.results = (Queue(n) for n in (64, 16, 64, 64))
        self.view = NativeServiceView(run_id, bus_config)
        self._shutdown_log = shutdown_log
        self._executable, self._atomic_library = executable, atomic_library
        self._make_process, self._open_transport = process_factory, transport_factory
        self._lock = Lock()
        self._io_stop, self._stop, self._done = Event(), Event(), Event()
        self._main = self._process = self._transport = None
        self._tasks = []
        self._samples_thread = None
        self._progress = {}
        self._lease = (1, None)
        self._applied_generation = 0
        self._started_at = 0
        self._urgent = self._urgent_ack = 0
        self._urgent_sent = self._native_urgent = 0
        self._urgent_sent_floor = self._urgent_floor = 0
        self._urgent_lock = Lock()
        self._inflight = OrderedDict()
        self._queries = {}
        self._rebased_protections = OrderedDict()
        self._announced_scopes = deque(maxlen=8)
        self._telemetry_watermark = None
        self._staged_telemetry = OrderedDict()
        self._retirements = OrderedDict()
        self._observed_retirements = OrderedDict()
        self._telemetry_scope_drops = OrderedDict()
        self._metrics = {name: 0 for name in ("source_queue_drops", "telemetry_sample_drops", "telemetry_packet_drops",
                                              "local_event_drops", "local_result_drops", "native_ring_drops",
                                              "rollover_discarded_samples", "tail_drain_incomplete")}
        self.fatal_error = ""
        self.shutdown_record = None
        self.tail_drain_state = "pending"

    @property
    def pid(self):
        process = self._process
        return process.pid if process is not None else None

    @property
    def exitcode(self):
        process = self._process
        return process.poll() if process is not None else None

    @property
    def current_scope(self):
        transport = self._transport
        if transport is not None and transport.current_scope is not None:
            return transport.current_scope
        return self.run_id, self.bus_id, self.run_id

    @property
    def output_generation_floor(self):
        with self._lock:
            floor = self._urgent_floor
        return max(floor, self.view.status().get("output_generation_floor", 0))

    @property
    def emergency_acknowledged(self):
        with self._lock:
            return self._urgent_ack

    def is_alive(self):
        process = self._process
        return self._main is not None and (not self._done.is_set() or process is not None and process.poll() is None)

    def start(self):
        if self._main is not None:
            raise RuntimeError("原生通信进程已经启动")
        self._started_at = time.perf_counter_ns()
        self._main = Thread(target=self._run, name=f"EtherCAT-{self.bus_id}-pipe", daemon=True)
        self._main.start()

    def submit(self, request):
        self.commands.put_nowait(request)

    def heartbeat(self, write_generation, progress_ns):
        with self._lock:
            if write_generation < self._lease[0]:
                return
            self._lease = write_generation, progress_ns

    def emergency(self):
        with self._lock:
            self._urgent += 1
            ticket = self._urgent
        self._issue_urgent()
        return ticket

    def _issue_urgent(self):
        transport = self._transport
        if transport is None or transport.closed:
            return
        # The shared marker has its own short atomic write path independent of the pipe.
        with self._urgent_lock:
            with self._lock:
                requested = self._urgent
                generation = self._applied_generation
            if requested > self._urgent_sent:
                try:
                    self._native_urgent = transport.emergency()
                except OSError:
                    return  # A closed or exiting native process has its own zero/close path.
                self._urgent_sent = requested
                self._urgent_sent_floor = generation

    def stop(self):
        self._stop.set()

    def join(self, timeout=None):
        if self._main is not None:
            started = time.monotonic()
            self._main.join(timeout)
            process = self._process
            if not self._main.is_alive() and process is not None and process.poll() is None:
                remaining = None if timeout is None else max(0, timeout-(time.monotonic()-started))
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    pass

    def terminate(self):
        self._stop.set()
        process = self._process
        if process is not None and process.poll() is None:
            process.terminate()

    def _paths(self):
        from .paths import ATOMIC_NAME, native_binaries
        if self._executable is None:
            executable = native_binaries().executable
        else:
            executable = Path(self._executable).expanduser().resolve(strict=True)
        if not executable.is_file():
            raise FileNotFoundError(executable)
        adjacent = executable.with_name(ATOMIC_NAME)
        if not adjacent.is_file():
            raise FileNotFoundError(f"原生内核的同目录原子操作 DLL 不存在：{adjacent}")
        if self._atomic_library is not None and Path(self._atomic_library).expanduser().resolve() != adjacent.resolve():
            raise ValueError("原生内核必须使用同目录的 viewer-atomic.dll")
        return executable, adjacent

    def _mark(self, task):
        with self._lock:
            self._progress[task] = time.perf_counter_ns()

    def _metric(self, key, increment=0, *, value=None):
        with self._lock:
            if value is None:
                self._metrics[key] += increment
            else:
                self._metrics[key] = value

    def _with_metrics(self, state):
        with self._lock:
            metrics = dict(self._metrics)
        return dict(state, **metrics,
                    source_drops=metrics["native_ring_drops"] + metrics["source_queue_drops"] + metrics["rollover_discarded_samples"],
                    dropped=metrics["telemetry_sample_drops"], lost_events=state.get("lost_events", 0) + metrics["local_event_drops"],
                    lost_results=state.get("lost_results", 0) + metrics["local_result_drops"])

    def _publish_event(self, message):
        if not _offer(self.events, message):
            self._metric("local_event_drops", 1)

    def _publish_result(self, message):
        if not _offer(self.results, message):
            self._metric("local_result_drops", 1)

    def _spawn_thread(self, name, function):
        def run():
            try:
                function()
            except Exception as exc:
                if not self._io_stop.is_set():
                    self._fail(f"{name}：{exc or type(exc).__name__}")

        thread = Thread(target=run, name=f"EtherCAT-{self.bus_id}-{name}", daemon=True)
        self._tasks.append(thread)
        thread.start()
        return thread

    def _before_hello_ack(self, hello):
        self.view.before_hello_ack(hello)
        with self._lock:
            self._announced_scopes.append(scope_of(hello))

    def _fail(self, message):
        with self._lock:
            if not self.fatal_error:
                self.fatal_error = str(message)
                first = True
            else:
                first = False
        if first:
            self._publish_event(dict(kind="diagnostic", category="runtime", severity="error", message=str(message),
                                     details=dict(run_id=self.run_id, bus_id=self.bus_id,
                                                  connection_epoch=self.current_scope[2], occurred_ns=time.perf_counter_ns())))
        self._stop.set()

    def _run(self):
        transport = None
        try:
            executable, atomic = self._paths()
            token = secrets.token_hex(24)
            args = [os.fspath(executable), "--token", token, "--run-id", self.run_id, "--bus-id", self.bus_id,
                    "--parent-pid", str(os.getpid())]
            if self._shutdown_log is not None:
                target = Path(self._shutdown_log).resolve()
                target.parent.mkdir(parents=True, exist_ok=True)
                args += ["--shutdown-log", os.fspath(target)]
            if self._stop.is_set():
                return
            self._process = self._make_process(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
            with self._lock:
                generation, progress = self._lease
            transport = self._transport = self._open_transport(
                token, self.run_id, self.bus_id, timeout=_STARTUP_TIMEOUT, atomic_library=atomic,
                write_generation=generation, progress_ns=progress or self._started_at,
                before_hello_ack=self._before_hello_ack,
            )
            with self._lock:
                self._applied_generation = generation
            self._spawn_thread("control", self._control_loop)
            self._spawn_thread("writer", self._write_loop)
            self._samples_thread = self._spawn_thread("samples", self._sample_loop)
            self._read_loop()
        except Exception as exc:
            exitcode = self.exitcode
            if exitcode is not None and (exitcode & 0xFFFFFFFF) == 0xC0000135:
                self._fail(f"原生通信进程无法载入依赖 DLL（0xC0000135）；请核对 Npcap 的 WinPcap 兼容模式：{exc}")
            else:
                self._fail(f"原生通信进程启动或读取失败：{exc or type(exc).__name__}")
        finally:
            self._finish(transport)

    def _read_loop(self):
        while self._process.poll() is None:
            try:
                batch = self._transport.read_messages(timeout=_SOURCE_INTERVAL, limit=64)
            except OSError:
                # A clean close terminates the pipe after sending its recorded protection result.
                if not self._stop.is_set() and self.shutdown_record is None:
                    self._fail("原生控制管道在退出回执之前关闭")
                break
            for kind, payload in batch:
                self._handle_message(kind, payload)
            self._mark("reader")
        self._drain_messages(.15)

    def _drain_messages(self, limit_seconds):
        deadline = time.monotonic() + limit_seconds
        while self._transport is not None and time.monotonic() < deadline:
            try:
                batch = self._transport.read_messages(timeout=_SOURCE_INTERVAL, limit=64)
            except (OSError, ContractError):
                return
            for kind, payload in batch:
                self._handle_message(kind, payload)
            if not batch:
                return

    def _control_loop(self):
        last_lease = None
        while not self._io_stop.wait(.002):
            transport = self._transport
            if transport.closed:
                return
            if self._stop.is_set():
                transport.stop()
                return
            self._issue_urgent()
            with self._urgent_lock:
                if self._urgent_sent and transport.emergency_acknowledged >= self._native_urgent:
                    with self._lock:
                        self._urgent_ack = self._urgent_sent
                        self._urgent_floor = max(self._urgent_floor, self._urgent_sent_floor)
            with self._lock:
                lease, checkpoints = self._lease, dict(self._progress)
            now = time.perf_counter_ns()
            active = all(now - checkpoints.get(name, 0) < _IO_HEALTH_NS for name in ("reader", "writer", "samples"))
            if active and lease[1] is not None and lease[1] <= now and lease != last_lease:
                with self._urgent_lock:
                    transport.heartbeat(*lease)
                    last_lease = lease
                    with self._lock:
                        self._applied_generation = lease[0]

    def _wait_generation(self, request):
        generation = request["write_generation"]
        deadline = min(request["deadline_ns"], time.perf_counter_ns()+_IO_HEALTH_NS)
        while not self._stop.is_set():
            with self._lock:
                applied, current, progress = self._applied_generation, *self._lease
            if applied == generation:
                return
            if generation < max(applied, current) or progress is None or time.perf_counter_ns() >= deadline:
                break
            self._mark("writer")
            self._stop.wait(.002)
        raise ContractError("control_generation_not_current")

    def _write_loop(self):
        normal = None
        while not self._io_stop.is_set() and not self._stop.is_set():
            self._mark("writer")
            self._wake.clear()
            if normal is None:
                try:
                    normal = self.commands.get_nowait()
                except Empty:
                    pass
            try:
                request = self.protections.get_nowait()
            except Empty:
                if normal is None:
                    self._wake.wait(.01)
                    continue
                request, normal = normal, None
            # Outrun writes become expired IDs in the native ledger. Never
            # re-number them after revocation, even when the reader is slow.
            self._send(request)

    def _send(self, request):
        scope = scope_of(request)
        action = request["action"]
        args = request["args"]
        key = (scope[2], request["command_id"])
        if scope[:2] != (self.run_id, self.bus_id):
            return self._reject(request, "命令的运行或总线身份不匹配")
        if action == "command_result":
            return self._send_query(request)
        try:
            if action == "confirm_topology":
                self.view.verify_review(scope, args["fingerprint"], args["config"])
            if action not in _PROTECTIVE:
                self._wait_generation(request)
            if action not in _PROTECTIVE:
                with self._lock:
                    urgent = self._urgent
                if request.get("emergency_seq", urgent) < urgent:
                    raise ContractError("superseded_by_emergency")
            for attempt in range(2):
                envelope = Command(*scope, request["command_id"], request["write_generation"], request["deadline_ns"], action, args)
                remaining = (envelope.deadline_ns - time.perf_counter_ns()) / 1e9
                if remaining <= 0:
                    raise ContractError("deadline_expired")
                with self._lock:
                    if len(self._inflight) >= _MAX_INFLIGHT:
                        self._inflight.popitem(last=False)
                    self._inflight[key] = request
                try:
                    self._transport.send_command(envelope, timeout=min(.25, remaining))
                    return
                except ContractError as exc:
                    with self._lock:
                        self._inflight.pop(key, None)
                    if action not in _PROTECTIVE or exc.code != "stale_epoch" or attempt:
                        raise
                    scope = self.current_scope  # Transport guarantees the stale command did not write bytes.
                    old_key = key
                    key = scope[2], request["command_id"]
                    with self._lock:
                        self._rebased_protections[old_key] = key
                        if len(self._rebased_protections) > _MAX_INFLIGHT:
                            self._rebased_protections.popitem(last=False)
        except (ContractError, ValueError) as exc:
            self._reject(request, str(exc))
        except (OSError, TimeoutError) as exc:
            self._publish_result(self._response(request, key[0], error=str(exc), outcome="unknown"))
            if self._transport.closed or isinstance(exc, BrokenPipeError):
                self._fail(f"发送命令时原生控制管道断开：{exc}")

    def _send_query(self, request):
        args = request["args"]
        now = time.perf_counter_ns()
        remaining = (request["deadline_ns"] - now) / 1e9
        if remaining <= 0:
            return self._reject(request, "命令结果查询已超时")
        try:
            key = args["connection_epoch"], args["command_id"]
            with self._lock:
                key = self._rebased_protections.get(key, key)
                self._queries = {target: pending for target, waiters in self._queries.items()
                                 if (pending := [q for q in waiters if q["deadline_ns"] > now])}
                if sum(len(waiters) for waiters in self._queries.values()) >= _MAX_QUERY_WAITERS:
                    raise ContractError("query_waiters_full")
                waiters = self._queries.setdefault(key, [])
                waiters.append(request)
                if len(waiters) > 1:
                    return
        except (ContractError, KeyError, TypeError) as exc:
            return self._reject(request, str(exc))
        try:
            self._transport.query(key[1], timeout=min(.25, remaining), connection_epoch=key[0])
        except (ContractError, OSError, TimeoutError) as exc:
            with self._lock:
                pending = self._queries.pop(key, [])
            for waiter in pending:
                self._publish_result(self._response(waiter, waiter["connection_epoch"], error=str(exc), outcome="unknown"))
            if self._transport.closed or isinstance(exc, BrokenPipeError):
                self._fail(f"查询结果时原生控制管道断开：{exc}")

    def _reject(self, request, error):
        self._publish_result(self._response(request, request["connection_epoch"], error=error, outcome="rejected"))

    def _response(self, request, epoch, *, error=None, outcome="completed", result=None):
        return dict(kind="result", id=request["id"], ok=error is None, result=result, error=error, outcome=outcome,
                    run_id=self.run_id, connection_epoch=epoch, command_id=request["command_id"])

    def _normalise_response(self, result, request=None):
        processed = dict(result)
        data = result.get("result")
        if result.get("ok") and isinstance(data, dict) and "connection" in data:
            scope = scope_of(data)
            action = request["action"] if request is not None else None
            config = None
            if scope == self.current_scope and action in ("configure", "runtime_config", "confirm_topology"):
                config = data.get("bus_config") if action == "confirm_topology" else request["args"]["config"]
            processed["result"] = self._with_metrics(self.view.adopt_status(data, config=config,
                                                                          confirmed_review=action == "confirm_topology"))
            self._publish_management_alerts(self.view.take_buffered_alerts())
        return processed

    def _handle_result(self, payload):
        key = payload["connection_epoch"], payload["command_id"]
        state, body = payload["state"], payload["result"]
        terminal = state == "final" and isinstance(body, dict)
        lookup_error = body.get("error") if terminal and not body.get("ok") else None
        with self._lock:
            waiters = self._queries.pop(key, [])
            missing = bool(waiters) and lookup_error in ("unknown_id", "expired_id")
            request = self._inflight.pop(key, None) if terminal and not missing else None
        result = None
        if missing:
            state = lookup_error
        elif terminal and (request is not None or waiters):
            result = self._normalise_response(body, request)
            if request is not None:
                result = dict(kind="result", id=request["id"], run_id=self.run_id,
                              connection_epoch=key[0], command_id=key[1], **result)
                self._publish_result(result)
        for waiter in waiters:
            self._publish_result(self._response(waiter, waiter["connection_epoch"],
                                                result=dict(state=state, response=result)))

    def _handle_message(self, kind, event):
        if kind == FrameKind.RESULT:
            self._handle_result(event)
        elif kind == FrameKind.EVENT:
            name = event["name"]
            if name == "status":
                self.view.adopt_status(event["details"])
                self._publish_management_alerts(self.view.take_buffered_alerts())
            elif name == "management":
                self._publish_management_alerts(self.view.management_event(event))
            elif name == "shutdown":
                self.shutdown_record = event["details"]
                unknown = self.shutdown_record.get("was_online") and not self.shutdown_record.get("zero_acknowledged")
                details = dict(event["details"], category="connection", severity="warning" if unknown else "info",
                               message="原生通信进程已退出；输出状态无法确认" if unknown else "原生通信进程已退出")
                self._publish_event(dict(diagnostic_event(dict(event, details=details)), published_ns=time.perf_counter_ns()))
            else:
                self._publish_event(dict(diagnostic_event(event), published_ns=time.perf_counter_ns()))

    def _publish_management_alerts(self, alerts):
        for alert in alerts:
            self._publish_event(dict(alert, published_ns=time.perf_counter_ns()))

    def _read_samples(self):
        transport = self._transport
        with self._lock:
            announced = tuple(self._announced_scopes)
        # Observe announcements first: registration precedes announcement and the HELLO echo.
        counts = self.view.expected_counts()
        missing = [scope for scope in announced if scope not in counts]
        for scope in missing:
            if scope == transport.current_scope:
                raise ContractError("active_ring_catalog_unavailable")
            try:
                discarded = transport.discard_retired(scope, reason="catalog_unavailable")
            except ContractError as exc:
                if exc.code != "retired_ring_unavailable":
                    raise
            else:
                if discarded is not None:
                    self._publish_event(dict(kind="diagnostic", category="runtime", severity="warning",
                                             message="旧连接采样缺少通道目录，已登记无法恢复的采样范围",
                                             details=dict(run_id=scope[0], bus_id=scope[1], connection_epoch=scope[2],
                                                          cycle_seq=discarded.first_cycle_seq,
                                                          last_cycle_seq=discarded.last_cycle_seq,
                                                          discarded_samples=discarded.stats.pending_slots,
                                                          occurred_ns=time.perf_counter_ns())))
            with self._lock:
                if scope in self._announced_scopes:
                    self._announced_scopes.remove(scope)
        samples = transport.read_samples(limit=256, expected_counts_by_scope=counts)
        self._metric("native_ring_drops", value=transport.dropped_samples)
        self._metric("rollover_discarded_samples", value=transport.rollover_discarded_samples)
        return samples

    def _publish_source(self, scope, samples, profiles=None):
        if scope != self.current_scope:
            return
        state = self.view.source_status(scope, samples[-1] if samples else None)
        packet = dict(status=self._with_metrics(state), samples=samples, published_ns=time.perf_counter_ns(),
                      scope=scope, sample_profiles=profiles)
        if not _offer(self.source, packet):
            self._metric("source_queue_drops", len(samples))

    def refresh_source_status(self, scope, previous, latest):
        state = self.view.source_status(scope, latest, previous=previous)
        if state is None or scope != self.current_scope:
            return None
        return previous if state is previous else self._with_metrics(state)

    def _publish_telemetry(self, scope, samples):
        packet = dict(status=self._with_metrics(self.view.status(scope)), samples=samples,
                      published_ns=time.perf_counter_ns(), scope=scope, retired=scope != self.current_scope)
        if not self._flush_retirements() or not _offer(self.telemetry, packet):
            self._metric("telemetry_sample_drops", len(samples))
            self._metric("telemetry_packet_drops", 1)
            if samples:
                self._telemetry_scope_drops[scope] = self._telemetry_scope_drops.get(scope, 0) + len(samples)
                self._telemetry_scope_drops.move_to_end(scope)
                if len(self._telemetry_scope_drops) > 32:
                    self._telemetry_scope_drops.popitem(last=False)

    def _queue_retirement(self, stats, telemetry, *, boundary="ring_retired", terminal_unknown=False):
        scope = stats.scope
        if scope in self._observed_retirements:
            return
        if len(self._retirements) >= _MAX_PENDING_RETIREMENTS:
            raise ContractError("retired_telemetry_backlog_full")
        try:
            status = self.view.status(scope)
        except KeyError:
            # An explicitly discarded ring can outlive its retained catalogue.
            status = dict(run_id=scope[0], bus_id=scope[1], connection_epoch=scope[2], channels={})
        local_drops = self._telemetry_scope_drops.pop(scope, 0)
        lost = stats.pending_slots + stats.source_drops + local_drops
        result = "unknown" if terminal_unknown else "missing" if lost else "complete"
        self._observed_retirements[scope] = None
        if len(self._observed_retirements) > 32:
            self._observed_retirements.popitem(last=False)
        self._retirements[scope] = dict(status=self._with_metrics(status), samples=telemetry.pop(scope, []),
                                        scope=scope, retired=boundary != "active_terminal",
                                        retired_scope_drained=result, published_ns=None,
                                        scope_end=boundary,
                                        retired_tail=dict(ring_drops=stats.source_drops, unread_slots=stats.pending_slots,
                                                          telemetry_drops=local_drops))

    def _queue_active_terminal(self, telemetry):
        scope = self.current_scope
        if scope in self._observed_retirements:
            return
        cycle_seq = self.view.terminal_cycle(scope)
        if cycle_seq <= 0:
            return
        stats = self._transport.ring_stats()
        # A pipe status can arrive before the ring reader receives the final PDO.
        # Connecting again rotates scope; a terminal scope cannot publish later PDOs.
        if stats.scope == scope and stats.last_attempt_seq >= cycle_seq and not stats.pending_slots:
            self._queue_retirement(stats, telemetry, boundary="active_terminal")

    def _flush_retirements(self):
        while self._retirements:
            scope, packet = next(iter(self._retirements.items()))
            if not _offer(self.telemetry, dict(packet, published_ns=time.perf_counter_ns())):
                return False
            self._retirements.pop(scope)
        return True

    def _read_and_stage(self, telemetry):
        pending = self._read_samples()
        if self.tail_drain_state == "unknown":
            return 0
        stats = self._transport.retired_ring_stats()
        scope = pending[0].scope if pending else None
        # The transport can retire the ring while returning its last batch. A
        # marker for that ring can only be queued after staging that batch.
        split = len(stats)
        for index, retired in enumerate(stats):
            if retired.scope == scope:
                split = index
                break
            self._queue_retirement(retired, telemetry)
        self._flush_retirements()
        if pending:
            self._stage(pending, telemetry, retiring=split < len(stats))
        for retired in stats[split:]:
            self._queue_retirement(retired, telemetry)
        self._queue_active_terminal(telemetry)
        self._flush_retirements()
        return len(pending)

    def _sample_loop(self):
        telemetry = self._staged_telemetry
        next_status = time.monotonic()
        try:
            while not self._io_stop.is_set():
                self._transport.wait_samples(timeout=_SOURCE_INTERVAL)
                for _ in range(4):
                    count = self._read_and_stage(telemetry)
                    if self.tail_drain_state == "unknown":
                        return
                    if count < 256:
                        break
                if time.monotonic() >= next_status:
                    self._flush_telemetry(telemetry)
                    next_status = time.monotonic() + _STATUS_INTERVAL
                self._mark("samples")
        finally:
            if self.tail_drain_state != "unknown":
                self._flush_telemetry(telemetry)

    def _stage(self, pending, telemetry, *, retiring=False):
        scope = pending[0].scope
        # The transport drains retired rings first. Preserve that ordering when
        # the new scope's first batch also meets the local publication limit.
        for earlier in tuple(telemetry):
            if earlier != scope:
                self._publish_telemetry(earlier, telemetry.pop(earlier))
        samples, profiles = self.view.samples(pending,with_profiles=True)
        batch = telemetry.setdefault(scope, [])
        batch.extend(row.copy() for row in samples)
        self._publish_source(scope, samples, profiles)
        if len(batch) >= _MAX_TELEMETRY_SAMPLES and not retiring:
            self._publish_telemetry(scope, telemetry.pop(scope))

    def _flush_telemetry(self, telemetry):
        self._flush_retirements()
        scope = self.current_scope
        rows = telemetry.pop(scope, [])
        state = self.view.status(scope)
        watermark = scope, status_order(state), state.get("connection")
        if rows or watermark != self._telemetry_watermark:
            self._publish_telemetry(scope, rows)
        if watermark != self._telemetry_watermark:
            self._publish_source(scope, [])
            self._telemetry_watermark = watermark

    def _finish(self, transport):
        process = self._process
        try:
            if process is not None and process.poll() is None:
                if transport is not None and not transport.closed:
                    try:
                        transport.stop()
                    except OSError:
                        pass
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=.5)
            self._io_stop.set()
            for thread in self._tasks:
                thread.join(.35)
            if transport is not None and not transport.closed:
                self._drain_messages(.1)
                if self._samples_thread is not None and self._samples_thread.is_alive():
                    self._tail_unknown("采样线程在停机期限内未退出，剩余采样量无法确认")
                else:
                    self._drain_sample_tail()
            elif transport is not None:
                self._tail_unknown("IPC 已关闭，无法确认最后已发布的采样是否全部读取")
            else:
                self.tail_drain_state = "not_opened"
        except (OSError, TimeoutError, ContractError, subprocess.TimeoutExpired) as exc:
            self._tail_unknown("停机排空未完成，剩余采样量无法确认")
            self._fail(f"原生通信进程收尾失败：{exc}")
        finally:
            self._io_stop.set()
            try:
                if transport is not None:
                    active = [thread for thread in self._tasks if thread.is_alive()]
                    if active:
                        # close() takes the IPC I/O locks. Let their owners leave before unmapping.
                        Thread(target=self._close_after_threads, args=(transport, active), daemon=True,
                               name=f"EtherCAT-{self.bus_id}-deferred-close").start()
                    else:
                        transport.close()
            finally:
                self._done.set()

    @staticmethod
    def _close_after_threads(transport, threads):
        for thread in threads:
            thread.join()
        transport.close()

    def _tail_unknown(self, text):
        if self.tail_drain_state == "unknown":
            return
        self.tail_drain_state = "unknown"
        self._metric("tail_drain_incomplete", 1)
        self._publish_event(dict(kind="diagnostic", category="runtime", severity="warning", message=text,
                                 details=dict(run_id=self.run_id, bus_id=self.bus_id,
                                              connection_epoch=self.current_scope[2], discarded_samples=None,
                                              occurred_ns=time.perf_counter_ns())))

    def _drain_sample_tail(self):
        # The normal reader has joined. Include its already-decoded tail, even
        # if the final HELLO changed the scope before the next 50 ms flush.
        telemetry = self._staged_telemetry
        # The process is stopped and the normal reader has joined. Three retained
        # 1024-slot rings fit in this bounded drain, including the active ring.
        try:
            for _ in range(16):
                count = self._read_and_stage(telemetry)
                if not count:
                    self.tail_drain_state = "complete"
                    break
            else:
                self._tail_unknown("停机采样超过排空批次上限，未读数量无法确认")
            final = self._transport.ring_stats()
            confirmed = self.shutdown_record is not None and self.tail_drain_state == "complete"
            if final.pending_slots:
                self._tail_unknown("停机后当前采样环仍有未读记录")
            self._queue_retirement(final, telemetry, boundary="producer_exit", terminal_unknown=not confirmed)
        finally:
            self._flush_telemetry(telemetry)
        deadline = time.monotonic() + .2
        while not self._flush_retirements():
            if time.monotonic() >= deadline:
                self._tail_unknown("遥测队列未腾出空间，未能送达连接采样结束标记")
                break
            time.sleep(_SOURCE_INTERVAL)
