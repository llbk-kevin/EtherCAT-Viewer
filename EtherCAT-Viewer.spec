from importlib.metadata import distributions
import json
import os
from pathlib import Path
import sys

root = Path(SPECPATH)
sys.path.insert(0, str(root))
from viewer import __version__
from viewer.frontend.build import MANIFEST_NAME as FRONTEND_MANIFEST_NAME
from viewer.native.paths import ATOMIC_NAME, BUNDLE_DIR, CORE_NAME
from viewer.paths import FRONTEND_BUNDLE_DIR

stage = os.environ.get("ETHERCAT_PACKAGE_PAYLOAD")
if not stage:
    raise SystemExit("请通过 python build-windows.py 生成并校验前端与原生通信组件。")
payload = Path(stage)
manifest_path = Path(BUNDLE_DIR) / "native-manifest.json"
manifest = json.loads((payload / manifest_path).read_text(encoding="utf-8"))
native_binaries, native_data = [], []
for path in [*(Path(name) for name in manifest["files"]), manifest_path]:
    records = native_binaries if path.name in (CORE_NAME, ATOMIC_NAME) else native_data
    records.append((str(payload / path), path.parent.as_posix()))
frontend_dir = Path(FRONTEND_BUNDLE_DIR)
frontend_manifest = frontend_dir / FRONTEND_MANIFEST_NAME
frontend = json.loads((payload / frontend_manifest).read_text(encoding="utf-8"))
frontend_files = [*(frontend_dir / name for name in frontend["files"]), frontend_manifest]
frontend_data = [(str(payload / path), path.parent.as_posix()) for path in frontend_files]
notices = [(str(Path(sys.base_prefix) / "LICENSE.txt"), "licenses/Python")]
for distribution in distributions():
    # A package venv reused from v0.3 may still contain the former Python master.
    if distribution.metadata["Name"].casefold() == "pysoem":
        continue
    for entry in distribution.files or ():
        if entry.name.lower().startswith(("license", "copying", "notice")):
            source = distribution.locate_file(entry)
            if source.is_file():
                notices.append((str(source), f"licenses/{distribution.metadata['Name']}"))

analysis = Analysis(
    [str(root / "launch.py")],
    pathex=[str(root)],
    binaries=native_binaries,
    datas=[(str(root / "viewer" / "static"), "viewer/static"),
           (str(root / "THIRD-PARTY-NOTICES.md"), "."), *frontend_data, *native_data, *notices],
    hiddenimports=["viewer.server", "uvicorn.lifespan.on", "uvicorn.loops.auto",
                   "uvicorn.protocols.http.auto", "uvicorn.protocols.websockets.auto"],
    excludes=["pysoem", "viewer.hardware", "viewer.worker"],
)
# The native core loads the operator's system installation of Npcap.
npcap_files = {"wpcap.dll", "packet.dll"}
analysis.binaries = [
    entry for entry in analysis.binaries
    if Path(entry[0]).name.lower() not in npcap_files and Path(entry[1]).name.lower() not in npcap_files
]
exe = EXE(
    PYZ(analysis.pure), analysis.scripts, analysis.binaries, analysis.datas, [],
    name=f"EtherCAT-Viewer-v{__version__}-windows-x64", console=True, upx=False,
)
