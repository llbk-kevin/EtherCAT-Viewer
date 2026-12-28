import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from textwrap import dedent
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from viewer.native import paths
from viewer.native import build as native_build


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


class SoemPatchTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "The SOEM build applies its fixed patch with Git")
    def test_soem_patch_verifies_original_diff_binding_and_result_bytes(self):
        original, updated = b"same\nbefore\n", b"same\nafter\n"
        member = "soem/oshw/win32/nicdrv.c"
        diff = (f"diff --git a/{member} b/{member}\n--- a/{member}\n+++ b/{member}\n"
                "@@ -1,2 +1,2 @@\n same\n-before\n+after\n").encode("ascii")
        header = b"#define SOEM_PDO_TRACE 1\n"
        tar = io.BytesIO()
        with tarfile.open(fileobj=tar, mode="w:gz") as package:
            item = tarfile.TarInfo(f"source/{member}")
            item.size = len(original)
            package.addfile(item, io.BytesIO(original))

        def sha(data):
            return hashlib.sha256(data).hexdigest()

        with tempfile.TemporaryDirectory(prefix="SOEM 补丁") as temp:
            patches = Path(temp)
            (patches / "pdo.patch").write_bytes(diff)
            (patches / "pdo.h").write_bytes(header)
            locked = {"file": "pdo.patch", "sha256": sha(diff), "headers": {"pdo.h": sha(header)},
                      "files": {member: {"before_sha256": sha(original), "after_sha256": sha(updated)}}}

            def apply():
                with tarfile.open(fileobj=io.BytesIO(tar.getvalue()), mode="r:gz") as package:
                    return native_build.soem_patch_outputs(package, "source", {"local_patches": [locked]}, patches)

            expected = {f"source/{member}": updated, "soem-patch-headers/pdo.h": header}
            self.assertEqual(apply(), expected)
            self.assertEqual(apply(), expected)
            checkout = patches / "checkout"
            git_env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
            subprocess.run(["git", "init", "--quiet", str(checkout)], check=True, env=git_env)
            with patch.object(tempfile, "tempdir", str(checkout)):
                self.assertEqual(apply(), expected)
            for name, data in (("pdo.patch", diff), ("pdo.h", header)):
                with self.subTest(name=name):
                    (patches / name).write_bytes(data + b"tampered\n")
                    with self.assertRaisesRegex(ValueError, "SHA-256"):
                        apply()
                    (patches / name).write_bytes(data)
            for key, message in (("before_sha256", "应用前"), ("after_sha256", "应用后")):
                with self.subTest(key=key), patch.dict(locked["files"][member], {key: sha(b"unexpected")}):
                    with self.assertRaisesRegex(ValueError, message):
                        apply()
            extra = diff + (b"diff --git a/unlocked.c b/unlocked.c\nnew file mode 100644\n"
                            b"--- /dev/null\n+++ b/unlocked.c\n@@ -0,0 +1 @@\n+extra\n")
            (patches / "pdo.patch").write_bytes(extra)
            with patch.dict(locked, {"sha256": sha(extra)}), self.assertRaisesRegex(ValueError, "修改的文件"):
                apply()


class NativePackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="内核 打包")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.native = self.root / "build/native"
        self.stage = self.root / "stage"
        soem, license_text = b"snapshot", b"license\n"
        soem_diff, soem_header = b"fixed SOEM patch\n", b"fixed SOEM binding\n"
        lock = {
            "soem": {
                "file": "source.tar.gz", "sha256": hashlib.sha256(soem).hexdigest(),
                "local_patches": [{"file": "pdo.patch", "sha256": hashlib.sha256(soem_diff).hexdigest(),
                                   "headers": {"pdo.h": hashlib.sha256(soem_header).hexdigest()}, "files": {}}],
            },
            "json_license": {"sha256": hashlib.sha256(license_text).hexdigest()},
            "json": {"sha256": hashlib.sha256(b"header").hexdigest()},
        }
        for name, data in {
            "viewer/native/dependencies.json": json.dumps(lock).encode(),
            "viewer/native/CMakeLists.txt": b"project(example)",
            "viewer/native/build.py": b"# build",
            "viewer/native/src/ipc.cpp": b"// ipc",
            "viewer/native/include/ipc.hpp": b"// abi",
            "viewer/native/patches/pdo.patch": soem_diff,
            "viewer/native/patches/pdo.h": soem_header,
            "viewer/native/tests/test_soem_pdo_trace.c": b"// fake pcap",
            "build/native/Release/ethercat-core.exe": b"native executable",
            "build/native/Release/viewer-atomic.dll": b"atomic dll",
            "build/native/_deps/nlohmann/LICENSE.MIT": license_text,
            "viewer/native/third_party/soem/source.tar.gz": soem,
            "viewer/native/third_party/nlohmann/json.hpp": b"header",
            "licenses/nlohmann-json-LICENSE.MIT": license_text,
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
        for name in ("pdo.patch", "pdo.h"):
            self.assertEqual(expected["source_sha256"][f"viewer/native/patches/{name}"],
                             hashlib.sha256(files[f"licenses/SOEM/patches/{name}"]).hexdigest())
        self.assertIn("viewer/native/tests/test_soem_pdo_trace.c", expected["source_sha256"])
        self.assertIn("licenses/nlohmann-json-LICENSE.MIT", files)
        build.verify_embedded(Archive(files), expected)
        for key in (build.MANIFEST, "viewer/native/ethercat-core.exe", "viewer/native/viewer-atomic.dll",
                    "licenses/GPL-2.0.txt", "licenses/nlohmann-json-LICENSE.MIT", "licenses/SOEM/patches/pdo.patch",
                    "licenses/SOEM/patches/pdo.h"):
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

    def test_locked_soem_patch_change_blocks_staging(self):
        (self.root / "viewer/native/patches/pdo.h").write_bytes(b"tampered binding")
        with self.assertRaisesRegex(ValueError, "哈希"):
            self.contents()
        self.sources = build.source_hashes(self.root)
        with self.assertRaisesRegex(ValueError, "SHA-256"):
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
