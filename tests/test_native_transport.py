import os
from pathlib import Path
import struct
import subprocess
import threading
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from viewer.contracts import Command, ContractError, CycleIdentity, FrameKind, decode_frame
from viewer.native import (
    NativeTransport, SampleConnection, SampleError, SampleHealth, SampleReceipt, SampleTypedKind,
    decode_sample,
)
from viewer.native.transport import (
    SAMPLE_AI, SAMPLE_AO, SAMPLE_HEADER, SAMPLE_TYPED, _Pipe, _ReadRing, _UnstartedWriteTimeout,
)


SCOPE = ("传输实测", "总线", "old")
COUNTER = (1 << 62) + 123
RAW_COUNTER = -(1 << 62) + 37
RAW_BITS = (1 << 64) - 65
ROOT = Path(__file__).resolve().parents[1]
NATIVE_BUILD = ROOT / "build" / "native" / "Release"


def sample_bytes(*, ai_count=1, ao_count=1, typed_count=2, flags=15):
    ai = SAMPLE_AI.pack(-123, 2, 19, 7, 15, -0.5, 6.25)
    ao = SAMPLE_AO.pack(0.5, 0.55, 0.500244140625, 3, 0, 0.5, 0.0)
    counter = SAMPLE_TYPED.pack(1, 64, 7, 0, 0, 0, RAW_COUNTER, RAW_BITS, COUNTER,
                                0.0, 0.0, 1000, 1234.5)
    temperature = SAMPLE_TYPED.pack(2, 16, 0, 0, 0, 0, 0, 0, 0, 0.0, 0.1, 0, 0.0)
    body = ai * ai_count + ao * ao_count + (counter + temperature) * (typed_count // 2)
    if typed_count % 2:
        body += counter
    return SAMPLE_HEADER.pack(
        b"ECVS", 1, SAMPLE_HEADER.size, SAMPLE_HEADER.size + len(body),
        ai_count, ao_count, typed_count, 2, 3, 1, 2000000, 2000010, 2000040, 2000055, 2000060,
        1, -50, -1, 8, flags, 2, 3, 1, 3, 2, bytes(7), 2 if flags & 8 else 1, 1000000, 1000000, 15, 4, 3,
        2000041 if flags & 4 else 0, 2000051 if flags & 4 else 0, 8 if flags & 4 else 0, 0,
    ) + body


class NativeSampleTests(unittest.TestCase):
    def test_cycle_and_channel_decoding_preserve_kind_and_precision(self):
        identity = CycleIdentity(*SCOPE, 2)
        payload = sample_bytes()
        sample = decode_sample(payload, identity, (1, 1, 2))
        self.assertEqual((SAMPLE_HEADER.size, SAMPLE_AI.size, SAMPLE_AO.size, SAMPLE_TYPED.size),
                         (200, 32, 48, 72))
        self.assertEqual(struct.unpack_from("<4sHHI", payload), (b"ECVS", 1, 200, len(payload)))
        self.assertEqual(struct.unpack_from("<Q", payload, 24), (2,))
        self.assertEqual(struct.unpack_from("<I", payload, 112), (15,))
        self.assertEqual(struct.unpack_from("<QQi", payload, 176), (2000041, 2000051, 8))
        self.assertEqual(struct.unpack_from("<dd", payload, 200 + 32 + 32), (0.5, 0.0))
        self.assertEqual(struct.unpack_from("<q", payload, 200 + 32 + 48 + 32), (COUNTER,))
        self.assertEqual(sample.identity, identity)
        self.assertEqual((sample.scheduled_seq, sample.missed_slots), (3, 1))
        self.assertEqual((sample.send_ns, sample.receive_ns, sample.published_ns), (2000010, 2000040, 2000060))
        self.assertEqual((sample.period_ns, sample.interval_ns, sample.parsing_ns, sample.management_ns,
                          sample.command_ns), (1000000, 1000000, 15, 4, 3))
        self.assertEqual((sample.wkc, sample.expected_wkc, sample.dc_time_ns), (-1, 8, -50))
        self.assertEqual((sample.health, sample.connection, sample.error),
                         (SampleHealth.DEGRADED, SampleConnection.OPERATIONAL, SampleError.NO_FRAME))
        self.assertEqual((sample.last_ack_seq, sample.output), (1, SampleReceipt.UNKNOWN))
        self.assertEqual((sample.safety_cycle_seq, sample.safety), (2, SampleReceipt.ACKNOWLEDGED))
        self.assertTrue(sample.safety_attempted)
        self.assertEqual((sample.safety_send_ns, sample.safety_receive_ns, sample.safety_wkc),
                         (2000041, 2000051, 8))
        self.assertEqual((sample.ai[0].raw, sample.ai[0].flags, sample.ai[0].present, sample.ai[0].status),
                         (-123, 2, 19, 7))
        self.assertEqual((sample.ai[0].voltage, sample.ai[0].engineering), (-0.5, 6.25))
        self.assertEqual((sample.ao[0].requested, sample.ao[0].drive, sample.ao[0].confirmed),
                         (0.5, 0.55, 0.500244140625))
        self.assertEqual((sample.ao[0].last_ack_target, sample.ao[0].safety_target), (0.5, 0.0))
        counter, temperature = sample.typed
        self.assertEqual(counter.kind, SampleTypedKind.COUNTER)
        self.assertIs(type(counter.value), int)
        self.assertEqual((counter.value, counter.raw, counter.raw_bits), (COUNTER, RAW_COUNTER, RAW_BITS))
        self.assertEqual((counter.period_ns, counter.frequency_hz), (1000, 1234.5))
        self.assertEqual(temperature.kind, SampleTypedKind.TEMPERATURE)
        self.assertFalse(temperature.valid)
        self.assertIsNone(temperature.value)

    def test_later_ordinary_exchange_preserves_known_safety_wkc(self):
        historical = decode_sample(sample_bytes(flags=7), CycleIdentity(*SCOPE, 2))
        self.assertFalse(historical.safety_attempted)
        self.assertEqual((historical.safety_cycle_seq, historical.safety_wkc), (1, 8))
        self.assertEqual((historical.safety_send_ns, historical.safety_receive_ns), (2000041, 2000051))

    def test_nullable_fields_and_dynamic_channel_counts(self):
        identity = CycleIdentity(*SCOPE, 2)
        sample = decode_sample(sample_bytes(ai_count=37, ao_count=29, typed_count=19, flags=0), identity)
        self.assertIsNone(sample.wkc)
        self.assertIsNone(sample.dc_time_ns)
        self.assertIsNone(sample.safety_wkc)
        self.assertFalse(sample.safety_attempted)
        self.assertEqual((len(sample.ai), len(sample.ao), len(sample.typed)), (37, 29, 19))
        with self.assertRaisesRegex(ContractError, "sample_catalog_mismatch"):
            decode_sample(sample_bytes(), identity, (4, 8, 16))

    def test_rejects_invalid_versions_lengths_states_and_nonfinite_values(self):
        identity = CycleIdentity(*SCOPE, 2)
        valid = sample_bytes()
        cases = (
            ("invalid_sample_version", 4, "<H", 2),
            ("invalid_sample_version", 6, "<H", 128),
            ("invalid_sample_length", 8, "<I", len(valid) - 1),
            ("invalid_sample_length", 12, "<I", 0xFFFFFFFF),
            ("invalid_sample_sequence", 24, "<Q", 9),
            ("invalid_sample_flags", 112, "<I", 16),
            ("invalid_sample_flags", 128, "<Q", 1),
            ("invalid_sample_flags", 196, "<I", 1),
            ("invalid_sample_flags", 127, "<B", 1),
            ("invalid_sample_state", 119, "<B", 99),
            ("invalid_sample_number", SAMPLE_HEADER.size + 16, "<d", float("nan")),
            ("invalid_sample_ao_state", SAMPLE_HEADER.size + SAMPLE_AI.size + 28, "<I", 1),
            ("invalid_sample_typed_kind", SAMPLE_HEADER.size + SAMPLE_AI.size + SAMPLE_AO.size, "<B", 99),
        )
        for code, offset, fmt, value in cases:
            with self.subTest(code=code, offset=offset), self.assertRaisesRegex(ContractError, code):
                data = bytearray(valid)
                struct.pack_into(fmt, data, offset, value)
                decode_sample(bytes(data), identity)
        for value in (valid[:-1], valid + b"\0", b"ECSV"):
            with self.subTest(length=len(value)), self.assertRaisesRegex(ContractError, "invalid_sample_length"):
                decode_sample(value, identity)


@unittest.skipUnless(os.name == "nt", "Windows shared IPC fixture")
class NativeTransportTests(unittest.TestCase):
    def start_fixture(self):
        executable = Path(os.environ.get("ETHERCAT_VIEWER_TRANSPORT_FIXTURE",
                                         NATIVE_BUILD / "transport_fixture.exe"))
        dll = Path(os.environ.get("ETHERCAT_VIEWER_ATOMIC_DLL", NATIVE_BUILD / "viewer-atomic.dll"))
        if not executable.is_file() or not dll.is_file():
            if "ETHERCAT_VIEWER_TRANSPORT_FIXTURE" in os.environ or "ETHERCAT_VIEWER_ATOMIC_DLL" in os.environ:
                self.fail(f"native fixture artifacts missing: {executable}, {dll}")
            self.skipTest("build transport_fixture.exe and viewer-atomic.dll to exercise shared Windows IPC")
        token = uuid4().hex
        process = subprocess.Popen([executable, token, str(os.getpid())], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        self.addCleanup(self.finish_fixture, process)
        return token, dll, process

    @staticmethod
    def finish_fixture(process):
        try:
            if process.poll() is None:
                process.kill()
            process.wait(5)
        finally:
            process.stderr.close()

    def until_messages(self, client, condition):
        messages = []
        deadline = time.monotonic() + 3
        while not condition(messages) and time.monotonic() < deadline:
            messages.extend(client.read_messages(timeout=0.1))
        self.assertTrue(condition(messages), messages)
        return messages

    def test_native_pipe_ring_control_scope_and_terminal_record(self):
        token, dll, process = self.start_fixture()
        initial_progress = time.perf_counter_ns()
        with NativeTransport.open(token, *SCOPE[:2], atomic_library=dll,
                                  write_generation=1, progress_ns=initial_progress) as client:
            self.assertEqual(client.current_scope, SCOPE)
            self.assertEqual(client.handshake["slot_bytes"], 512)
            self.assertEqual(client.read_messages(timeout=0.02), [])
            self.assertTrue(client.wait_samples(3))
            stats = client.ring_stats()
            self.assertEqual((stats.write_cursor, stats.read_cursor, stats.last_attempt_seq, stats.source_drops),
                             (2, 0, 3, 1))
            first, = client.read_samples(limit=1, expected_counts_by_scope={SCOPE: (1, 1, 2)})
            self.assertEqual(first.cycle_seq, 1)
            self.assertEqual(first.wkc, 8)
            self.assertTrue(first.safety_attempted)
            self.assertEqual(first.safety_wkc, 8)
            self.assertEqual(first.ao[0].safety_target, 0.0)
            self.assertEqual(first.typed[0].value, COUNTER)
            self.assertEqual(first.typed[0].raw_bits, RAW_BITS)
            self.assertEqual(first.ai[0].voltage, -0.5)
            self.assertIsNone(first.typed[1].value)
            self.assertEqual(client.ring_stats().read_cursor, 1)

            progress = time.perf_counter_ns()
            self.assertEqual(client.heartbeat(1, progress), progress)
            self.assertEqual(client.read_messages(timeout=0.02), [])
            self.assertEqual(client.heartbeat(2, progress), progress)
            with self.assertRaisesRegex(ContractError, "stale_write_generation"):
                client.heartbeat(1, progress)
            with self.assertRaisesRegex(ContractError, "stale_service_progress"):
                client.heartbeat(3, progress - 1)
            with self.assertRaisesRegex(ContractError, "future_service_progress"):
                client.heartbeat(3, time.perf_counter_ns() + 1_000_000_000)
            self.assertEqual(client.emergency(), 1)

            writer_holds_lock = threading.Event()

            def hold_writer():
                with client._write_lock:
                    writer_holds_lock.set()
                    time.sleep(0.080)

            writer = threading.Thread(target=hold_writer)
            writer.start()
            try:
                self.assertTrue(writer_holds_lock.wait(1))
                with self.assertRaisesRegex(TimeoutError, "awaiting the writer"):
                    client.query(17, timeout=0.010)
            finally:
                writer.join(1)
            self.assertFalse(writer.is_alive())
            with self.assertRaisesRegex(TimeoutError, "before sending"):
                client.query(18, timeout=0.0)
            self.assertFalse(client.closed)
            self.assertEqual(client.read_messages(timeout=0.02), [])

            client.query(19)

            def query_and_emergency_acknowledged(frames):
                return client.emergency_acknowledged == 1 and any(
                    kind == FrameKind.RESULT and data["command_id"] == 19 for kind, data in frames
                )

            result = self.until_messages(client, query_and_emergency_acknowledged)
            self.assertEqual(result[-1][1]["result"], {
                "status": "fixture_ok", "initial_generation": 1, "initial_lease": initial_progress,
                "write_generation": 2, "lease_ns": progress,
            })

            pending = Command(*SCOPE, 20, 2, time.perf_counter_ns() + 5_000_000_000,
                              "change_scope", {})
            client.send_command(pending)
            new_scope = (*SCOPE[:2], "new")

            def changed(frames):
                return {kind for kind, _ in frames} >= {FrameKind.HELLO, FrameKind.RESULT}

            messages = self.until_messages(client, changed)
            self.assertEqual(client.current_scope, new_scope)
            retired_result = next(data for kind, data in messages if kind == FrameKind.RESULT)
            self.assertEqual(retired_result["connection_epoch"], "old")
            with self.assertRaisesRegex(ContractError, "stale_epoch"):
                client.send_command(pending)
            client.query(pending.command_id, connection_epoch=SCOPE[2])

            def retained_received(frames):
                return (FrameKind.RESULT, retired_result) in frames

            self.until_messages(client, retained_received)
            self.assertEqual(client.read_samples(expected_counts_by_scope={new_scope: (1, 1, 2)}), [])
            old, = client.read_samples()
            self.assertEqual((old.scope, old.cycle_seq, old.wkc), (SCOPE, 2, -1))
            self.assertIsNone(old.ai[0].voltage)
            self.assertEqual(old.output, SampleReceipt.UNKNOWN)
            self.assertEqual(old.ao[0].confirmed, 0.500244140625)
            self.assertEqual((old.ao[0].last_ack_target, old.ao[0].safety_target), (0.5, 0.0))
            self.assertFalse(old.safety_attempted)
            self.assertEqual((old.safety_cycle_seq, old.safety_wkc), (1, 8))
            self.assertEqual((old.safety_send_ns, old.safety_receive_ns), (1000041, 1000051))
            self.assertEqual(client.dropped_samples, 1)
            self.assertEqual(client.rollover_discarded_samples, 0)
            self.assertEqual(client.retired_ring_stats()[0].last_attempt_seq, 3)

            self.assertTrue(client.wait_samples(3))
            new, = client.read_samples(expected_counts_by_scope={new_scope: (1, 1, 2)})
            self.assertEqual((new.scope, new.cycle_seq), (new_scope, 1))

            client.stop()

            def shutdown_received(frames):
                return any(kind == FrameKind.EVENT and data["name"] == "shutdown" for kind, data in frames)

            terminal_messages = self.until_messages(client, shutdown_received)
            event, = [data for kind, data in terminal_messages if kind == FrameKind.EVENT]
            self.assertEqual((event["connection_epoch"], event["cycle_seq"]), ("new", 2))
            exit_code = process.wait(5)
            self.assertEqual(exit_code, 0, process.stderr.read().decode("utf-8", "replace"))
            with self.assertRaises(OSError):
                client.read_messages(timeout=0.02)
            self.assertTrue(client.peer_disconnected)
            terminal, = client.read_samples()
            self.assertEqual((terminal.scope, terminal.cycle_seq), (new_scope, 2))

    def test_catalog_callback_runs_before_initial_and_reconnect_hello_acks(self):
        token, dll, _ = self.start_fixture()
        catalogs = {}
        acknowledgements = []
        original_write = _Pipe.write

        def register_catalog(hello):
            scope = (hello["run_id"], hello["bus_id"], hello["connection_epoch"])
            self.assertNotIn(scope, catalogs)
            self.assertEqual(hello["slot_bytes"], 512)
            catalogs[scope] = (1, 1, 2)
            hello["slot_bytes"] = 24  # Changes to callback data cannot alter the HELLO echo.

        def observe_ack(pipe, data, deadline):
            kind, payload = decode_frame(data)
            if kind == FrameKind.HELLO:
                scope = (payload["run_id"], payload["bus_id"], payload["connection_epoch"])
                self.assertIn(scope, catalogs)
                self.assertEqual(payload["slot_bytes"], 512)
                acknowledgements.append(scope)
            return original_write(pipe, data, deadline)

        with patch.object(_Pipe, "write", observe_ack):
            with NativeTransport.open(token, *SCOPE[:2], atomic_library=dll,
                                      before_hello_ack=register_catalog) as client:
                self.assertEqual(acknowledgements, [SCOPE])
                self.assertTrue(client.wait_samples(3))
                pending = Command(*SCOPE, 20, 1, time.perf_counter_ns() + 5_000_000_000,
                                  "change_scope", {})
                client.send_command(pending)
                self.until_messages(client, lambda frames: any(kind == FrameKind.HELLO for kind, _ in frames))
                new_scope = (*SCOPE[:2], "new")
                self.assertEqual(acknowledgements, [SCOPE, new_scope])
                self.assertEqual(client.current_scope, new_scope)
                self.assertTrue(client.wait_samples(3))
                old = client.read_samples(expected_counts_by_scope=catalogs)
                current, = client.read_samples(expected_counts_by_scope=catalogs)
                self.assertEqual([sample.scope for sample in old], [SCOPE, SCOPE])
                self.assertEqual(current.scope, new_scope)

    def test_callback_failure_closes_new_mapping_before_reconnect_ack(self):
        token, dll, _ = self.start_fixture()
        called = []
        acknowledgements = []
        closed = []
        original_write = _Pipe.write
        original_close = _ReadRing.close

        def reject_new_scope(hello):
            epoch = hello["connection_epoch"]
            called.append(epoch)
            if epoch == "new":
                raise RuntimeError("catalog registration failed")

        def observe_ack(pipe, data, deadline):
            kind, payload = decode_frame(data)
            if kind == FrameKind.HELLO:
                acknowledgements.append(payload["connection_epoch"])
            return original_write(pipe, data, deadline)

        def observe_close(ring):
            original_close(ring)
            self.assertIsNone(ring.view.address)
            closed.append(ring.scope[2])

        with patch.object(_Pipe, "write", observe_ack), patch.object(_ReadRing, "close", observe_close):
            with NativeTransport.open(token, *SCOPE[:2], atomic_library=dll,
                                      before_hello_ack=reject_new_scope) as client:
                self.assertTrue(client.wait_samples(3))
                pending = Command(*SCOPE, 20, 1, time.perf_counter_ns() + 5_000_000_000,
                                  "change_scope", {})
                client.send_command(pending)
                with self.assertRaisesRegex(RuntimeError, "catalog registration failed"):
                    self.until_messages(client, lambda frames: any(kind == FrameKind.HELLO for kind, _ in frames))
                self.assertTrue(client.closed)
                self.assertEqual(client.current_scope, SCOPE)
        self.assertEqual(called, ["old", "new"])
        self.assertEqual(acknowledgements, ["old"])
        self.assertEqual(closed, ["new", "old"])

    def test_initial_hello_callback_must_run_synchronously(self):
        token, dll, _ = self.start_fixture()

        async def register_catalog(_):
            self.fail("asynchronous callback must never be awaited")

        with patch.object(_Pipe, "write") as write:
            with self.assertRaisesRegex(TypeError, "before_hello_ack must run synchronously"):
                NativeTransport.open(token, *SCOPE[:2], atomic_library=dll, before_hello_ack=register_catalog)
            write.assert_not_called()

    def test_actual_engine_records_keep_safety_evidence_separate_from_ordinary_cycles(self):
        executable = Path(os.environ.get("ETHERCAT_VIEWER_ENGINE_FIXTURE", NATIVE_BUILD / "test_engine.exe"))
        if not executable.is_file():
            if "ETHERCAT_VIEWER_ENGINE_FIXTURE" in os.environ:
                self.fail(f"native engine fixture missing: {executable}")
            self.skipTest("build test_engine.exe to decode actual Engine records")
        probe = subprocess.run([executable, "--wire-fixture"], capture_output=True, timeout=5,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(probe.returncode, 0, probe.stderr.decode("utf-8", "replace"))
        samples = []
        offset = 0
        while offset < len(probe.stdout):
            size, = struct.unpack_from("<I", probe.stdout, offset)
            end = offset + 4 + size
            self.assertLessEqual(end, len(probe.stdout))
            payload = probe.stdout[offset + 4:end]
            seq = SAMPLE_HEADER.unpack_from(payload)[7]
            samples.append(decode_sample(payload, CycleIdentity(*SCOPE, seq), (0, 1, 0)))
            offset = end

        initial, ordinary, lost, protected = samples
        self.assertEqual((initial.cycle_seq, ordinary.cycle_seq), (1, 2))
        self.assertTrue(initial.safety_attempted)
        self.assertFalse(ordinary.safety_attempted)
        for sample in (initial, ordinary, lost):
            self.assertEqual((sample.safety_cycle_seq, sample.safety_wkc), (1, 3))
            self.assertEqual((sample.safety_send_ns, sample.safety_receive_ns),
                             (initial.send_ns, initial.receive_ns))
            self.assertEqual((sample.safety, sample.ao[0].safety_target), (SampleReceipt.ACKNOWLEDGED, 0.0))
        self.assertEqual((lost.wkc, lost.output), (-1, SampleReceipt.UNKNOWN))
        self.assertTrue(protected.safety_attempted)
        self.assertEqual((protected.wkc, protected.safety_wkc), (1, 3))
        self.assertEqual((protected.safety_cycle_seq, protected.output, protected.safety),
                         (protected.cycle_seq, SampleReceipt.UNKNOWN, SampleReceipt.ACKNOWLEDGED))
        self.assertGreaterEqual(protected.safety_send_ns, protected.receive_ns)
        self.assertEqual((protected.ao[0].last_ack_target, protected.ao[0].safety_target), (1.0, -0.5))
        self.assertNotEqual(protected.ao[0].last_ack_target, protected.ao[0].confirmed)

    def test_explicitly_discarding_an_unmapped_retired_ring_unblocks_new_samples(self):
        token, dll, _ = self.start_fixture()
        with NativeTransport.open(token, *SCOPE[:2], atomic_library=dll) as client:
            self.assertTrue(client.wait_samples(3))
            pending = Command(*SCOPE, 20, 1, time.perf_counter_ns() + 5_000_000_000,
                              "change_scope", {})
            client.send_command(pending)

            def new_scope_announced(frames):
                return any(kind == FrameKind.HELLO for kind, _ in frames)

            self.until_messages(client, new_scope_announced)
            new_scope = (*SCOPE[:2], "new")
            catalog = {new_scope: (1, 1, 2)}
            self.assertTrue(client.wait_samples(3))
            self.assertEqual(client.read_samples(expected_counts_by_scope=catalog), [])
            self.assertEqual(client.rollover_discarded_samples, 0)
            with self.assertRaisesRegex(ContractError, "retired_ring_unavailable"):
                client.discard_retired(new_scope, reason="catalog_unavailable")
            discard = client.discard_retired(SCOPE, reason="catalog_unavailable")
            self.assertEqual(discard.reason, "catalog_unavailable")
            self.assertEqual((discard.first_cycle_seq, discard.last_cycle_seq), (1, 2))
            self.assertEqual((discard.stats.pending_slots, discard.stats.last_attempt_seq), (2, 3))
            self.assertEqual((client.rollover_discarded_samples, client.dropped_samples), (2, 1))
            self.assertEqual(client.retired_ring_discards(), (discard,))
            new, = client.read_samples(expected_counts_by_scope=catalog)
            self.assertEqual((new.scope, new.cycle_seq), (new_scope, 1))

    def test_partial_frame_timeout_closes_transport(self):
        token, dll, _ = self.start_fixture()
        with NativeTransport.open(token, *SCOPE[:2], atomic_library=dll) as client:
            with patch.object(client._pipe, "_transfer",
                              side_effect=(1, _UnstartedWriteTimeout("expired next write"))):
                with self.assertRaisesRegex(TimeoutError, "partially sending a frame"):
                    client.query(17)
            self.assertTrue(client.closed)

    def test_hello_rejects_another_run_before_acknowledging(self):
        token, dll, _ = self.start_fixture()
        with self.assertRaisesRegex(ContractError, "hello_scope_mismatch"):
            NativeTransport.open(token, "another_run", SCOPE[1], atomic_library=dll)
