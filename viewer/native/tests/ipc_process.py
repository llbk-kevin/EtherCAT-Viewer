"""Windows CTest. A real Python manager and native child share versioned objects."""
import contextlib
import ctypes as ct
import mmap
import os
import struct
import subprocess
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from viewer.contracts import FrameKind, RingLayout, encode_frame, decode_frame, frame_body_length


def pipe_for(token, child):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        try:
            return open(r"\\.\pipe\ecv-" + token, "r+b", buffering=0)
        except FileNotFoundError:
            if child.poll() is not None:
                raise AssertionError(f"child exited before HELLO: {child.returncode}")
            time.sleep(.01)
    raise TimeoutError("native pipe")


def read_exact(pipe, count):
    parts = bytearray()
    while len(parts) < count:
        chunk = pipe.read(count - len(parts))
        if not chunk:
            raise EOFError()
        parts.extend(chunk)
    return parts


def read_frame(pipe):
    header = bytes(read_exact(pipe, 12))
    return decode_frame(header + read_exact(pipe, frame_body_length(header)))


def write_frame(pipe, kind, payload):
    data = memoryview(encode_frame(kind, payload))
    while data:
        size = pipe.write(data)
        assert size
        data = data[size:]


def exchange(pipe, scope, index, action, args=None, *, response=True):
    write_frame(pipe, FrameKind.COMMAND, dict(**scope, command_id=index, action=action, write_generation=1,
                deadline_ns=time.perf_counter_ns() + 1_000_000_000, args=args or {}))
    if response:
        kind, reply = read_frame(pipe)
        assert kind == FrameKind.RESULT and reply["command_id"] == index and reply["state"] == "final"
        return reply["result"]


def handshake(pipe, stack, base, expected_epoch):
    kind, hello = read_frame(pipe)
    assert kind == FrameKind.HELLO and hello["clock_hz"] == 10**9
    scope = {key: hello[key] for key in ("run_id", "bus_id", "connection_epoch")}
    assert scope == dict(run_id="实测", bus_id="总线", connection_epoch=expected_epoch)
    layout = RingLayout(**scope, capacity=hello["capacity"], slot_bytes=hello["slot_bytes"],
                        first_cycle_seq=hello["first_cycle_seq"])
    ring = stack.enter_context(mmap.mmap(-1, layout.mapping_bytes, base + "-ring-" + layout.prefix()[-32:].hex()[:16]))
    layout.verify(ring[:320], mapping_bytes=len(ring))
    write_frame(pipe, FrameKind.HELLO, hello)
    return scope, layout, ring


def install_atomics(dll_path):
    dll = ct.CDLL(dll_path)
    dll.ecv_load_u64.argtypes = [ct.c_void_p]
    dll.ecv_load_u64.restype = ct.c_uint64
    dll.ecv_store_u64.argtypes = [ct.c_void_p, ct.c_uint64]
    dll.ecv_store_u64.restype = None
    dll.ecv_increment_u64.argtypes = [ct.c_void_p]
    dll.ecv_increment_u64.restype = ct.c_uint64
    return dll


def at(region, pos):
    return ct.addressof(ct.c_char.from_buffer(region, pos))


def run(exe, dll):
    token = uuid.uuid4().hex
    base = "Local\\ecv-" + token
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        scope, layout, ring = handshake(pipe, stack, base, "old")
        control = stack.enter_context(mmap.mmap(-1, 64, base + "-control"))
        assert struct.unpack_from("<4sHH", control) == (b"ECVH", 1, 64)
        assert dll.ecv_increment_u64(at(control, 8)) == 1
        before = time.perf_counter_ns()
        dll.ecv_store_u64(at(control, 16), before)
        dll.ecv_store_u64(at(control, 40), 42)
        result = exchange(pipe, scope, 1, "control")
        assert before <= result["clock"] <= time.perf_counter_ns()
        assert (result["lease"], result["emergency"], result["generation"]) == (before, 1, 42)
        assert dll.ecv_load_u64(at(control, 32)) == 1
        assert exchange(pipe, scope, 2, "produce", {"count": 3}) == {"drops": 1}
        assert [dll.ecv_load_u64(at(ring, k)) for k in (64, 128, 192, 256)] == [2, 0, 3, 1]
        for i in range(2):
            seq, payload = layout.unpack_slot(ring[320 + i*64:384 + i*64])
            assert seq == i+1 == struct.unpack("<Q", payload)[0]
        dll.ecv_store_u64(at(ring, 128), 2)
        assert exchange(pipe, scope, 3, "produce", {"count": 1}) == {"drops": 1}
        assert layout.unpack_slot(ring[320:384])[0] == 4
        old_header = bytes(ring[:320])
        exchange(pipe, scope, 4, "change", response=False)
        scope, _, new_ring = handshake(pipe, stack, base, "new")
        assert new_ring[:320] != old_header and new_ring[64:320] == bytes(256)
        exchange(pipe, scope, 1, "produce", {"count": 1})
        assert ring[:320] == old_header and dll.ecv_load_u64(at(new_ring, 64)) == 1
        # The fixture exits inside an actual production offer after writing the slot header.
        exchange(pipe, scope, 2, "partial", response=False)
        assert child.wait(4) == 37
        assert struct.unpack_from("<QII", new_ring, 384) == (2, 48, 0)
        assert dll.ecv_load_u64(at(new_ring, 64)) == 1
        assert dll.ecv_load_u64(at(new_ring, 192)) == 2


def stop_while_blocked(exe, dll):
    token = uuid.uuid4().hex
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        kind, _ = read_frame(pipe)
        assert kind == FrameKind.HELLO
        # Reader has an incomplete header. Emergency stop is independent of the pipe.
        pipe.write(b"EC")
        region = stack.enter_context(mmap.mmap(-1, 64, "Local\\ecv-" + token + "-control"))
        dll.ecv_store_u64(at(region, 24), 1)
        assert child.wait(2) == 0


def slow_pipe_reader(exe, dll):
    token = uuid.uuid4().hex
    base = "Local\\ecv-" + token
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        scope, _, _ = handshake(pipe, stack, base, "old")
        control = stack.enter_context(mmap.mmap(-1, 64, base + "-control"))
        dll.ecv_store_u64(at(control, 8), 2)
        exchange(pipe, scope, 1, "fill-events", response=False)
        deadline = time.monotonic() + 2
        while dll.ecv_load_u64(at(control, 32)) != 2:
            if time.monotonic() >= deadline:
                raise TimeoutError("communication executor blocked in outgoing queue")
            time.sleep(.001)
        dll.ecv_store_u64(at(control, 24), 1)
        assert child.wait(2) == 0, "stalled pipe writer prevented native stop"


def incompatible_client(exe):
    token = uuid.uuid4().hex
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        kind, hello = read_frame(pipe)
        wrong_version = bytearray(encode_frame(kind, hello))
        struct.pack_into("<H", wrong_version, 4, 2)
        pipe.write(wrong_version)
        assert child.wait(2) == 5, "incompatible protocol was accepted"


def priority_lanes(exe, dll):
    token = uuid.uuid4().hex
    base = "Local\\ecv-" + token
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        scope, _, _ = handshake(pipe, stack, base, "old")
        control = stack.enter_context(mmap.mmap(-1, 64, base + "-control"))
        dll.ecv_store_u64(at(control, 8), 1)
        exchange(pipe, scope, 1, "priorities", response=False)
        deadline = time.monotonic() + 2
        while dll.ecv_load_u64(at(control, 32)) != 1:
            if time.monotonic() >= deadline:
                raise TimeoutError("fault producer blocked")
            time.sleep(.001)
        names = []
        ordinary = None
        while ordinary is None or len(names) < ordinary + 2:
            kind, p = read_frame(pipe)
            if kind == FrameKind.RESULT:
                ordinary = p["result"]["accepted"]
                names.append("result")
            else:
                names.append(p["name"])
            assert len(names) <= 202
        assert names.count("load") == ordinary
        assert names.index("result") < len(names)-1 and names.index("diagnostic") < len(names)-1
        assert names[-1] == "load", "slow telemetry blocked critical notifications"
        dll.ecv_store_u64(at(control, 24), 1)
        assert child.wait(2) == 0


def final_receipt(exe, dll):
    token = uuid.uuid4().hex
    base = "Local\\ecv-" + token
    with contextlib.ExitStack() as stack:
        child = subprocess.Popen([exe, "--peer", token, str(os.getpid())])
        stack.callback(lambda: child.wait(5))
        stack.callback(child.kill)
        pipe = stack.enter_context(pipe_for(token, child))
        scope, _, _ = handshake(pipe, stack, base, "old")
        control = stack.enter_context(mmap.mmap(-1, 64, base + "-control"))
        assert exchange(pipe, scope, 1, "finish") == {"finished": True}
        time.sleep(.05)
        assert child.poll() is None, "writer exited with a result still unacknowledged"
        dll.ecv_increment_u64(at(control, 48))
        assert child.wait(2) == 0


def orphan_parent(exe):
    token = uuid.uuid4().hex
    child = subprocess.Popen([exe, "--peer", token, str(os.getpid())], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        with pipe_for(token, child) as pipe:
            kind, _ = read_frame(pipe)
            assert kind == FrameKind.HELLO
            print(child.pid, flush=True)
            sys.stdin.buffer.read(1)
    finally:
        child.kill()
        child.wait(4)


def parent_death(exe):
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [ct.c_uint32, ct.c_int, ct.c_uint32]
    kernel.OpenProcess.restype = ct.c_void_p
    kernel.WaitForSingleObject.argtypes = [ct.c_void_p, ct.c_uint32]
    kernel.CloseHandle.argtypes = [ct.c_void_p]
    proc = subprocess.Popen([sys.executable, "-P", "-X", "utf8", __file__, "--orphan-parent", exe],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        pid = int(proc.stdout.readline())
        handle = kernel.OpenProcess(0x00100000, 0, pid)  # SYNCHRONIZE
        assert handle
        try:
            proc.kill()
            proc.wait(2)
            assert kernel.WaitForSingleObject(handle, 2000) == 0, "orphan held its IPC objects"
        finally:
            kernel.CloseHandle(handle)
    finally:
        proc.kill()
        proc.wait(2)
        proc.stdin.close()
        proc.stdout.close()


if __name__ == "__main__":
    if sys.argv[1] == "--orphan-parent":
        orphan_parent(sys.argv[2])
    else:
        atomic = install_atomics(sys.argv[2])
        run(sys.argv[1], atomic)
        stop_while_blocked(sys.argv[1], atomic)
        slow_pipe_reader(sys.argv[1], atomic)
        incompatible_client(sys.argv[1])
        priority_lanes(sys.argv[1], atomic)
        final_receipt(sys.argv[1], atomic)
        parent_death(sys.argv[1])
