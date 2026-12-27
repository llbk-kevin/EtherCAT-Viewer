"""Build the offline Vue payload from a locked, private npm checkout."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from uuid import uuid4

from viewer.paths import FRONTEND_BUILD_DIR


ROOT = Path(__file__).resolve().parents[2]
PROJECT = Path("viewer/frontend")
MANIFEST_NAME = "frontend-manifest.json"
VITE_MANIFEST = ".vite/manifest.json"
VITE_LICENSE = ".vite/license.md"
TOOLCHAIN = {"node": "24.15.0", "npm": "11.12.1"}
PROJECT_FILES = ("build.py", "index.html", "package.json", "package-lock.json", "tsconfig.json",
                 "vite.config.ts", "vitest.config.ts")
UI_URL = "/static/ui/"


def file_digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tree_files(directory):
    for folder, subdirectories, files in directory.walk(on_error=raise_error):
        for name in subdirectories:
            if name.casefold() == "node_modules" or (folder / name).is_junction():
                raise ValueError(f"不允许将依赖目录或联接目录用于前端输入或产物：{folder / name}")
        for name in files:
            path = folder / name
            if not path.is_file() or path.is_symlink():
                raise ValueError(f"前端输入和产物必须是普通文件：{path}")
            yield path


def raise_error(error):
    raise error


def source_hashes(root):
    project = root / PROJECT
    files = [*(project / name for name in PROJECT_FILES), *tree_files(project / "src"),
             *tree_files(root / "tests/frontend")]
    for path in files:
        if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
            raise ValueError(f"前端构建输入无效：{path}")
    return {path.relative_to(root).as_posix(): file_digest(path) for path in sorted(files)}


def output_files(directory):
    return {path.relative_to(directory).as_posix(): {"sha256": file_digest(path), "size_bytes": path.stat().st_size}
            for path in sorted(tree_files(directory)) if path != directory / MANIFEST_NAME}


def check_vite_output(directory, files):
    if any(not files.get(name, {}).get("size_bytes") for name in ("index.html", "replay.html", VITE_MANIFEST, VITE_LICENSE)):
        raise ValueError("Vite 构建缺少 index.html、离线回放、资源清单或第三方许可。")
    vite = json.loads((directory / VITE_MANIFEST).read_text(encoding="utf-8"))
    if not isinstance(vite, dict) or any(not isinstance(chunk, dict) or not isinstance(chunk.get("file"), str)
                                        for chunk in vite.values()):
        raise ValueError("Vite 构建资源清单格式不符。")
    entry = vite.get("index.html", {}).get("file")
    html = (directory / "index.html").read_text(encoding="utf-8")
    if not entry or not entry.endswith(".js") or entry not in files or f'{UI_URL}{entry}"' not in html:
        raise ValueError("Vite 入口缺失或未指向 /static/ui/ 下的构建资源。")
    for chunk in vite.values():
        for name in [chunk["file"], *chunk.get("css", ()), *chunk.get("assets", ())]:
            if not files.get(name, {}).get("size_bytes"):
                raise ValueError(f"Vite 清单引用了缺失或为空的资源：{name}")


def supported_development_tools(versions):
    if not isinstance(versions,dict) or set(versions)!=set(TOOLCHAIN):
        return False
    def supported(name):
        value = versions[name]
        if not isinstance(value,str) or len(value.split("."))!=3 or not all(
                part.isascii() and part.isdigit() and len(part)<=8 for part in value.split(".")):
            return False
        actual = tuple(map(int,value.split(".")))
        minimum = tuple(map(int,TOOLCHAIN[name].split(".")))
        return actual[0]==minimum[0] and actual>=minimum
    return all(supported(name) for name in TOOLCHAIN)


def verify_output(directory, sources, *, development=False):
    manifest = json.loads((directory / MANIFEST_NAME).read_text(encoding="utf-8"))
    files = output_files(directory)
    if (manifest.get("schema_version") != 1 or
            not (manifest.get("toolchain")==TOOLCHAIN or development and supported_development_tools(manifest.get("toolchain"))) or
            manifest.get("source_sha256") != sources or manifest.get("files") != files):
        raise ValueError("前端构建清单、输入或实际文件的 SHA-256 不一致。")
    check_vite_output(directory, files)
    return manifest


def probe_node():
    commands = {"node": shutil.which("node"), "npm": shutil.which("npm.cmd" if os.name == "nt" else "npm")}
    versions = {}
    for name, expected in TOOLCHAIN.items():
        command = commands[name]
        if not command:
            raise RuntimeError(f"前端需要 {name} {expected}，请安装后加入 PATH。")
        actual = subprocess.check_output([command, "--version"], text=True, encoding="utf-8", timeout=10).strip()
        versions[name] = actual.removeprefix("v")
    return commands,versions


def npm_toolchain():
    commands,versions = probe_node()
    for name, expected in TOOLCHAIN.items():
        if versions[name] != expected:
            raise RuntimeError(f"发布需要 {name} {expected}，当前为 {versions[name]}。源码调试可使用 --development。")
    return commands["npm"]


def replace_output(generated, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    backup = destination.with_name(f"{destination.name}-{uuid4().hex}.previous")
    if destination.exists():
        destination.replace(backup)
    try:
        generated.replace(destination)
    except OSError:
        if backup.exists():
            backup.replace(destination)
        raise
    if backup.exists() and backup.resolve().parent == destination.parent.resolve():
        shutil.rmtree(backup)


def build_paths(root, destination):
    root = root.resolve()
    build_directory = root / "build"
    destination = destination.absolute()
    if (build_directory.resolve() != build_directory or destination.resolve() != destination or
            not destination.is_relative_to(build_directory) or destination == build_directory or
            (destination.exists() and not destination.is_dir())):
        raise ValueError("前端产物必须写入项目 build 目录内的普通子目录。")
    return root, destination, build_directory


def build(root, destination, *, development=False):
    root, destination, build_directory = build_paths(root, destination)
    source = source_hashes(root)
    if development:
        tools,versions=probe_node()
        if not supported_development_tools(versions):
            raise RuntimeError(f"源码调试需要 Node >=24.15 且 <25、npm >=11.12.1 且 <12，当前为 {versions}")
        npm = tools["npm"]
    else:
        versions, npm = TOOLCHAIN, npm_toolchain()
    build_directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="vue-", dir=build_directory) as directory:
        snapshot = Path(directory).resolve()
        if snapshot.parent != build_directory:
            raise ValueError("前端快照须位于项目 build 目录。")
        for name in source:
            copy = snapshot / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, copy)
        if source_hashes(snapshot) != source:
            raise RuntimeError("前端源码在复制期间发生变化，请重新构建。")
        project = snapshot / PROJECT
        subprocess.run([npm, "ci", "--include=dev", "--include=optional", "--no-audit", "--no-fund"], cwd=project, check=True)
        subprocess.run([npm, "run", "build"], cwd=project, check=True)
        generated = snapshot / FRONTEND_BUILD_DIR
        if generated.resolve() != generated or not generated.is_dir():
            raise ValueError("Vite 未写入本次构建的私有输出目录。")
        if source_hashes(root) != source or source_hashes(snapshot) != source:
            raise RuntimeError("前端源码在构建期间发生变化，请重新构建。")
        manifest = {"schema_version": 1, "toolchain": versions, "source_sha256": source,
                    "files": output_files(generated)}
        (generated / MANIFEST_NAME).write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                                              encoding="utf-8")
        verify_output(generated, source, development=development)
        replace_output(generated, destination)
    return manifest


@contextmanager
def source_build_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "frontend.lock").open("a+b") as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise RuntimeError("另一个进程正在生成源码运行需要的前端产物。") from error
        else:
            import fcntl

            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise RuntimeError("另一个进程正在生成源码运行需要的前端产物。") from error
        yield  # 关闭文件时释放操作系统锁。


def ensure(root, destination, *, development=False):
    root, destination, _ = build_paths(root, destination)
    with source_build_lock(destination.parent):
        try:
            return verify_output(destination, source_hashes(root), development=development)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return build(root, destination, development=development)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ensure", action="store_true", help="产物与当前输入一致时跳过 npm 构建")
    parser.add_argument("--development",action="store_true",help="允许同主版本内较新的 Node 和 npm，仅供源码调试")
    args = parser.parse_args()
    destination = ROOT / FRONTEND_BUILD_DIR
    try:
        if args.ensure:
            ensure(ROOT, destination, development=args.development)
        else:
            with source_build_lock(destination.parent):
                build(ROOT, destination, development=args.development)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"前端构建失败：{error}", file=sys.stderr)
        return 1
    print(f"Vue 前端已就绪：{destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
