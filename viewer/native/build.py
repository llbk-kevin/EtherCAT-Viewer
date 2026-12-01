"""在 build/native 中从经过 SHA-256 校验的源码构建 Windows x64 内核。"""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BUILD = ROOT / "build" / "native"
DEPS = BUILD / "_deps"
LOCK = json.loads((HERE / "dependencies.json").read_text(encoding="utf-8"))


def verified_source(entry, cache):
    path = cache / entry["file"]
    if path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"依赖缓存 SHA-256 不符：{path}")
        return path
    cache.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
        download = Path(tmp.name)
    try:
        with urllib.request.urlopen(entry["url"], timeout=60) as source, download.open("wb") as out:
            shutil.copyfileobj(source, out)
        if hashlib.sha256(download.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError(f"下载 SHA-256 不符：{entry['url']}")
        download.replace(path)
    finally:
        download.unlink(missing_ok=True)
    return path


def write_changed(path, data):
    if path.is_file() and path.read_bytes() == data:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def prepare(cache):
    archive = verified_source(LOCK["soem"], cache)
    with tarfile.open(archive, mode="r:gz") as package:
        for item in package:
            if not item.isfile() or not item.name.startswith(("pysoem-1.1.13/soem/", "pysoem-1.1.13/src/soem/")):
                continue
            path = (DEPS / item.name).resolve()
            if not path.is_relative_to(DEPS):
                raise ValueError(item.name)
            with package.extractfile(item) as source:
                write_changed(path, source.read())
    for key, relative in [("json", "nlohmann/json.hpp"), ("json_license", "nlohmann/LICENSE.MIT")]:
        write_changed(DEPS / relative, verified_source(LOCK[key], cache).read_bytes())
    # 协议与 Python 3.12 str.isprintable 使用同一 Unicode 分类（包括补充平面）。
    lines = []
    start = None
    for code in range(0x110000):
        if chr(code).isprintable():
            if start is None:
                start = code
        elif start is not None:
            lines.append(f"{{0x{start:X}, 0x{code-1:X}}},")
            start = None
    write_changed(DEPS / "unicode_printable.inc", ("\n".join(lines) + "\n").encode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-cache", type=Path, default=ROOT / ".tooling/native-core/sources")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--fresh", action="store_true", help="重新探测固定工具链并生成 CMake 配置")
    parser.add_argument("--target", nargs="+")
    parser.add_argument("--test", action="store_true")
    options = parser.parse_args()
    tc = LOCK["toolchain"]
    if f"{sys.version_info.major}.{sys.version_info.minor}" != tc["python"]:
        raise SystemExit(f"构建依赖生成需要 Python {tc['python']}")
    prepare(options.source_cache)
    if options.prepare_only:
        return
    cmake = shutil.which("cmake")
    if not cmake or subprocess.check_output([cmake, "--version"], text=True).splitlines()[0] != f"cmake version {tc['cmake']}":
        raise SystemExit(f"需要 CMake {tc['cmake']}")
    configure = [cmake, "-S", HERE, "-B", BUILD, "-G", tc["generator"],
                 "-A", f"{tc['platform']},version={tc['windows_sdk']}",
                 "-T", f"{tc['toolset']},host=x64,version={tc['vc_tools']}",
                 f"-DCMAKE_GENERATOR_INSTANCE=version={tc['visual_studio']}"]
    if options.fresh:
        configure.append("--fresh")
    subprocess.run(configure, check=True)
    command = [cmake, "--build", BUILD, "--config", "Release", "--parallel", "4"]
    if options.target:
        command.extend(["--target", *options.target])
    subprocess.run(command, check=True)
    if options.test:
        subprocess.run([Path(cmake).with_name("ctest.exe"), "--test-dir", BUILD, "-C", "Release",
                        "--output-on-failure", "--timeout", "30"], check=True)


if __name__ == "__main__":
    main()
