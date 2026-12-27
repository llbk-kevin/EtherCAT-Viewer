"""Windows 开发环境检查与离线回归入口。默认只读，不加载用户配置或网卡。"""
import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .frontend.build import TOOLCHAIN, supported_development_tools

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / "viewer/frontend"


def tool_version(name):
    command = shutil.which("npm.cmd" if name == "npm" and os.name == "nt" else name)
    if not command:
        return "未安装"
    try:
        result = subprocess.check_output([command, "--version"], text=True, encoding="utf-8", timeout=15)
        return result.splitlines()[0].strip()
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        return type(exc).__name__


def compilers(x86):
    vswhere = x86 / "Microsoft Visual Studio/Installer/vswhere.exe"
    try:
        output = subprocess.check_output([
            vswhere, "-utf8", "-products", "*", "-format", "json", "-version", "[17.0,18.0)",
            "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
        ], timeout=15)
        instances = json.loads(output.decode("utf-8-sig"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    return [row for row in instances if isinstance(row, dict) and row.get("isComplete")
            and row.get("isLaunchable", True) and row.get("installationVersion") and row.get("installationPath")]


def installed_package(name):
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return "未安装"


def inventory(*, strict=False, testing=False):
    lock = json.loads((ROOT / "viewer/native/dependencies.json").read_text(encoding="utf-8"))["toolchain"]
    issues = []

    def report(label, current, required, good, *, optional=False):
        suffix = "通过" if good else "提示" if optional else "缺项"
        print(f"{suffix}  {label}  {current}（需要 {required}）")
        if not good and not optional:
            issues.append(label)

    python = f"{sys.version_info.major}.{sys.version_info.minor}"
    report("运行平台", sys.platform, "Windows x64", sys.platform == "win32" and sys.maxsize > 2**32)
    report("Python", sys.version.split()[0], lock["python"], python == lock["python"])
    print("解释器", sys.executable)
    git = tool_version("git")
    report("git", git, "Git for Windows", git.startswith("git version "))
    for name, required in TOOLCHAIN.items():
        actual = tool_version(name).removeprefix("v")
        valid = actual == required if strict else supported_development_tools({**TOOLCHAIN, name: actual})
        report(name, actual, required if strict else f"同一主版本且不低于 {required}", valid)
    cmake = tool_version("cmake")
    report("cmake", cmake, lock["cmake"], cmake == f"cmake version {lock['cmake']}")

    x86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
    available = compilers(x86)
    pinned = [i for i in available if i["installationVersion"] == lock["visual_studio"] and
              (Path(i["installationPath"]) / "VC/Tools/MSVC" / lock["vc_tools"] / "bin/Hostx64/x64/cl.exe").is_file()]
    report("Visual Studio", ", ".join(i["installationVersion"] for i in available) or "未检测到",
           lock["visual_studio"] + " + " + lock["vc_tools"] if strict else "VS 2022 + v143 x64",
           bool(pinned if strict else available))
    sdks = sorted(p.name for p in (x86 / "Windows Kits/10/Include").glob("10.*") if (p / "um/Windows.h").is_file())
    report("Windows SDK", ", ".join(sdks) or "未检测到", lock["windows_sdk"] if strict else "已安装 Windows SDK",
           lock["windows_sdk"] in sdks if strict else bool(sdks))
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        if "==" in line and not line.lstrip().startswith("#"):
            name, expected = line.strip().split("==", 1)
            found = installed_package(name)
            report(name, found, expected, found == expected)
    pytest_version = installed_package("pytest")
    report("pytest", pytest_version, "pytest 9.x", pytest_version.startswith("9."), optional=not testing)
    installed = (UI / "node_modules/.bin/vitest.cmd").is_file()
    report("Vue 测试依赖", "已安装" if installed else "未安装", "在 viewer/frontend 执行 npm ci", installed,
           optional=not testing)
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    dll = any((path / "wpcap.dll").is_file() for path in (system, system / "Npcap"))
    report("Npcap", "找到 DLL，未访问网卡" if dll else "未找到 DLL", "实机另装并启用兼容模式", dll, optional=True)
    return issues


def run_checks(*, strict=False, package=False):
    python = [sys.executable, "-B", "-X", "utf8"]
    mode = () if strict else ("--development",)

    def run(*args, cwd=ROOT):
        print("执行", *args, flush=True)
        subprocess.run(args, cwd=cwd, check=True)

    run(*python, "viewer/native/build.py", "--test", *mode)
    run(shutil.which("npm.cmd"), "test", cwd=UI)
    run(*python, "-m", "viewer.frontend.build", "--ensure", *mode)
    run(*python, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests")
    if package:
        run(*python, "build-windows.py")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="按正式发布版本检查")
    parser.add_argument("--test", action="store_true", help="构建原生模型及网页，并执行 CTest、Vitest 与 pytest")
    parser.add_argument("--package", action="store_true", help="按发布版本完成全部回归并构建本地单文件，不上传")
    args = parser.parse_args(argv)
    checking, strict = args.test or args.package, args.strict or args.package
    problems = inventory(strict=strict, testing=checking)
    if problems:
        print("待处理项目", "、".join(problems), "。请参阅 docs 第 06 篇。")
        return 1
    if checking:
        run_checks(strict=strict, package=args.package)
    return 0


if __name__ == "__main__":
    sys.exit(main())
