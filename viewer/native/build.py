"""在 build/native 中从经过 SHA-256 校验的源码构建 Windows x64 内核。"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BUILD = ROOT / "build" / "native"
DEPS = BUILD / "_deps"
LOCK = json.loads((HERE / "dependencies.json").read_text(encoding="utf-8"))
COMPONENTS = ("ethercat-core.exe", "viewer-atomic.dll")
STAMP = "viewer-build.json"


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_hashes(root):
    """源码启动和单文件打包共用相同的原生输入集合。"""
    native = root / "viewer/native"
    inputs = [native / "CMakeLists.txt", native / "build.py", native / "dependencies.json"]
    for folder, suffixes in (("src", {".cpp", ".c"}), ("include", {".hpp", ".h"}),
                             ("tests", {".c", ".cpp", ".py"}), ("patches", None)):
        inputs.extend(p for p in (native / folder).glob("*")
                      if p.is_file() and (suffixes is None or p.suffix in suffixes))
    return {path.relative_to(root).as_posix(): digest(path) for path in sorted(inputs)}


def component_hashes(build):
    return {name: digest(build / "Release" / name) for name in COMPONENTS}


def cache_matches(build, sources, *, development):
    try:
        stamp = json.loads((build / STAMP).read_text(encoding="utf-8"))
        return (isinstance(stamp, dict) and stamp.get("schema") == 1
                and (stamp.get("development") is False or (development and stamp.get("development") is True))
                and stamp.get("sources") == sources
                and stamp.get("binaries") == component_hashes(build))
    except (OSError, ValueError):
        return False


@contextmanager
def build_guard(directory):
    """禁止两个启动器同时重写同一套 CMake 输出。"""
    import msvcrt
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "source-build.lock").open("a+b") as fd:
        fd.seek(0)
        try:
            msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError("另一个进程正在编译原生通信组件，请等待完成再启动。") from exc
        yield


def download_source(entry, destination):
    # 临时限流时可从同一项目、同一标签的官方内容接口下载。任一来源的
    # 内容校验失败都立即停止，禁止复用上次请求的尾部或放宽摘要校验。
    urls = [entry["url"]]
    if entry.get("contents_url"):
        urls.append(entry["contents_url"])
    for attempt in range(3):
        url = urls[attempt % len(urls)]
        headers = {"User-Agent": "EtherCAT-Viewer-source-build"}
        if url == entry.get("contents_url"):
            headers["Accept"] = "application/vnd.github.raw+json"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=45) as src, destination.open("wb") as out:
                size = 0
                while chunk := src.read(256 * 1024):
                    size += len(chunk)
                    if size > 64 * 1024 * 1024:
                        raise ValueError("单项原生依赖下载超过 64 MiB")
                    out.write(chunk)
            return
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
                if exc.code not in (408, 429, 500, 502, 503, 504):
                    raise
            if attempt == 2:
                raise RuntimeError(f"原生依赖 {entry['file']} 下载失败，请核对网络或按第 06 篇恢复缓存。") from exc
            print(f"{entry['file']} 下载暂时失败，将重试第 {attempt + 1} 次。", flush=True)
            time.sleep(1 << attempt)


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
        download_source(entry, download)
        if digest(download) != entry["sha256"]:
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


def patch_inputs(soem):
    inputs = {}
    for patch in soem.get("local_patches", ()):
        for name, digest in [(patch["file"], patch["sha256"]), *patch["headers"].items()]:
            if not name or Path(name).name != name or name in {".", ".."}:
                raise ValueError(f"SOEM 补丁输入须为单一文件名：{name}")
            if name in inputs and inputs[name] != digest:
                raise ValueError(f"SOEM 补丁输入的 SHA-256 冲突：{name}")
            inputs[name] = digest
    return inputs


def require_digest(data, expected, label):
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"SOEM 补丁输入或产物 SHA-256 不符：{label}")


def write_dependency(relative, data):
    path = (DEPS / relative).resolve()
    if not path.is_relative_to(DEPS) or path == DEPS:
        raise ValueError(f"生成的依赖文件不在构建目录内：{relative}")
    write_changed(path, data)


def soem_patch_outputs(package, source_dir, soem, patch_dir):
    patches = soem.get("local_patches", ())
    if not patches:
        return {}
    git = shutil.which("git")
    if not git:
        raise RuntimeError("应用锁定 SOEM 补丁需要 Git。")
    # The temporary source tree is independent of the caller's Git checkout and filters.
    git_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    inputs = {}
    for name, digest in patch_inputs(soem).items():
        inputs[name] = (patch_dir / name).read_bytes()
        require_digest(inputs[name], digest, name)
    names = sorted({name for patch in patches for name in patch["files"]})
    with tempfile.TemporaryDirectory(prefix="ecv-soem-") as temporary:
        stage = Path(temporary).resolve()
        git_env["GIT_CEILING_DIRECTORIES"] = str(stage.parent)
        for name in names:
            path = (stage / name).resolve()
            if not path.is_relative_to(stage) or path == stage:
                raise ValueError(f"SOEM 补丁目标不在源码根目录内：{name}")
            member = package.getmember(f"{source_dir}/{name}")
            if not member.isfile():
                raise ValueError(f"SOEM 补丁目标不是普通文件：{name}")
            with package.extractfile(member) as source:
                write_changed(path, source.read())
        for patch in patches:
            files = patch["files"]
            for name, record in files.items():
                require_digest((stage / name).read_bytes(), record["before_sha256"], f"{name} 应用前")
            command = [git, "-c", "core.autocrlf=false", "-c", "core.eol=lf", "apply",
                       "--numstat", "-z", "--apply", "--whitespace=nowarn", "-"]
            result = subprocess.run(command, input=inputs[patch["file"]], stdout=subprocess.PIPE,
                                    cwd=stage, env=git_env, check=True)
            touched = sorted(row.partition(b"\t")[2].partition(b"\t")[2].decode("utf-8")
                             for row in result.stdout.split(b"\0") if row)
            if touched != sorted(files):
                raise ValueError(f"SOEM 补丁修改的文件与依赖锁不符：{patch['file']}")
            for name, record in files.items():
                require_digest((stage / name).read_bytes(), record["after_sha256"], f"{name} 应用后")
        outputs = {f"{source_dir}/{name}": (stage / name).read_bytes() for name in names}
    for patch in patches:
        for name in patch["headers"]:
            outputs[f"soem-patch-headers/{name}"] = inputs[name]
    return outputs


def prepare(cache):
    soem = LOCK["soem"]
    archive = verified_source(soem, cache)
    source_dir = f"{soem['distribution']}-{soem['version']}"
    with tarfile.open(archive, mode="r:gz") as package:
        patched = soem_patch_outputs(package, source_dir, soem, HERE / "patches")
        for item in package:
            if not item.isfile() or not item.name.startswith((f"{source_dir}/soem/", f"{source_dir}/src/soem/")):
                continue
            if item.name in patched:
                continue
            with package.extractfile(item) as source:
                write_dependency(item.name, source.read())
    for name, data in patched.items():
        write_dependency(name, data)
    for key, relative in [("json", "nlohmann/json.hpp"), ("json_license", "nlohmann/LICENSE.MIT")]:
        write_dependency(relative, verified_source(LOCK[key], cache).read_bytes())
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
    write_dependency("unicode_printable.inc", ("\n".join(lines) + "\n").encode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-cache", type=Path, default=ROOT / ".tooling/native-core/sources")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--fresh", action="store_true", help="重新探测固定工具链并生成 CMake 配置")
    parser.add_argument("--target", nargs="+")
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--development", action="store_true", help="开发或 CI 使用本机 VS 2022 的 v143 和可用 SDK")
    parser.add_argument("--ensure", action="store_true", help="只在源码或通信组件变化时编译生产目标")
    options = parser.parse_args()
    if options.ensure:
        if options.test or options.fresh or options.target or options.prepare_only:
            parser.error("--ensure 只可配合 --development 和 --source-cache 使用")
        options.target = ["ethercat-core", "viewer-atomic"]
    with build_guard(BUILD):
        build(options)


def build(options):
    tc = LOCK["toolchain"]
    if f"{sys.version_info.major}.{sys.version_info.minor}" != tc["python"]:
        raise SystemExit(f"构建依赖生成需要 Python {tc['python']}")
    sources = source_hashes(ROOT)
    cached = cache_matches(BUILD, sources, development=options.development)
    if options.ensure and cached:
        return
    prepare(options.source_cache)
    if options.prepare_only:
        return
    cmake = shutil.which("cmake")
    if not cmake or subprocess.check_output([cmake, "--version"], text=True).splitlines()[0] != f"cmake version {tc['cmake']}":
        raise SystemExit(f"需要 CMake {tc['cmake']}")
    configure = [cmake, "-S", HERE, "-B", BUILD, "-G", tc["generator"],
                 f"-DPython3_EXECUTABLE={sys.executable}"]
    if options.development:
        configure.extend(["-A",tc["platform"],"-T",f"{tc['toolset']},host=x64","-DVIEWER_DEVELOPMENT=ON"])
    else:
        configure.extend(["-A",f"{tc['platform']},version={tc['windows_sdk']}",
                          "-T",f"{tc['toolset']},host=x64,version={tc['vc_tools']}",
                          f"-DCMAKE_GENERATOR_INSTANCE=version={tc['visual_studio']}","-DVIEWER_DEVELOPMENT=OFF"])
    cache = BUILD / "CMakeCache.txt"
    switching = cache.is_file() and (("VIEWER_DEVELOPMENT:BOOL=ON" in cache.read_text(encoding="utf-8")) != options.development)
    if options.fresh or switching or not cached:
        configure.append("--fresh")
    subprocess.run(configure, check=True)
    command = [cmake, "--build", BUILD, "--config", "Release", "--parallel", "4"]
    if not cached and (BUILD / "Release").exists():
        # 复制旧目录后，源码的修改时间可能比旧目标更早。
        command.append("--clean-first")
    if options.target:
        command.extend(["--target", *options.target])
    subprocess.run(command, check=True)
    if options.test:
        subprocess.run([Path(cmake).with_name("ctest.exe"), "--test-dir", BUILD, "-C", "Release",
                        "--output-on-failure", "--timeout", "30"], check=True)
    if not options.target or {"ethercat-core", "viewer-atomic"} <= set(options.target):
        if source_hashes(ROOT) != sources:
            raise RuntimeError("编译期间原生源码已变化，请重新构建。")
        marker = dict(schema=1, development=options.development, sources=sources,
                      binaries=component_hashes(BUILD))
        temporary = BUILD / (STAMP + ".tmp")
        temporary.write_text(json.dumps(marker, indent=2), encoding="utf-8")
        temporary.replace(BUILD / STAMP)


if __name__ == "__main__":
    main()
