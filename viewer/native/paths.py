"""Locate the matching Windows communication executable and atomic helper."""
from dataclasses import dataclass
import os
from pathlib import Path
import sys


CORE_NAME = "ethercat-core.exe"
ATOMIC_NAME = "viewer-atomic.dll"
BUNDLE_DIR = "viewer/native"


@dataclass(frozen=True, slots=True)
class NativeBinaries:
    executable: Path
    atomic_dll: Path


def native_binaries() -> NativeBinaries:
    override = os.environ.get("ETHERCAT_NATIVE_EXECUTABLE")
    if override:
        executable = Path(override).expanduser().resolve()
        hint = "请核对 ETHERCAT_NATIVE_EXECUTABLE 及同目录的原子访问 DLL。"
    elif getattr(sys, "frozen", False):
        extraction_root = getattr(sys, "_MEIPASS", None)
        if not extraction_root:
            raise FileNotFoundError("无法确定单文件 EXE 的运行资源目录。请重新解包启动程序。")
        executable = Path(extraction_root).resolve() / BUNDLE_DIR / CORE_NAME
        hint = "请核对单文件 EXE 的完整性。"
    else:
        root = Path(__file__).resolve().parents[2]
        executable = root / "build" / "native" / "Release" / CORE_NAME
        hint = "请在项目目录运行 python viewer/native/build.py --target ethercat-core viewer-atomic。"
    atomic = executable.with_name(ATOMIC_NAME)
    for resource in (executable, atomic):
        if not resource.is_file():
            raise FileNotFoundError(f"缺少原生通信组件 {resource}。{hint}")
    return NativeBinaries(executable, atomic)
