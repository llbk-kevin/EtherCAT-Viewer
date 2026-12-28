"""Windows 物理有线网卡与 Npcap 捕获接口的 GUID 对照。"""
import ctypes
import json
import re
import subprocess
from threading import Lock
from uuid import UUID

from .paths import powershell_path


class _PcapInterface(ctypes.Structure):
    pass


_PcapInterfacePtr = ctypes.POINTER(_PcapInterface)
_PcapInterface._fields_ = [
    ("next", _PcapInterfacePtr),
    ("name", ctypes.c_char_p),
    ("description", ctypes.c_char_p),
    ("addresses", ctypes.c_void_p),  # pcap_addr_t*，本程序不读取 IP 地址。
    ("flags", ctypes.c_uint32),
]

_library = None
_library_lock = Lock()


def _load_wpcap():
    # Native SOEM also requires Npcap's system WinPcap-compatible DLL.
    # pcap_findalldevs uses the C calling convention.
    global _library
    with _library_lock:
        if _library is None:
            try:
                library = ctypes.CDLL("wpcap.dll", winmode=0x00000800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
                library.pcap_findalldevs.argtypes = [ctypes.POINTER(_PcapInterfacePtr), ctypes.POINTER(ctypes.c_char)]
                library.pcap_findalldevs.restype = ctypes.c_int
                library.pcap_freealldevs.argtypes = [_PcapInterfacePtr]
                library.pcap_freealldevs.restype = None
            except (OSError, AttributeError) as exc:
                raise RuntimeError(f"无法加载系统 wpcap.dll。请安装 Npcap 并启用 WinPcap API 兼容模式。{exc}") from exc
            _library = library
        return _library


def _capture_interfaces():
    library = _load_wpcap()
    head = _PcapInterfacePtr()
    error = ctypes.create_string_buffer(256)  # PCAP_ERRBUF_SIZE
    if library.pcap_findalldevs(ctypes.byref(head), error) != 0:
        try:
            detail = error.value.decode("utf-8")
        except UnicodeDecodeError:
            detail = error.value.decode("mbcs", errors="replace")
        raise RuntimeError(f"Npcap 无法枚举捕获接口：{detail or '驱动未返回错误说明'}")
    try:
        names = []
        node = head
        while node:
            item = node.contents
            name = item.name
            if name and name.isascii():  # Windows NPF GUID 由 ASCII 字符组成。
                names.append(name.decode("ascii"))
            node = item.next
        return names
    finally:
        if head:
            library.pcap_freealldevs(head)


def adapter_guid(value):
    try:
        return str(UUID(value)).upper()
    except (AttributeError, ValueError, TypeError) as exc:
        raise ValueError("网卡 GUID 格式无效") from exc


def _physical_adapters():
    command = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "Get-NetAdapter -Physical | Where-Object InterfaceType -eq 6 | "
        "Select-Object Name,InterfaceGuid,Status,LinkSpeed,InterfaceDescription,DriverVersion | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        [powershell_path(), "-NoProfile", "-NonInteractive", "-Command", command],
        check=True, capture_output=True, encoding="utf-8-sig", timeout=5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    rows = json.loads(result.stdout or "[]") or []
    return rows if isinstance(rows, list) else [rows]


def adapters():
    rows = _physical_adapters()
    try:
        visible = {name.upper(): name for name in _capture_interfaces()}
        error = None
    except (OSError, RuntimeError) as exc:
        visible, error = {}, str(exc)
    items = []
    for row in rows:
        guid = adapter_guid(row["InterfaceGuid"])
        ident = fr"\Device\NPF_{{{guid}}}"
        item = dict(guid=guid, name=row["Name"], description=row["InterfaceDescription"],
                    status=row["Status"], speed=row["LinkSpeed"], interface=visible.get(ident.upper()))
        if row.get("DriverVersion"):
            item["driver_version"] = row["DriverVersion"]
        items.append(item)
    return {"items": items, "error": error}


def check_adapter(ifname):
    match = re.fullmatch(r"\\Device\\NPF_\{([0-9A-F-]{36})\}", ifname, re.I) if isinstance(ifname, str) else None
    if not match:
        raise ValueError("请选择可用的 EtherCAT 有线网卡")
    guid = adapter_guid(match[1])
    result = adapters()
    row = next((item for item in result["items"] if item["guid"] == guid), None)
    if row is None:
        raise ValueError("所选网卡不是当前 Windows 物理有线网卡")
    if row["status"] != "Up":
        raise ValueError(f"所选网卡「{row['name']}」链路未连接，请检查网线和 EK1100 电源")
    if not row["interface"]:
        raise ValueError(result["error"] or f"Npcap 无法访问网卡「{row['name']}」")
    return row
