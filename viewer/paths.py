import os
from pathlib import Path
import sys


FRONTEND_BUILD_DIR = "build/frontend"
FRONTEND_BUNDLE_DIR = "viewer/static/ui"


def frontend_root():
    if getattr(sys, "frozen", False):
        extracted = getattr(sys, "_MEIPASS", None)
        if not extracted:
            raise FileNotFoundError("无法确定单文件 EXE 的前端资源目录。")
        return Path(extracted).resolve() / FRONTEND_BUNDLE_DIR
    return Path(__file__).resolve().parents[1] / FRONTEND_BUILD_DIR


def data_root():
    if getattr(sys, "frozen", False):
        local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return local / "EtherCAT-Viewer"
    return Path(__file__).resolve().parent.parent


def powershell_path():
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    return str(system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
