import asyncio
from importlib.metadata import PackageNotFoundError, version
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Event, Thread
import webbrowser

from viewer.console import ConsoleStop, console_message, log_stop
from viewer.dependencies import runtime_versions
from viewer.settings import Settings

HOST = "127.0.0.1"
PORT = 8765
DASHBOARD_URL = f"http://{HOST}:{PORT}/"


def meets_requirements(requirements):
    for package, expected in runtime_versions(requirements).items():
        try:
            if version(package) != expected:
                return False
        except PackageNotFoundError:
            return False
    return True


def open_dashboard(requested):
    if requested.is_set():
        return
    try:
        if sys.platform == "win32":
            os.startfile(DASHBOARD_URL)
        elif not webbrowser.open_new_tab(DASHBOARD_URL):
            raise OSError("默认浏览器未能打开")
    except (OSError, webbrowser.Error) as exc:
        print(f"无法打开默认浏览器，请手动访问 {DASHBOARD_URL}（{exc}）",
              file=sys.stderr, flush=True)


def minimize_console():
    if sys.platform == "win32":
        import ctypes
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 6)


def console_keys(requested):
    if sys.platform != "win32" or sys.stdin is None or not sys.stdin.isatty():
        return
    import msvcrt
    while not requested.wait(0.1):
        if msvcrt.kbhit():
            key = msvcrt.getwch()
            if key in ("\x00", "\xe0"):
                if msvcrt.kbhit():
                    msvcrt.getwch()
            elif key.lower() == "o":
                open_dashboard(requested)


async def serve(server, requested, listener, startup=None):
    startup = startup or {"open_browser": True, "minimized": False}
    run = asyncio.create_task(server.serve(sockets=[listener]))
    announced = False
    try:
        while not run.done():
            if requested.is_set():
                server.should_exit = True
                break
            if server.started and not server.should_exit and not announced:
                announced = True
                console_message(f"服务已就绪 · {DASHBOARD_URL}")
                console_message("按 O 打开管理网页；按 Ctrl+C 或点击 × 停止服务。")
                console_message("等待连接 EtherCAT。")
                if startup["open_browser"]:
                    Thread(target=open_dashboard, args=(requested,), daemon=True).start()
                Thread(target=console_keys, args=(requested,), daemon=True).start()
                if startup["minimized"]:
                    minimize_console()
            await asyncio.wait({run}, timeout=0.05)
        await run
    finally:
        if not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


def main():
    if "--verify-install" in sys.argv[1:]:
        from viewer import __version__
        from viewer.paths import frontend_root
        from viewer.native.paths import native_binaries
        from viewer.server import app
        from viewer.replay import replay_path
        if not app.routes or not (frontend_root() / "index.html").is_file():
            raise FileNotFoundError("管理页面或服务路由不完整")
        native_binaries()
        if "connect-src 'none'" not in replay_path().read_text(encoding="utf-8"):
            raise ValueError("缺少独立离线回放页")
        print("viewer-package-ok", __version__)
        return 0
    if "--replay" in sys.argv[1:]:
        from viewer.replay import main as offline
        return offline()
    requested = Event()
    reason = "server_exit"

    def request_stop(source):
        nonlocal reason
        reason = source
        requested.set()

    def close_timeout():
        log_stop("console_close_timeout", reason=reason, zero="unknown")

    frozen = getattr(sys, "frozen", False)
    if frozen:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")

    with ConsoleStop(request_stop, close_timeout, title="EtherCAT Viewer 后端"):
        if not frozen:
            requirements = Path(__file__).resolve().parent / "requirements.txt"
            if not meets_requirements(requirements):
                subprocess.run([sys.executable, "-m", "pip", "install", "--only-binary=:all:",
                                "--require-hashes", "-r", str(requirements)], check=True)
                if not meets_requirements(requirements):
                    raise RuntimeError("运行依赖版本不一致，请按第 06 篇重新创建虚拟环境。")
        if requested.is_set():
            return 0

        import uvicorn

        # Reserve the port before starting the lifespan or spawning a bus worker.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            if sys.platform == "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind((HOST, PORT))
            except OSError as exc:
                print(f"无法监听 {HOST}:{PORT}。请检查端口是否已被占用。{exc}", file=sys.stderr)
                return 1

            console_message("正在启动 EtherCAT Viewer 后端…")
            server = uvicorn.Server(uvicorn.Config("viewer.server:app", host=HOST, port=PORT,
                                                   log_level="warning", use_colors=False, access_log=False,
                                                   timeout_graceful_shutdown=1))
            try:
                asyncio.run(serve(server, requested, listener, Settings().data["startup"]))
            except KeyboardInterrupt:
                reason = "ctrl_c"
            log_stop("service_stop", reason=reason, started=server.started)
            return 0 if server.started or requested.is_set() else 1


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
