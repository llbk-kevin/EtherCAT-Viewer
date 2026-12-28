"""仅测试本检出生成的 Windows 单文件。显式执行两轮断开启动、HTTP/WS 探测及 Ctrl+C。"""
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
HOST = "http://127.0.0.1:8765"


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def digest(file):
    with file.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def local_build(root, version, commit):
    folder = root / "dist"
    exe = folder / f"EtherCAT-Viewer-v{version}-windows-x64.exe"
    names = [exe, exe.with_suffix(".exe.sha256"), exe.with_suffix(".exe.manifest.json")]
    for file in names:
        require(file.is_file() and file.resolve() == file and file.parent == folder, f"缺少本地构建文件或路径异常 {file}")
    report = json.loads(names[2].read_text(encoding="utf-8"))
    checksum = digest(exe)
    require(report["application"]["git_head"] == commit and report["native"]["app_version"] == version,
            "请从当前 Git 提交重新构建")
    require(report["asset"] == dict(name=exe.name, size_bytes=exe.stat().st_size, sha256=checksum)
            and names[1].read_text(encoding="utf-8").strip() == checksum + "  " + exe.name,
            "EXE、校验值与构建清单不一致")
    return exe, checksum


def check_port():
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind(("127.0.0.1", 8765))


class Console:
    """只允许在新建的专用控制台中发送停止事件。失败时只回收本次启动的作业。"""
    def __init__(self):
        win = self.win = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = wintypes.HANDLE
        win.CreateJobObjectW.restype = handle
        win.AssignProcessToJobObject.argtypes = (handle, handle)
        win.TerminateJobObject.argtypes = (handle, wintypes.UINT)
        win.CloseHandle.argtypes = (handle,)
        win.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        win.OpenProcess.restype = handle
        win.IsProcessInJob.argtypes = (handle, handle, ctypes.POINTER(wintypes.BOOL))
        require(not self.children(), "启动前控制台并非独占")

    def children(self):
        pids = (wintypes.DWORD*32)()
        count = self.win.GetConsoleProcessList(pids, len(pids))
        require(0 < count < len(pids) and os.getpid() in pids[:count], "无法核对控制台进程")
        return set(pids[:count]) - {os.getpid()}

    def stop(self, job, child):
        others = self.children()
        require(child.pid in others, "测试进程未附加到独立控制台")
        for pid in others:
            process = self.win.OpenProcess(0x1000, False, pid)
            require(process, "无法确认控制台进程身份")
            try:
                member = wintypes.BOOL()
                require(self.win.IsProcessInJob(process, job, ctypes.byref(member)) and member.value,
                        "发现不属于试次的进程，已取消发送 Ctrl+C")
            finally:
                self.win.CloseHandle(process)
        previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            require(self.win.GenerateConsoleCtrlEvent(0, 0), "发送 Ctrl+C 失败")
            require(child.wait(17) == 0, "EXE 退出码非零")
        finally:
            signal.signal(signal.SIGINT, previous)
        require(not self.children(), "仍有控制台进程未退出")

    def exercise(self, exe, folder, env, verify):
        require(not self.children(), "存在未退出的进程")
        check_port()
        job = self.win.CreateJobObjectW(None, None)
        require(job, "无法建立测试作业")
        try:
            with (folder / "service.log").open("ab") as log:
                proc = subprocess.Popen([exe], cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                        stdout=log, stderr=log)
                if not self.win.AssignProcessToJobObject(job, int(proc._handle)):
                    proc.terminate()
                    proc.wait(10)
                    raise ctypes.WinError()
                try:
                    result = verify(proc)
                    self.stop(job, proc)
                finally:
                    if proc.poll() is None or self.children():
                        self.win.TerminateJobObject(job, 1)
                        proc.wait(10)
        finally:
            self.win.CloseHandle(job)
        check_port()
        return result


def child(folder):
    # 由独立控制台内的测试驱动导入。待测 EXE 没有 Python 或 npm 路径。
    from viewer import __version__
    from viewer.settings import defaults
    from websockets.sync.client import connect

    console = Console()
    current = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    artifact, checksum = local_build(ROOT, __version__, current)
    target = folder/artifact.name
    shutil.copyfile(artifact, target)
    require(digest(target) == checksum, "单独复制的 EXE 校验失败")
    home = folder / "EtherCAT-Viewer"
    home.mkdir()
    config = home / "settings.json"
    data = defaults()
    data["startup"].update(open_browser=False, minimized=False, login=False)
    bus, = data["buses"]
    require(not bus["hardware"]["interface"] and not bus["startup"]["auto_connect"]
            and not bus["bridge"]["cards"], "默认配置不再满足离线测试条件")
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith(("PYTHON", "PIP_", "_PYI_", "ETHERCAT_"))}
    env.update(LOCALAPPDATA=str(folder), TEMP=str(folder), TMP=str(folder), PATH=str(Path(env["SYSTEMROOT"])/"System32"))
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read(path):
        with opener.open(HOST+path, timeout=3) as response:
            require(response.status == 200 and response.url == HOST+path, "测试服务响应错误")
            return response.read()

    def verify(proc):
        until = time.monotonic()+30
        while time.monotonic() < until and proc.poll() is None:
            try:
                state = json.loads(read("/api/status"))
            except OSError:
                time.sleep(.15)
                continue
            require(state["bus_id"] == bus["id"], "当前端口不属于本次单文件测试")
            if state.get("run_id") and state.get("connection_epoch") and state.get("status_revision"):
                break
            time.sleep(.15)
        else:
            raise RuntimeError("未取得管理服务与原生进程的联合状态")
        require(state["app_version"] == __version__ and state["connection"] == "DISCONNECTED"
                and not state["armed"] and not state["bridge"]["active"] and not state.get("service_error"),
                "测试服务未保持离线锁定")
        require(b"EtherCAT" in read("/") and b"connect-src 'none'" in read("/static/ui/replay.html"),
                "管理页或离线回放资源缺失")
        with connect("ws://127.0.0.1:8765/ws", origin=HOST, open_timeout=4, close_timeout=1, proxy=None) as ws:
            message = json.loads(ws.recv(timeout=4))
            require(message.get("kind") == "hello" and message.get("bus_id") == bus["id"], "WS 首包不符")
        return state["run_id"]

    runs = []
    for _ in range(2):
        ident = console.exercise(target, folder, env, verify)
        require(json.loads(config.read_text(encoding="utf-8")) == data, "隔离配置出现意外改动")
        log = home / "logs/backend-shutdown.jsonl"
        events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
        receipts = [e for e in events if e.get("event") == "native_cleanup" and e.get("run_id") == ident]
        require(len(receipts) == 1 and receipts[0]["was_online"] is False, "独立原生进程的退出记录不符")
        require(events[-1].get("event") == "service_stop" and events[-1].get("reason") == "ctrl_c"
                and sum(e.get("event") == "service_stop" for e in events) == len(runs)+1, "Ctrl+C 未正常退出")
        runs.append(ident)
    require(len(set(runs)) == 2, "重启后未建立新进程身份")
    report = dict(schema=1, kind="offline_exe", passed=True, version=__version__, git_head=current,
                  sha256=checksum, run_ids=runs, was_online=False, port_released=True, exit_reason="ctrl_c")
    (folder/"report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")


def run():
    if sys.platform != "win32":
        raise ValueError("仅支持 Windows x64")
    import websockets
    folder = ROOT / "logs/experiments" / ("离线 单文件 " + uuid4().hex)
    folder.mkdir(parents=True)
    require(folder.resolve().is_relative_to(ROOT), "实验路径超出检出目录")
    check_port()
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    with (folder/"test.log").open("xb") as log:
        result = subprocess.run([sys._base_executable, "-I", "-B", "-X", "utf8", Path(__file__).resolve(),
                                 folder.name, Path(websockets.__file__).resolve().parents[1]],
                                cwd=ROOT, stdout=log, stderr=log, startupinfo=info,
                                creationflags=subprocess.CREATE_NEW_CONSOLE, timeout=125)
    require(result.returncode == 0, f"单文件实启失败，详见 {folder}")
    return dict(json.loads((folder/"report.json").read_text(encoding="utf-8")), evidence=str(folder))


if __name__ == "__main__":
    import re
    require(len(sys.argv) == 3 and re.fullmatch(r"离线 单文件 [0-9a-f]{32}", sys.argv[1]),
            "请用 python -m tests.experiments package --run-local-exe 启动")
    sys.path[:0] = [str(ROOT), sys.argv[2]]
    child(ROOT / "logs/experiments" / sys.argv[1])
