import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

from viewer import paths
from viewer.frontend import build as frontend


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("viewer_onefile_build", ROOT / "build-windows.py")
onefile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(onefile)


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def vite_output(directory):
    write(directory / "replay.html", b"<html>local-only</html>")
    write(directory / "index.html", b'<script type="module" src="/static/ui/assets/index-HASH.js"></script>')
    write(directory / "assets/index-HASH.js", b"export {};")
    write(directory / "assets/index-HASH.css", b"body{margin:0}")
    write(directory / frontend.VITE_LICENSE, b"# Bundled licenses\nMIT\n")
    manifest = {"index.html": {"file": "assets/index-HASH.js", "isEntry": True, "css": ["assets/index-HASH.css"]}}
    write(directory / frontend.VITE_MANIFEST, json.dumps(manifest).encode("utf-8"))


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "带空格 项目"
    frontend_path = root / frontend.PROJECT
    for name in frontend.PROJECT_FILES:
        write(frontend_path / name, name.encode("utf-8"))
    write(frontend_path / "src/main.ts", b"export {};")
    write(root / "tests/frontend/check.test.ts", b"export {};")
    write(frontend_path / "node_modules/local-marker/ignored.py", b"existing dev installation")
    return root


@pytest.fixture
def npm_build(project, monkeypatch):
    calls = []

    def run(command, *, cwd, check):
        assert command[0] == "locked-npm" and check
        assert cwd != project / frontend.PROJECT
        snapshot = cwd.parents[1]
        assert snapshot.parent == project / "build"
        assert (cwd / "package-lock.json").read_bytes() == (project / frontend.PROJECT / "package-lock.json").read_bytes()
        assert (snapshot / "tests/frontend/check.test.ts").is_file()
        assert not (cwd / "node_modules/local-marker").exists()
        calls.append(command[1:])
        if command[1:] == ["run", "build"]:
            vite_output(snapshot / paths.FRONTEND_BUILD_DIR)

    def toolchain():
        return "locked-npm"

    monkeypatch.setattr(frontend, "npm_toolchain", toolchain)
    monkeypatch.setattr(frontend.subprocess, "run", run)
    return calls


def test_isolated_build_hashes_sources_and_output(project, npm_build):
    destination = project / paths.FRONTEND_BUILD_DIR
    manifest = frontend.build(project, destination)

    assert npm_build == [["ci", "--include=dev", "--include=optional", "--no-audit", "--no-fund"], ["run", "build"]]
    assert manifest == frontend.verify_output(destination, frontend.source_hashes(project))
    assert manifest["toolchain"] == {"node": "24.15.0", "npm": "11.12.1"}
    assert "viewer/frontend/package-lock.json" in manifest["source_sha256"]
    assert "tests/frontend/check.test.ts" in manifest["source_sha256"]
    assert frontend.VITE_LICENSE in manifest["files"]
    assert (project / frontend.PROJECT / "node_modules/local-marker/ignored.py").is_file()
    assert all("node_modules" not in name for name in manifest["source_sha256"] | manifest["files"])


def test_ensure_reuses_offline_and_rebuilds_when_asset_set_changes(project, npm_build):
    destination = project / paths.FRONTEND_BUILD_DIR
    manifest = frontend.build(project, destination)
    npm_build.clear()
    assert frontend.ensure(project, destination) == manifest
    assert not npm_build

    unexpected = destination / "assets/from-other-generation.js"
    write(unexpected, b"old")
    assert frontend.ensure(project, destination) == manifest
    assert len(npm_build) == 2
    assert not unexpected.exists()


def test_failed_rebuild_preserves_old_files_and_refuses_them_for_new_input(project, npm_build, monkeypatch):
    destination = project / paths.FRONTEND_BUILD_DIR
    manifest = frontend.build(project, destination)
    write(project / frontend.PROJECT / "src/main.ts", b"export const changed = true;")

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(frontend.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        frontend.ensure(project, destination)
    assert json.loads((destination / frontend.MANIFEST_NAME).read_text(encoding="utf-8")) == manifest
    with pytest.raises(ValueError, match="SHA-256"):
        frontend.verify_output(destination, frontend.source_hashes(project))


def test_missing_vite_assets_and_escaping_destination_are_refused(project, npm_build, tmp_path):
    destination = project / paths.FRONTEND_BUILD_DIR
    frontend.build(project, destination)
    (destination / "assets/index-HASH.css").unlink()
    with pytest.raises(ValueError, match="缺失"):
        frontend.check_vite_output(destination, frontend.output_files(destination))
    with pytest.raises(ValueError, match="build"):
        frontend.build(project, tmp_path / "elsewhere")


def test_toolchain_reports_missing_and_different_versions(monkeypatch):
    monkeypatch.setattr(frontend.shutil, "which", lambda name: None)
    with pytest.raises(RuntimeError, match="node 24.15.0"):
        frontend.npm_toolchain()
    monkeypatch.setattr(frontend.shutil, "which", lambda name: name)
    versions = {"node": "v24.15.0\n", "npm.cmd": "11.12.0\n", "npm": "11.12.0\n"}
    monkeypatch.setattr(frontend.subprocess, "check_output", lambda command, **kwargs: versions[command[0]])
    with pytest.raises(RuntimeError, match="npm 11.12.1"):
        frontend.npm_toolchain()


def test_source_and_extracted_paths_do_not_depend_on_current_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "__file__", str(tmp_path / "viewer/paths.py"))
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    assert paths.frontend_root() == tmp_path / paths.FRONTEND_BUILD_DIR
    monkeypatch.setattr(sys, "frozen", True)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "已解包 目录"), raising=False)
    assert paths.frontend_root() == tmp_path / "已解包 目录" / paths.FRONTEND_BUNDLE_DIR


class Archive:
    def __init__(self, files):
        self.toc = {name.replace("/", "\\"): data for name, data in files.items()}

    def extract(self, name):
        return self.toc[name]


def test_onefile_verifies_each_embedded_vue_file_and_excludes_node(project, npm_build):
    destination = project / "build" / "private-package" / paths.FRONTEND_BUNDLE_DIR
    manifest = frontend.build(project, destination)
    files = {f"{paths.FRONTEND_BUNDLE_DIR}/{name}": (destination / name).read_bytes()
             for name in [*manifest["files"], frontend.MANIFEST_NAME]}
    onefile.verify_frontend(Archive(files), manifest)
    for altered in ({onefile.FRONTEND_MANIFEST: b"{}"},
                    {f"{paths.FRONTEND_BUNDLE_DIR}/assets/index-HASH.js": b"different"},
                    {f"{paths.FRONTEND_BUNDLE_DIR}/assets/stale.js": b"extra"},
                    {"somewhere/node_modules/vue/index.js": b"dependency tree"}, {"tools/node.exe": b"runtime"}):
        with pytest.raises(ValueError):
            onefile.verify_frontend(Archive(files | altered), manifest)


def test_application_manifest_lists_frontend_inputs_without_developer_installation(project):
    for name in ("launch.py", "build-windows.py", "EtherCAT-Viewer.spec", "requirements.txt", "THIRD-PARTY-NOTICES.md",
                 "viewer/requirements-build.txt", "viewer/native/src/hardware.cpp", "viewer/settings.py", "viewer/static/images/modules/e1682.png",
                 "viewer/static/vendor/LICENSE", "licenses/GPL-2.0.txt"):
        write(project / name, name.encode("utf-8"))
    inputs = onefile.application_inputs(project)
    assert "viewer/frontend/src/main.ts" in inputs and "viewer/frontend/package-lock.json" in inputs
    assert "viewer/static/images/modules/e1682.png" in inputs and "viewer/static/vendor/LICENSE" in inputs
    assert all("node_modules" not in name for name in inputs)
