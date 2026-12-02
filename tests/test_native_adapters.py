import ctypes
import json
import subprocess
from types import SimpleNamespace

import pytest

from viewer import adapters


GUID = "84A92EE4-8BCA-49C9-A645-09D4D46A8761"
INTERFACE = fr"\Device\NPF_{{{GUID}}}"


@pytest.fixture(autouse=True)
def isolated_dll(monkeypatch):
    monkeypatch.setattr(adapters, "_library", None)


def fake_wpcap(monkeypatch, names=(), error=None):
    """Build actual pcap_if_t nodes in ctypes-owned memory; no driver or socket."""
    nodes = [adapters._PcapInterface(name=name) for name in names]
    for current, following in zip(nodes, nodes[1:]):
        current.next = ctypes.pointer(following)
    freed = []

    def find(out, message):
        if error is not None:
            message.value = error
            return -1
        if nodes:
            ctypes.cast(out, ctypes.POINTER(adapters._PcapInterfacePtr))[0] = ctypes.pointer(nodes[0])
        return 0

    def free(head):
        assert nodes and ctypes.addressof(head.contents) == ctypes.addressof(nodes[0])
        freed.append(True)

    library = SimpleNamespace(pcap_findalldevs=find, pcap_freealldevs=free)

    def load(name, *, winmode):
        assert name == "wpcap.dll" and winmode == 0x800
        return library

    monkeypatch.setattr(ctypes, "CDLL", load)
    return library, freed


def windows_result(monkeypatch, data):
    def run(argv, **kwargs):
        assert "Get-NetAdapter -Physical | Where-Object InterfaceType -eq 6" in argv[-1]
        assert kwargs["encoding"] == "utf-8-sig" and kwargs["check"] and kwargs["timeout"] > 0
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(data, ensure_ascii=False))
    monkeypatch.setattr(adapters.subprocess, "run", run)


def physical_row():
    return {"Name": "以太网－测量 🧪", "InterfaceGuid": "{" + GUID.lower() + "}", "Status": "Up",
            "LinkSpeed": "100 Mbps", "InterfaceDescription": "万兆物理适配器"}


def test_x64_pcap_layout_and_signatures(monkeypatch):
    library, _ = fake_wpcap(monkeypatch)
    assert adapters._load_wpcap() is library
    assert library.pcap_findalldevs.argtypes == [ctypes.POINTER(adapters._PcapInterfacePtr), ctypes.POINTER(ctypes.c_char)]
    assert library.pcap_findalldevs.restype == ctypes.c_int
    assert library.pcap_freealldevs.argtypes == [adapters._PcapInterfacePtr]
    assert library.pcap_freealldevs.restype is None
    monkeypatch.setattr(ctypes, "CDLL", lambda *args, **kwargs: pytest.fail("loaded another DLL reference"))
    assert adapters._load_wpcap() is library
    assert ctypes.sizeof(adapters._PcapInterface) == 40
    members = ("next", "name", "description", "addresses", "flags")
    assert [getattr(adapters._PcapInterface, key).offset for key in members] == [0, 8, 16, 24, 32]


def test_npcap_list_matches_unicode_windows_snapshot_and_releases_head(monkeypatch):
    _, freed = fake_wpcap(monkeypatch, [b"NPF_Loopback", None, b"\xff", INTERFACE.lower().encode("ascii")])
    windows_result(monkeypatch, physical_row())  # PowerShell returns an object for a single row.
    info = adapters.adapters()
    assert info == {"items": [dict(guid=GUID, name="以太网－测量 🧪", description="万兆物理适配器", status="Up",
                                   speed="100 Mbps", interface=INTERFACE.lower())], "error": None}
    assert freed == [True]
    assert adapters.check_adapter(INTERFACE) == info["items"][0]
    assert freed == [True, True]


def test_empty_driver_list_and_no_physical_interfaces(monkeypatch):
    _, freed = fake_wpcap(monkeypatch)
    windows_result(monkeypatch, [])
    assert adapters.adapters() == {"items": [], "error": None}
    with pytest.raises(ValueError, match="不是当前 Windows 物理有线网卡"):
        adapters.check_adapter(INTERFACE)
    assert not freed


def test_driver_unavailable_keeps_windows_inventory(monkeypatch):
    def missing(_name, **_kwargs):
        raise OSError("系统找不到指定的模块")
    monkeypatch.setattr(ctypes, "CDLL", missing)
    windows_result(monkeypatch, physical_row())
    info = adapters.adapters()
    assert info["items"][0]["interface"] is None and info["items"][0]["name"] == physical_row()["Name"]
    assert "系统 wpcap.dll" in info["error"] and "WinPcap API 兼容模式" in info["error"]
    with pytest.raises(ValueError, match="Npcap"):
        adapters.check_adapter(INTERFACE)


def test_driver_enumeration_error_and_link_down_have_distinct_reasons(monkeypatch):
    _, freed = fake_wpcap(monkeypatch, error="读取接口被拒绝".encode())
    row = physical_row()
    windows_result(monkeypatch, row)
    with pytest.raises(ValueError, match="读取接口被拒绝"):
        adapters.check_adapter(INTERFACE)
    row["Status"] = "Disconnected"
    with pytest.raises(ValueError, match="链路未连接"):
        adapters.check_adapter(INTERFACE)
    assert not freed


def test_list_is_freed_on_python_traversal_error(monkeypatch):
    _, freed = fake_wpcap(monkeypatch, [INTERFACE.encode("ascii")])

    def failed_read(_node):
        raise RuntimeError("模拟读取列表时失败")
    monkeypatch.setattr(adapters._PcapInterface, "name", property(failed_read))
    with pytest.raises(RuntimeError, match="读取列表"):
        adapters._capture_interfaces()
    assert freed == [True]
