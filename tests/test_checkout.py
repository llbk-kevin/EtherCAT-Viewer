"""源码迁移到另一台电脑时的缓存、检查入口和脱机回放。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from viewer import check, replay
from viewer.dependencies import runtime_versions
from viewer.frontend import build as frontend
from viewer.native import build as native


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 启动入口")
def test_check_in_unactivated_shell_uses_project_cmake(tmp_path):
    from viewer.paths import powershell_path
    root = tmp_path / "独立 检出"
    scripts = root / ".venv/Scripts"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")],
                   check=True, timeout=30)
    shutil.copy(check.ROOT / "start.ps1", root)
    (scripts / "cmake.exe").touch()
    (root / "viewer").mkdir()
    (root / "viewer/__init__.py").touch()
    (root / "viewer/check.py").write_text(
        "import shutil, sys\nfrom pathlib import Path\n"
        "assert Path(shutil.which('cmake')).parent == Path(sys.executable).parent\n", encoding="utf-8")
    env = {k:v for k,v in os.environ.items() if k.upper() not in ("VIRTUAL_ENV", "PYTHONPATH")}
    env["PATH"] = str(Path(powershell_path()).parents[2])
    subprocess.run([powershell_path(), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    root / "start.ps1", "-CheckOnly"], cwd=tmp_path, env=env, check=True, timeout=30)


@pytest.mark.parametrize(("node", "npm", "valid"), [
    ("24.15.0", "11.12.1", True),
    ("24.23.0", "11.21.3", True),
    ("24.14.9", "11.21.3", False),
    ("25.0.0", "11.12.1", False),
    ("24.15.0", "11.12.0", False),
    ("24.15.0", "12.0.0", False),
    ("24.15.0", "11.12.1-rc.1", False),
    ("24.15.0", "11.99999999999.0", False),
    (None, "11.12.1", False),
])
def test_development_toolchain_has_explicit_bounds(node, npm, valid):
    assert frontend.supported_development_tools(dict(node=node, npm=npm)) is valid


@pytest.mark.parametrize("component", ["soem", "json", "json_license"])
@pytest.mark.parametrize("missing", [False, True], ids=["mismatch", "missing"])
def test_ensure_checks_locked_bytes_before_using_cache(tmp_path, monkeypatch, component, missing):
    import shutil
    from types import SimpleNamespace

    tree = tmp_path / "viewer/native"
    shutil.copytree(native.HERE, tree, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(native.ROOT / "licenses", tmp_path / "licenses")
    sources = native.source_hashes(tmp_path)
    target = native.dependency_paths(tmp_path, native.LOCK)[component]
    assert sources[target.relative_to(tmp_path).as_posix()] == native.LOCK[component]["sha256"]
    monkeypatch.setattr(native, "ROOT", tmp_path)
    monkeypatch.setattr(native, "cache_matches", lambda *args, **kwargs: True)
    if missing:
        target.unlink()
    else:
        target.write_bytes(b"unverified")
    with pytest.raises(FileNotFoundError if missing else ValueError, match="原生依赖"):
        native.build(SimpleNamespace(ensure=True, development=True))


def test_native_sources_prepare_offline_without_external_cache(tmp_path, monkeypatch):
    import socket
    import urllib.request

    def unexpected(*args, **kwargs):
        pytest.fail("原生依赖禁止联网")
    monkeypatch.setattr(socket, "create_connection", unexpected)
    monkeypatch.setattr(urllib.request, "urlopen", unexpected)
    monkeypatch.setattr(native, "DEPS", tmp_path)
    native.prepare()
    assert native.digest(tmp_path / "nlohmann/json.hpp") == native.LOCK["json"]["sha256"]
    assert native.digest(tmp_path / "nlohmann/LICENSE.MIT") == native.LOCK["json_license"]["sha256"]
    soem = native.LOCK["soem"]
    # 同一目标可能经过两次补丁，解压目录应包含最后一步的字节。
    final = {name: row["after_sha256"] for patch in soem["local_patches"]
             for name, row in patch["files"].items()}
    for path, expected in final.items():
        assert native.digest(tmp_path / ("pysoem-" + soem["version"]) / path) == expected


@pytest.mark.parametrize("development", [False, True])
def test_native_build_stamp_checks_both_binaries_sources_and_release_policy(tmp_path, development):
    out = tmp_path / "build/native"
    (out / "Release").mkdir(parents=True)
    for name in native.COMPONENTS:
        (out / "Release" / name).write_bytes(name.encode())
    files = {"src/main.cpp": "stable"}
    marker = out / native.STAMP
    assert not native.cache_matches(out, files, development=True)
    for bad in ("{", "null", "true", "[]", '"unexpected"'):
        marker.write_text(bad, encoding="utf-8")
        assert not native.cache_matches(out, files, development=True)
    marker.write_text(json.dumps(dict(schema=1, development=development, sources=files,
                                      binaries=native.component_hashes(out))), encoding="utf-8")
    assert native.cache_matches(out, files, development=True)
    assert native.cache_matches(out, files, development=False) is (not development)
    assert not native.cache_matches(out, {"src/main.cpp": "changed"}, development=True)
    for name in native.COMPONENTS:
        file = out / "Release" / name
        file.write_bytes(b"unmatched")
        assert not native.cache_matches(out, files, development=True)
        file.unlink()
        assert not native.cache_matches(out, files, development=True)
        file.write_bytes(name.encode())


def test_runtime_lock_covers_transitive_versions_and_new_install(monkeypatch):
    import launch
    path = check.ROOT / "requirements.txt"
    pins = runtime_versions(path)
    assert {"websockets", "fastapi", "starlette", "pydantic-core"} <= pins.keys()
    assert launch.meets_requirements(path)
    monkeypatch.setattr(launch, "version", lambda key: "0" if key == "starlette" else pins[key])
    assert not launch.meets_requirements(path)


@pytest.mark.parametrize("name", ["requirements.txt", "tests/requirements.txt", "viewer/requirements-build.txt"])
def test_windows_pip_can_identify_utf8_before_chinese_comments(name):
    # pip 24.2 在未指定编码时会使用系统代码页读取依赖清单。
    import io
    import tokenize
    data = (check.ROOT / name).read_bytes()
    assert data.splitlines()[0] == b"# -*- coding: utf-8 -*-"
    encoding, _ = tokenize.detect_encoding(io.BytesIO(data).readline)
    assert data.decode(encoding) == data.decode("utf-8")


def test_incomplete_lock_is_never_an_empty_success(tmp_path):
    path = tmp_path / "bad.txt"
    for content in ("# no pins", "library==1.0", "a==1 --hash=sha256:" + "0"*64 + "\na==1 --hash=sha256:" + "1"*64):
        path.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            runtime_versions(path)


def test_inventory_reports_all_missing_tools_and_never_starts_service(monkeypatch, tmp_path):
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path))
    monkeypatch.setattr(check, "UI", tmp_path / "frontend")
    monkeypatch.setattr(check.shutil, "which", lambda _: None)
    def missing(*_, **__):
        raise FileNotFoundError
    monkeypatch.setattr(check.subprocess, "check_output", missing)
    monkeypatch.setattr(check, "run_checks", lambda **kw: pytest.fail("blocked before build"))
    issues = check.inventory(strict=True, testing=True)
    assert {"node", "npm", "git", "cmake", "Visual Studio", "Windows SDK", "Vue 测试依赖"} <= set(issues)
    assert check.main(["--test"]) == 1


def test_one_entry_checks_in_order_and_package_requires_strict(monkeypatch):
    settings = []
    commands = []
    monkeypatch.setattr(check, "inventory", lambda **kwargs: settings.append(kwargs))
    monkeypatch.setattr(check.shutil, "which", lambda _: "npm.cmd")
    monkeypatch.setattr(check.subprocess, "run", lambda args, *, cwd, check: commands.append((args, cwd)))
    assert check.main([]) == 0
    assert not commands
    assert check.main(["--package"]) == 0
    assert settings[-1] == {"strict": True, "testing": True}
    assert len(commands) == 5
    assert "viewer/native/build.py" in commands[0][0]
    assert commands[1] == (("npm.cmd", "test"), check.UI)
    assert "viewer.frontend.build" in commands[2][0]
    assert "pytest" in commands[3][0]
    assert "build-windows.py" in commands[4][0]
    assert all("--development" not in args for args, _ in commands)


def test_replay_entry_has_no_bus_or_settings_side_effects(monkeypatch, tmp_path):
    assets = tmp_path / "中文 资源"
    assets.mkdir()
    monkeypatch.setattr(replay, "frontend_root", lambda: assets)
    monkeypatch.setattr(replay, "data_root", lambda: tmp_path / "isolated")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    with pytest.raises(FileNotFoundError):
        replay.replay_path()
    file = assets / "replay.html"
    file.write_text("回放", encoding="utf-8")
    assert replay.replay_path() == file
    assert not (tmp_path / "isolated").exists()
    monkeypatch.setattr(sys, "frozen", True)
    target = replay.replay_path()
    assert target.parent == tmp_path / "isolated/replay"
    assert target.read_bytes() == file.read_bytes()
    assert [p.name for p in target.parent.iterdir()] == [target.name]
    opened = []
    monkeypatch.setattr(replay.webbrowser, "open_new_tab", lambda url: opened.append(url) or True)
    assert replay.main() == 0 and opened == [target.as_uri()]
    assert not (tmp_path / "isolated/settings.json").exists()


def test_replay_missing_assets_never_falls_through_to_production(tmp_path):
    script = """import sys
import launch
from viewer import replay
from pathlib import Path
replay.frontend_root = lambda: Path(sys.argv[1])
sys.argv = ['launch.py','--replay']
try:
    launch.main()
except FileNotFoundError:
    assert 'viewer.server' not in sys.modules
    assert 'uvicorn' not in sys.modules
else:
    raise AssertionError('missing replay silently started a service')
"""
    subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(tmp_path)],
                   cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
