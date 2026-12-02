import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from viewer.native import paths


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("viewer_onefile_build", ROOT / "build-windows.py")
build = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build)


class NativePathTests(unittest.TestCase):
    def test_production_imports_and_diagnostic_cache_without_python_master(self):
        probe = dedent("""
            import sys
            sys.path.insert(0, sys.argv[1])

            forbidden = {"pysoem", "viewer.hardware", "viewer.worker"}
            attempts = []
            class NoPythonMaster:
                def find_spec(self, fullname, path, target=None):
                    if fullname in forbidden or fullname.startswith("pysoem."):
                        attempts.append(fullname)
                        raise ImportError(fullname)
            sys.meta_path.insert(0, NoPythonMaster())

            import viewer.adapters, viewer.buses, viewer.server, viewer.soak
            from viewer.native.service_runtime import NativeRuntime
            from viewer.native.management import NativeManagementCache
            from viewer.settings import bus_defaults
            cache = NativeManagementCache(bus_defaults("bus"), {"devices": [], "hardware_details": []},
                                          run_id="run", connection_epoch="epoch")
            assert cache.snapshot()["diagnostic"]["slaves"] == []
            assert not attempts, attempts
        """)
        result = subprocess.run([sys.executable, "-I", "-X", "utf8", "-c", probe, str(ROOT)],
                                capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_source_path_works_in_another_working_directory(self):
        with tempfile.TemporaryDirectory(prefix="中文 空格") as temp:
            root = Path(temp).resolve()
            release = root / "build/native/Release"
            release.mkdir(parents=True)
            (release / paths.CORE_NAME).touch()
            (release / paths.ATOMIC_NAME).touch()
            with patch.dict(os.environ, {"ETHERCAT_NATIVE_EXECUTABLE": ""}), \
                    patch.object(paths, "__file__", str(root / "viewer/native/paths.py")), \
                    patch.object(sys, "frozen", False, create=True):
                pair = paths.native_binaries()
            self.assertEqual(pair.executable, release / paths.CORE_NAME)
            self.assertEqual(pair.atomic_dll, release / paths.ATOMIC_NAME)

    def test_frozen_uses_extracted_files_and_reports_missing_sibling(self):
        with tempfile.TemporaryDirectory(prefix="单文件 资源") as temp:
            extracted = Path(temp).resolve()
            payload = extracted / paths.BUNDLE_DIR
            payload.mkdir(parents=True)
            (payload / paths.CORE_NAME).touch()
            # A similarly named library outside the native payload is not this build's sibling.
            (extracted / paths.ATOMIC_NAME).touch()
            with patch.dict(os.environ, {"ETHERCAT_NATIVE_EXECUTABLE": ""}), \
                    patch.object(sys, "frozen", True, create=True), \
                    patch.object(sys, "_MEIPASS", temp, create=True):
                with self.assertRaises(FileNotFoundError) as error:
                    paths.native_binaries()
                self.assertIn(str(payload / paths.ATOMIC_NAME), str(error.exception))
                (payload / paths.ATOMIC_NAME).touch()
                self.assertEqual(paths.native_binaries(), paths.NativeBinaries(
                    payload / paths.CORE_NAME, payload / paths.ATOMIC_NAME))

    def test_benchmark_override_remains_an_explicit_matched_pair(self):
        with tempfile.TemporaryDirectory(prefix="对比 N0") as temp:
            exe = Path(temp).resolve() / "候选内核.exe"
            with patch.dict(os.environ, {"ETHERCAT_NATIVE_EXECUTABLE": str(exe)}):
                with self.assertRaises(FileNotFoundError) as error:
                    paths.native_binaries()
                self.assertIn(str(exe), str(error.exception))
                exe.touch()
                exe.with_name(paths.ATOMIC_NAME).touch()
                self.assertEqual(paths.native_binaries().executable, exe)
                self.assertEqual(paths.native_binaries().atomic_dll.parent, exe.parent)


class Archive:
    def __init__(self, files):
        self.toc = {name.replace("/", "\\"): data for name, data in files.items()}

    def extract(self, name):
        return self.toc[name]


class NativePackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="内核 打包")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.native = self.root / "build/native"
        self.stage = self.root / "stage"
        soem, license_text = b"snapshot", b"license\n"
        lock = {
            "soem": {"file": "source.tar.gz", "sha256": hashlib.sha256(soem).hexdigest()},
            "json_license": {"sha256": hashlib.sha256(license_text).hexdigest()},
        }
        for name, data in {
            "viewer/native/dependencies.json": json.dumps(lock).encode(),
            "viewer/native/CMakeLists.txt": b"project(example)",
            "viewer/native/build.py": b"# build",
            "viewer/native/src/ipc.cpp": b"// ipc",
            "viewer/native/include/ipc.hpp": b"// abi",
            "build/native/Release/ethercat-core.exe": b"native executable",
            "build/native/Release/viewer-atomic.dll": b"atomic dll",
            "build/native/_deps/nlohmann/LICENSE.MIT": license_text,
            ".tooling/native-core/sources/source.tar.gz": soem,
            "licenses/SOEM-LICENSE.txt": b"soem exception",
            "licenses/GPL-2.0.txt": b"gpl",
        }.items():
            source = self.root / name
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(data)
        self.sources = build.source_hashes(self.root)

    def contents(self):
        manifest = build.stage_native(self.root, self.native, self.stage, self.sources)
        files = {name: (self.stage / name).read_bytes() for name in [*manifest["files"], build.MANIFEST]}
        return manifest, files

    def test_full_embedded_payload_and_source_identity(self):
        expected, files = self.contents()
        self.assertEqual(expected["source_sha256"]["viewer/native/src/ipc.cpp"],
                         hashlib.sha256(b"// ipc").hexdigest())
        self.assertEqual(files["licenses/SOEM/source.tar.gz"], b"snapshot")
        self.assertIn("licenses/nlohmann-json-LICENSE.MIT", files)
        build.verify_embedded(Archive(files), expected)
        for key in (build.MANIFEST, "viewer/native/ethercat-core.exe", "viewer/native/viewer-atomic.dll",
                    "licenses/GPL-2.0.txt", "licenses/nlohmann-json-LICENSE.MIT"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    build.verify_embedded(Archive({k: v for k, v in files.items() if k != key}), expected)

    def test_archive_must_match_binary_and_manifest_and_omit_driver(self):
        expected, files = self.contents()
        for changed in ({"viewer/native/ethercat-core.exe": b"wrong binary"}, {build.MANIFEST: b"{}"},
                        {"vendor/Npcap/Packet.DLL": b"external driver"},
                        {"pysoem/pysoem.cp312-win_amd64.pyd": b"old master"},
                        {"pysoem-1.1.13.dist-info/METADATA": b"old package"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                build.verify_embedded(Archive({**files, **changed}), expected)

    def test_embedded_python_archive_contains_only_the_native_production_path(self):
        modules = {"viewer.adapters", "viewer.server", "viewer.native.service_runtime", "viewer.native.management"}
        reader = SimpleNamespace(toc={"PYZ.pyz": (0, 0, 0, 0, "z")},
                                 open_embedded_archive=lambda name: SimpleNamespace(toc=modules))
        build.verify_python_modules(reader)
        for module in ("viewer.hardware", "viewer.worker", "pysoem.pysoem"):
            modules.add(module)
            with self.subTest(module=module), self.assertRaisesRegex(ValueError, "旧 Python"):
                build.verify_python_modules(reader)
            modules.remove(module)
        modules.remove("viewer.native.management")
        with self.assertRaisesRegex(ValueError, "缺少原生管理模块"):
            build.verify_python_modules(reader)

    def test_locked_license_mismatch_blocks_staging(self):
        (self.native / "_deps/nlohmann/LICENSE.MIT").write_bytes(b"unknown license")
        with self.assertRaisesRegex(ValueError, "哈希"):
            self.contents()

    @unittest.skipUnless(sys.platform == "win32", "Windows package build lock")
    def test_package_lock_is_exclusive_and_releasable(self):
        with build.build_lock(self.native):
            with self.assertRaises(RuntimeError), build.build_lock(self.native):
                self.fail("entered the same build twice")
        with build.build_lock(self.native):
            self.assertTrue((self.native / "onefile.lock").is_file())

    def test_outer_checksum_and_manifest_match_the_distributed_asset(self):
        stage = self.root / "publish"
        stage.mkdir()
        asset = stage / build.ASSET
        asset.write_bytes(b"one-file archive")
        manifest, _ = self.contents()
        dist = self.root / "dist"
        application = {"source_sha256": {"launch.py": "digest-from-checkout"}}
        build.publish(stage, dist, manifest, application)
        published = dist / asset.name
        report = json.loads(published.with_suffix(".exe.manifest.json").read_text(encoding="utf-8"))
        digest = build.file_hash(published)
        self.assertEqual(report["asset"], {"name": asset.name, "size_bytes": published.stat().st_size,
                                            "sha256": digest})
        self.assertEqual(report["native"], manifest)
        self.assertEqual(report["application"], application)
        self.assertEqual(published.with_suffix(".exe.sha256").read_text(encoding="utf-8"), f"{digest}  {asset.name}\n")

    def test_open_destination_leaves_previous_exe_and_both_sidecars_intact(self):
        stage, dist = self.root / "publish", self.root / "dist"
        stage.mkdir()
        dist.mkdir()
        (stage / build.ASSET).write_bytes(b"new executable")
        previous = [dist / (build.ASSET + suffix) for suffix in ("", ".sha256", ".manifest.json")]
        for p in previous:
            p.write_bytes(p.name.encode())
        real_replace = os.replace

        def fail_exe(source, target):
            if target == previous[0]:
                raise PermissionError("active binary")
            real_replace(source, target)

        with patch.object(os, "replace", side_effect=fail_exe), self.assertRaises(PermissionError):
            build.publish(stage, dist, {}, {})
        for p in previous:
            self.assertEqual(p.read_bytes(), p.name.encode())
