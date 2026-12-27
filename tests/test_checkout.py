"""源码迁移到另一台电脑时的缓存、检查入口和脱机回放。"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from viewer import check, replay
from viewer.frontend import build as frontend
from viewer.native import build as native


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


@pytest.mark.parametrize("matches", [True, False])
def test_unavailable_source_uses_same_locked_hash_without_partial_files(monkeypatch, tmp_path, matches):
    import hashlib
    from io import BytesIO
    from urllib.error import HTTPError

    original = b"licensed source"
    entry = dict(url="https://repository.test/v1/file", contents_url="https://repository.test/file?ref=v1",
                 file="file", sha256=hashlib.sha256(original).hexdigest())
    requests = []

    def remote(req, timeout):
        requests.append(req.full_url)
        if len(requests) == 1:
            raise HTTPError(req.full_url, 503, "unavailable", {}, BytesIO())
        assert req.get_header("Accept") == "application/vnd.github.raw+json"
        return BytesIO(original if matches else b"mirror mismatch")

    monkeypatch.setattr(native.urllib.request, "urlopen", remote)
    monkeypatch.setattr(native.time, "sleep", lambda delay: None)
    if matches:
        assert native.verified_source(entry, tmp_path).read_bytes() == original
        assert native.verified_source(entry, tmp_path).read_bytes() == original
    else:
        with pytest.raises(ValueError, match="SHA-256"):
            native.verified_source(entry, tmp_path)
        assert not list(tmp_path.iterdir())
    assert requests == [entry["url"], entry["contents_url"]]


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
