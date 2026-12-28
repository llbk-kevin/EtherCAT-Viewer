"""Build the Windows x64 one-file app and verify its native and Vue payloads."""
from contextlib import contextmanager
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import sys
import tempfile

from viewer import __version__
from viewer.frontend import build as frontend_build
from viewer.native.build import JSON_LICENSE, dependency_paths, patch_inputs, source_hashes
from viewer.native.paths import ATOMIC_NAME, BUNDLE_DIR, CORE_NAME
from viewer.paths import FRONTEND_BUNDLE_DIR


ROOT = Path(__file__).resolve().parent
ASSET = f"EtherCAT-Viewer-v{__version__}-windows-x64.exe"
MANIFEST = f"{BUNDLE_DIR}/native-manifest.json"
FRONTEND_MANIFEST = f"{FRONTEND_BUNDLE_DIR}/{frontend_build.MANIFEST_NAME}"
NPCAP_DLLS = {"packet.dll", "wpcap.dll"}


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextmanager
def build_lock(directory):
    import msvcrt

    directory.mkdir(parents=True, exist_ok=True)
    # One owner for the package venv and the EXE/manifest/checksum replacement.
    # Windows releases this byte-range lock if the owning process exits.
    with (directory / "onefile.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("单文件打包目录正由另一构建进程使用，或无法取得文件锁。") from error
        try:
            yield
        finally:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def application_inputs(root):
    viewer = root / "viewer"
    files = [root / name for name in ("launch.py", "build-windows.py", "EtherCAT-Viewer.spec",
                                      "requirements.txt", "viewer/requirements-build.txt", "THIRD-PARTY-NOTICES.md")]
    reference_only = {viewer / "hardware.py", viewer / "worker.py"}
    for directory, children, names in viewer.walk():
        children[:] = [name for name in children if name not in {"__pycache__", "frontend", "node_modules", "static", "tests"}]
        files.extend(directory / name for name in names if name.endswith(".py") and directory / name not in reference_only)
    if (root / FRONTEND_BUNDLE_DIR).exists():
        raise ValueError("源码静态资源目录不得包含已有的 Vue 构建产物。")
    for assets in (viewer / "static", root / "licenses"):
        files.extend(path for path in assets.rglob("*") if path.is_file())
    return {path.relative_to(root).as_posix(): file_hash(path) for path in sorted(files)} | frontend_build.source_hashes(root)


def git_head(root):
    if not (root / ".git").exists() or not shutil.which("git"):
        return None
    result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def stage_native(root, native, stage, sources):
    lockfile = root / BUNDLE_DIR / "dependencies.json"
    lock = json.loads(lockfile.read_text(encoding="utf-8"))
    soem = lock["soem"]["file"]
    files = {
        f"{BUNDLE_DIR}/{CORE_NAME}": native / "Release" / CORE_NAME,
        f"{BUNDLE_DIR}/{ATOMIC_NAME}": native / "Release" / ATOMIC_NAME,
        f"{BUNDLE_DIR}/dependencies.json": lockfile,
        f"licenses/SOEM/{soem}": dependency_paths(root, lock)["soem"],
        "licenses/SOEM-LICENSE.txt": root / "licenses/SOEM-LICENSE.txt",
        "licenses/GPL-2.0.txt": root / "licenses/GPL-2.0.txt",
        "licenses/nlohmann-json-LICENSE.MIT": native / "_deps/nlohmann/LICENSE.MIT",
    }
    expected = {
        f"licenses/SOEM/{soem}": lock["soem"]["sha256"],
        "licenses/nlohmann-json-LICENSE.MIT": lock["json_license"]["sha256"],
        f"{BUNDLE_DIR}/dependencies.json": sources[f"{BUNDLE_DIR}/dependencies.json"],
    }
    for name, digest in patch_inputs(lock["soem"]).items():
        relative = f"{BUNDLE_DIR}/patches/{name}"
        if sources.get(relative) != digest:
            raise ValueError(f"SOEM 补丁源文件与依赖锁定 SHA-256 不符：{relative}")
        bundled = f"licenses/SOEM/patches/{name}"
        files[bundled] = root / relative
        expected[bundled] = digest
    records = {}
    for name, source in files.items():
        if not source.is_file():
            raise FileNotFoundError(f"打包所需文件缺失：{source}")
        output = stage / name
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, output)
        digest = file_hash(output)
        if name in expected and digest != expected[name]:
            raise ValueError(f"打包输入与固定源码或许可哈希不符：{source}")
        records[name] = {"sha256": digest, "size_bytes": output.stat().st_size}
    manifest = {"schema_version": 1, "app_version": __version__, "source_sha256": sources, "files": records}
    write_json(stage / MANIFEST, manifest)
    return manifest


def verify_embedded(reader, expected):
    names = {}
    for name in reader.toc:
        path = PureWindowsPath(name)
        if path.name.lower() in NPCAP_DLLS:
            raise ValueError(f"单文件 EXE 含外部驱动组件：{name}")
        parts = [part.casefold() for part in path.parts]
        if ("pysoem" in parts or any(p.startswith("pysoem-") and p.endswith(".dist-info") for p in parts)
                or (path.suffix.casefold() == ".pyd" and parts[-1].split(".")[0] == "pysoem")):
            raise ValueError(f"单文件 EXE 含旧 Python 主站组件：{name}")
        key = path.as_posix().casefold()
        if key in names:
            raise ValueError(f"单文件 EXE 存在重名资源：{name}")
        names[key] = name

    def extract(name):
        key = name.casefold()
        if key not in names:
            raise ValueError(f"单文件 EXE 缺少资源：{name}")
        return reader.extract(names[key])

    if json.loads(extract(MANIFEST).decode("utf-8")) != expected:
        raise ValueError("单文件 EXE 内的原生构建清单与本轮打包输入不符。")
    for name, record in expected["files"].items():
        data = extract(name)
        if len(data) != record["size_bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"单文件 EXE 内嵌资源的长度或 SHA-256 不符：{name}")


def verify_python_modules(reader):
    modules = set()
    for name, entry in reader.toc.items():
        if entry[-1] == "z":
            modules.update(reader.open_embedded_archive(name).toc)
    native = {"viewer.adapters", "viewer.server", "viewer.native.service_runtime", "viewer.native.management"}
    if missing := native - modules:
        raise ValueError(f"单文件 EXE 缺少原生管理模块：{', '.join(sorted(missing))}")
    legacy = {name for name in modules if name in {"viewer.hardware", "viewer.worker", "pysoem"}
              or name.startswith("pysoem.")}
    if legacy:
        raise ValueError(f"单文件 EXE 含旧 Python 主站模块：{', '.join(sorted(legacy))}")


def verify_frontend(reader, expected):
    prefix = f"{FRONTEND_BUNDLE_DIR}/"
    names = {}
    for name in reader.toc:
        path = PureWindowsPath(name)
        key = path.as_posix()
        if "node_modules" in {part.casefold() for part in path.parts} or path.name.casefold() in {"node.exe", "npm.cmd"}:
            raise ValueError(f"单文件 EXE 含前端构建工具或依赖目录：{name}")
        if key.casefold().startswith(prefix):
            if key in names:
                raise ValueError(f"单文件 EXE 含重复的前端资源：{name}")
            names[key] = name
    files = {prefix + name: record for name, record in expected["files"].items()}
    if names.keys() != files.keys() | {FRONTEND_MANIFEST}:
        raise ValueError("单文件 EXE 的前端资源与本轮构建清单不一致。")
    if json.loads(reader.extract(names[FRONTEND_MANIFEST])) != expected:
        raise ValueError("单文件 EXE 内的前端清单与本轮构建输入不符。")
    for name, record in files.items():
        data = reader.extract(names[name])
        if len(data) != record["size_bytes"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"单文件 EXE 内嵌前端资源的长度或 SHA-256 不符：{name}")


def publish(staging, dist, manifest, application, *, frontend=None):
    asset = staging / ASSET
    digest = file_hash(asset)
    checksum = asset.with_suffix(".exe.sha256")
    sidecar = asset.with_suffix(".exe.manifest.json")
    checksum.write_text(f"{digest}  {asset.name}\n", encoding="utf-8")
    report = {"schema_version": 1, "asset": {"name": ASSET, "size_bytes": asset.stat().st_size, "sha256": digest},
              "application": application, "native": manifest}
    if frontend is not None:
        report["frontend"] = frontend
    write_json(sidecar, report)
    dist.mkdir(parents=True, exist_ok=True)
    installed = []
    backups = {}
    try:
        # Keep the previously usable version on any failed replacement (e.g. an open EXE).
        for source in (checksum, sidecar, asset):
            target = dist / source.name
            if source != asset and target.exists():
                backup = staging / (source.name + ".previous")
                shutil.copyfile(target, backup)
                backups[target] = backup
            os.replace(source, target)
            installed.append(target)
    except OSError:
        for target in reversed(installed):
            if target in backups:
                os.replace(backups[target], target)
            else:
                target.unlink(missing_ok=True)
        raise
    print(dist / ASSET)
    print(f"SHA-256: {digest}")


def smoke_test(exe, staging):
    """从含中文和空格的路径自检，不运行主站、浏览器或读写用户设置。"""
    home = staging/"中文 路径自检"
    home.mkdir()
    portable = home / exe.name
    shutil.copyfile(exe,portable)
    env = {k:v for k,v in os.environ.items() if not k.startswith(("PYTHON","ETHERCAT_","PIP_"))}
    env.update(LOCALAPPDATA=str(home),TEMP=str(home),TMP=str(home),
               PATH=str(Path(env["SystemRoot"])/"System32") if "SystemRoot" in env else str(Path(env["SYSTEMROOT"])/"System32"))
    result = subprocess.run([portable,"--verify-install"], cwd=home, env=env, timeout=90,
                            capture_output=True, creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    if result.returncode or f"viewer-package-ok {__version__}".encode() not in result.stdout:
        raise RuntimeError(f"中文路径下的离线自检失败，返回码 {result.returncode}，{result.stderr[-1200:]!r}")
    print("已通过中文路径和独立离线资源自检",flush=True)


def assemble(*, smoke_only=False):
    from PyInstaller.archive.readers import CArchiveReader

    build = ROOT / "build/native"
    build.mkdir(parents=True, exist_ok=True)
    workspace = tempfile.TemporaryDirectory(dir=build, prefix="onefile-", delete=False)
    with workspace as temporary:
        staging = Path(temporary)
        print(f"单文件构建目录：{staging}", flush=True)
        app_sources = application_inputs(ROOT)
        application = {"git_head": git_head(ROOT), "source_sha256": app_sources,
                       "python": sys.version.split()[0], "pyinstaller": version("pyinstaller")}
        payload = staging / "payload"
        frontend = frontend_build.build(ROOT, payload / FRONTEND_BUNDLE_DIR)
        if any(app_sources.get(name) != digest for name, digest in frontend["source_sha256"].items()):
            raise RuntimeError("前端源码在准备打包期间发生变化，请重新构建。")
        # A clean native build from a private snapshot also leaves the tested Release binaries usable.
        checkout = staging / "src"
        shutil.copytree(ROOT / BUNDLE_DIR, checkout / BUNDLE_DIR, ignore=shutil.ignore_patterns("__pycache__"))
        # 原生隔离快照和源码入口使用相同的许可证原件。
        (checkout / JSON_LICENSE.parent).mkdir(parents=True)
        shutil.copyfile(ROOT / JSON_LICENSE, checkout / JSON_LICENSE)
        sources = source_hashes(checkout)
        if sources != source_hashes(ROOT):
            raise RuntimeError("原生源码在复制期间发生变化，请重新构建。")
        subprocess.run([sys.executable, "-P", "-X", "utf8", checkout / BUNDLE_DIR / "build.py",
                        *(["--development"] if smoke_only else []),
                        "--target", "ethercat-core", "viewer-atomic"], cwd=checkout, check=True)
        manifest = stage_native(ROOT, checkout / "build/native", payload, sources)
        archive_dir = staging / "dist"
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                        "--workpath", str(staging / "work"), "--distpath", str(archive_dir),
                        "EtherCAT-Viewer.spec"], cwd=ROOT, check=True,
                       env={**os.environ, "ETHERCAT_PACKAGE_PAYLOAD": str(payload),
                            "PYINSTALLER_CONFIG_DIR": str(staging / "pyinstaller-cache")})
        archive = CArchiveReader(archive_dir / ASSET)
        verify_embedded(archive, manifest)
        verify_frontend(archive, frontend)
        verify_python_modules(archive)
        smoke_test(archive_dir / ASSET, staging)
        if source_hashes(ROOT) != sources or application_inputs(ROOT) != app_sources:
            raise RuntimeError("源码或打包资源在构建期间发生变化，请重新构建。")
        if not smoke_only:
            publish(archive_dir, ROOT / "dist", manifest, application, frontend=frontend)
    workspace.cleanup()


def main():
    if sys.platform != "win32" or sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32:
        raise SystemExit("构建需要 Windows 和 Python 3.12 x64。")
    if sys.argv[1:] == ["--assemble"]:
        assemble()
        return
    if sys.argv[1:] == ["--ci-smoke"]:
        with build_lock(ROOT / "build/native"):
            assemble(smoke_only=True)
        return
    if sys.argv[1:]:
        raise SystemExit("用法：python build-windows.py [--ci-smoke]")
    env = ROOT / ".tooling/package-venv"
    python = env / "Scripts/python.exe"
    with build_lock(ROOT / "build/native"):
        if not python.is_file():
            subprocess.run([sys.executable, "-m", "venv", str(env)], cwd=ROOT, check=True)
        subprocess.run([str(python), "-m", "pip", "install", "--only-binary=:all:",
                        "--require-hashes", "-r", "viewer/requirements-build.txt"], cwd=ROOT, check=True)
        subprocess.run([str(python), "-m", "pip", "check"], cwd=ROOT, check=True)
        subprocess.run([str(python), "-X", "utf8", __file__, "--assemble"], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
