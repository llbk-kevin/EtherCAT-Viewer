import ctypes
import json
import re
import subprocess
import threading
import time
from uuid import UUID

from .hardware_management import ManagementReads
from .paths import powershell_path
from .pdo import Mapping, Entry, read_int, read_mapping, raw_voltage, volts
from .topology import PRODUCTS, discover
from .drivers.typed import TemperatureCodec, EncoderCodec

EXPECTED = [(0x044C2C52, "EK1100"), (0x0C203052, "EL3104"), (0x10263052, "EL4134")]
INIT, PREOP, SAFEOP, OP = 1, 2, 4, 8

def load_driver():
    try:
        import pysoem
    except ImportError as exc:
        raise RuntimeError("无法加载 PySOEM。请安装 Npcap 并启用 WinPcap API 兼容模式。") from exc
    return pysoem

def adapter_guid(value):
    try:
        return str(UUID(value)).upper()
    except (AttributeError, ValueError, TypeError) as exc:
        raise ValueError("网卡 GUID 格式无效") from exc


def adapters():
    command = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        "Get-NetAdapter -Physical | Where-Object InterfaceType -eq 6 | "
        "Select-Object Name,InterfaceGuid,Status,LinkSpeed,InterfaceDescription | ConvertTo-Json -Compress"
    )
    result = subprocess.run(
        [powershell_path(), "-NoProfile", "-NonInteractive", "-Command", command],
        check=True, capture_output=True, encoding="utf-8-sig", timeout=5,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    rows = json.loads(result.stdout or "[]") or []
    rows = rows if isinstance(rows, list) else [rows]
    try:
        visible = {
            _text(item.name).upper(): _text(item.name)
            for item in load_driver().find_adapters()
        }
        error = None
    except Exception as exc:
        visible, error = {}, str(exc)
    items = []
    for row in rows:
        guid = adapter_guid(row["InterfaceGuid"])
        ident = fr"\Device\NPF_{{{guid}}}"
        items.append(dict(guid=guid, name=row["Name"], description=row["InterfaceDescription"],
                          status=row["Status"], speed=row["LinkSpeed"],
                          interface=visible.get(ident.upper())))
    return {"items": items, "error": error}


def _text(value):
    return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value)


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


def identities(master):
    master.read_state()
    return [dict(name=s.name, vendor=f"0x{s.man:08X}", product=f"0x{s.id:08X}",
                 revision=f"0x{s.rev:08X}", state=f"0x{s.state:02X}",
                 al_status=f"0x{s.al_status:04X}") for s in master.slaves]

AL_MESSAGES = {0x001B: "过程数据看门狗超时", 0x001C: "SyncManager 配置无效", 0x001D: "输出配置无效",
               0x001E: "输入配置无效", 0x002D: "未收到同步信号", 0x002E: "周期过短", 0x0030: "DC 配置无效",
               0x0032: "DC 锁相错误", 0x0033: "DC 同步 I/O 错误", 0x0034: "DC 同步超时",
               0x0035: "DC 周期不符合要求", 0x0036: "DC SYNC0 周期不符合要求", 0x0037: "DC SYNC1 周期不符合要求"}


def state_failure(stage, devices):
    rows = []
    for i,d in enumerate(devices,1):
        code = int(d["al_status"],16)
        state = int(d["state"],16)
        if code or state & 0x10:
            rows.append(f"从站 {i} {d['name']}：{AL_MESSAGES.get(code,'设备报告状态错误')}（AL 0x{code:04X}）")
    return f"未进入 {stage}；"+"；".join(rows or ["从站未达到请求状态，详见诊断记录"])


def signed_default(slave, index):
    for sub in (1, 2, 7):
        if read_int(slave, index, sub, 1) != 0:
            raise ValueError(f"{slave.name} CoE {index:04X}:{sub:02X} 为非默认缩放、表示或用户校准")

class BusLock:
    def __init__(self, guid):
        kernel = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel.CreateMutexW.restype = ctypes.c_void_p
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self.handle = kernel.CreateMutexW(None, False, f"Local\\EtherCAT-Viewer-{guid}")
        error = ctypes.get_last_error()
        if not self.handle:
            raise ctypes.WinError(error)
        if error == 183:
            self.close()
            raise RuntimeError("EtherCAT 网卡正在被本项目的另一个实机进程使用")

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

def validate_topology(slaves):
    topology = discover(slaves)
    if topology["issues"]:
        raise ValueError("；".join(topology["issues"]))


def channel_catalog(slaves):
    topology = discover(slaves)
    return topology["channels"], topology["fingerprint"]


class Hardware:
    def __init__(self, ifname, bus_id="", topology=None):
        self._owner = threading.current_thread()
        adapter = check_adapter(ifname)
        self.master = load_driver().Master()
        self.opened = self.output_ready = False
        self.devices, self.mapping = [], {}
        self.channels = {"ai": [], "ao": []}
        self.fingerprint = ""
        self.ai_modules, self.ao_modules = [], []
        self.typed_modules = []
        self.typed_samples = []
        self.topology = None
        self.bus_id = bus_id
        self.expected = self.watchdog = None
        self.bus_lock = BusLock(adapter["guid"])
        try:
            self.master.open(adapter["interface"])
            self.opened = True
            self.master.config_init()
            self.devices = identities(self.master)
            self.topology = discover(self.master.slaves, bus_id, topology, inspect=True)
            self.channels = self.topology["channels"]
            self.fingerprint = self.topology["fingerprint"]
            self.refresh_devices(self.devices)
            for slave, module in zip(self.master.slaves, self.topology["modules"]):
                if module["kind"] == "ai":
                    self.ai_modules.append([slave, None])
                elif module["kind"] == "ao":
                    self.ao_modules.append([slave, None])
                elif module["kind"] in ("counter", "temperature"):
                    self.typed_modules.append([slave, module, None])
        except Exception:
            self.close()
            raise

    def _check_owner(self):
        current = threading.current_thread()
        if not hasattr(self, "_owner"):
            self._owner = current
        elif self._owner is not current:
            raise RuntimeError("EtherCAT 主站只能由其通信线程访问")

    @property
    def management(self):
        self._check_owner()
        if not hasattr(self, "_management"):
            self._management = ManagementReads(self)
        return self._management

    def refresh_devices(self, devices=None):
        self._check_owner()
        self.devices = identities(self.master) if devices is None else devices
        for device, module in zip(self.devices, self.topology["modules"]):
            device.update({key:module[key] for key in ("module_id","station_id","station_index","slot","position","slave_position","kind","label")})
        self.topology["devices"] = self.devices
        return self.devices

    def module_id(self, slave):
        position = self.master.slaves.index(slave)+1
        if getattr(self,"topology",None):
            return self.topology["modules"][position-1]["id"]
        matches = [c for kind in ("ai","ao","typed") for c in self.channels.get(kind,[]) if c["slave_position"] == position]
        return matches[0]["module_id"] if matches else f"s{position}:{slave.name}"

    @staticmethod
    def dc_parameters(slave):
        # 官方 ESI：EL31xx DCIN / EL4xxx DC，2026-11-23 核对。
        revision = slave.rev >> 16
        if slave.id == EXPECTED[1][0] and revision in (16, 17, 18, 19, 20):
            return (-100000 if revision >= 18 else 0), (25000 if revision >= 18 else 5000)
        if slave.id == EXPECTED[2][0] and revision in range(1016, 1022):
            return 0, 100000
        raise ValueError(f"{slave.name} Revision 0x{slave.rev:08X} 的 DC ESI 参数尚未核对；请选择帧同步或自由运行")

    def configure(self, configuration=None):
        self._check_owner()
        self._management = ManagementReads(self)
        if getattr(self,"topology",None):
            saved = (configuration or {}).get("topology",{})
            if self.topology["issues"] or not saved.get("confirmed") or saved.get("fingerprint") != self.fingerprint:
                raise ValueError("请先确认当前扫描拓扑和受影响映射")
        self.configuration = configuration
        self.parameter_values = {}
        self.parameter_modes = {self.module_id(s): None for s, _ in self.ai_modules + self.ao_modules}
        self.zero_values = [0.0] * len(self.channels["ao"])
        self.hardware_details = []
        pending = []
        for modules, output in ((self.ai_modules, False), (self.ao_modules, True)):
            for pair in modules:
                slave = pair[0]
                for ch in range(4):
                    idx = 0x8000 + 16 * ch
                    signed_default(slave, idx)
                    if configuration is None and output and (read_int(slave, idx, 5, 1) != 0 or
                                   read_int(slave, idx, 0x13, 2, True) != 0):
                        raise ValueError(f"{slave.name} 通道 {ch+1} 看门狗替代值必须为零")
                pending.append((pair, output, read_mapping(slave, 0x1C12 if output else 0x1C13)))
        if configuration is not None:
            self.apply_configuration(configuration)
        typed_pending = self.configure_typed(configuration or {})
        self.master.manual_state_change = 1
        self.master.config_map()
        sm_details = []
        for slave, _mapping in self.ao_modules:
            sm = slave._fprd(0x0810, 8, 2000)
            if int.from_bytes(sm[2:4], "little") != 8 or not sm[4] & 0x04:
                raise RuntimeError(f"{slave.name} SM2 方向或长度异常：{sm.hex()}")
            if not sm[4] & 0x40:
                slave._fpwr(0x0816, bytes([sm[6] & ~1]), 2000)
                try:
                    slave._fpwr(0x0814, bytes([sm[4] | 0x40]), 2000)
                finally:
                    slave._fpwr(0x0816, bytes([sm[6]]), 2000)
            sm_details.append({"original": sm[4], "active": slave._fprd(0x0814, 1, 2000)[0]})
        for pair, output, entries in pending:
            pair[1] = Mapping(entries, len(pair[0].output if output else pair[0].input), output)
        for pair, inputs, outputs, options in typed_pending:
            slave,module,_ = pair
            if module["kind"] == "counter":
                codec = EncoderCodec(inputs,len(slave.input),outputs,len(slave.output))
                codec.scaling = options
                slave.output = codec.output()
            else:
                codec = TemperatureCodec(inputs,len(slave.input),options)
            pair[2] = codec
        self.output_ready = True
        self.mapping = dict(ai=[m.describe() for _, m in self.ai_modules],
                            ao=[m.describe() for _, m in self.ao_modules],
                            channels=self.channels, fingerprint=self.fingerprint, sm2=sm_details)
        watchdogs = []
        for slave, _ in self.ao_modules:
            target = configuration.get("modules",{}).get(self.module_id(slave),{}).get("watchdog_ms",600) if configuration else 100
            value = slave.get_watchdog("processdata")
            if abs(value-target) > 1:
                slave.set_watchdog("processdata", target)
                value = slave.get_watchdog("processdata")
            if abs(value-target) > 1 or not slave._fprd(0x0814, 1, 2000)[0] & 0x40:
                raise RuntimeError(f"{slave.name} 过程数据看门狗回读异常：{value} ms")
            watchdogs.append(value)
            self.management.remember_parameter(f"modules/{self.module_id(slave)}/watchdog_ms", round(value))
        self.watchdog = max(watchdogs) if watchdogs else None
        self.mapping["watchdogs_ms"] = watchdogs
        for slave,module,codec in getattr(self,"typed_modules",[]):
            self.hardware_details.append(dict(id=module["id"],position=module["position"],name=module["name"],kind=module["kind"],sync_mode=0,supported_modes=1))
        self.expected = self.master.expected_wkc
        if self.expected <= 0:
            raise RuntimeError("PDO 预期 WKC 无效")
        self.dc_enabled = any(d["sync_mode"] in (2, 3) for d in self.hardware_details)
        if configuration and self.dc_enabled:
            if not self.master.config_dc():
                raise ValueError("当前从站未发现可用 DC 时钟")
            for (slave, _), detail in zip(self.ai_modules + self.ao_modules, self.hardware_details):
                if detail["sync_mode"] in (2, 3):
                    shift, sync1 = self.dc_parameters(slave)
                    slave.dc_sync(True, configuration["hardware"]["period_ms"]*1000000, shift, sync1)
                    detail["dc"] = dict(sync0_shift_ns=shift, sync1_delta_ns=sync1, cycle_ns=configuration["hardware"]["period_ms"]*1000000)
        self.parameter_poll_start()
        self.master.state = SAFEOP
        self.master.write_state()
        self.master.state_check(SAFEOP, 2000000)
        self.devices = identities(self.master)
        if any(s.state != SAFEOP for s in self.master.slaves):
            raise RuntimeError(state_failure("SAFEOP", self.devices))
        # 进入 OP 前也必须按 DC 周期供给零 PDO，避免初始化循环错过 SYNC1。
        next_send = 0
        period_ns = (configuration or {}).get("hardware", {}).get("period_ms", 10)*1000000
        def zero_exchange():
            nonlocal next_send
            if next_send:
                time.sleep(max(0,(next_send-time.perf_counter_ns())/1e9))
            wkc = self.exchange(self.zero_values)
            if self.dc_enabled:
                reference = getattr(self.master,"dc_time",0)
                target = -min(period_ns//4,1000000)
                phase = (reference-target+period_ns//2)%period_ns-period_ns//2
                next_send = self.last_send_ns+period_ns-phase
            else:
                next_send = self.last_send_ns+period_ns
            return wkc
        warmup = time.monotonic()+(0.25 if self.dc_enabled else 0.03)
        while time.monotonic() < warmup:
            zero_exchange()
        self.master.read_state()
        if any(s.state & 0x10 and s.al_status == 0x001B for s in self.master.slaves):
            self.master.state = SAFEOP | 0x10
            self.master.write_state()
            self.master.state_check(SAFEOP,200000)
            zero_exchange()
        self.master.state = OP
        self.master.write_state()
        deadline = time.monotonic()+3
        acknowledged_watchdog = False
        while time.monotonic() < deadline:
            wkc = zero_exchange()
            if self.master.state_check(OP,2000) == OP and wkc == self.expected:
                if self.check_op():
                    return
            else:
                self.master.read_state()
            if not acknowledged_watchdog and any(s.state & 0x10 and s.al_status==0x001B for s in self.master.slaves):
                acknowledged_watchdog = True
                self.master.state = SAFEOP | 0x10
                self.master.write_state()
                zero_exchange()
                self.master.state = OP
                self.master.write_state()
        raise RuntimeError(state_failure("OP", identities(self.master)))


    def apply_configuration(self, configuration):
        self._check_owner()
        from .calibration import drive_voltage
        h = configuration["hardware"]
        profiles = configuration["channels"]
        policies = configuration["faults"]["policies"]["bus"]
        def checked_write(slave, index, sub, value, size, signed=False):
            slave.sdo_write(index, sub, int(value).to_bytes(size, "little", signed=signed))
            if read_int(slave, index, sub, size, signed) != value:
                raise RuntimeError(f"{slave.name} 参数 {index:04X}:{sub:02X} 回读不一致")
        for kind, modules in (("ai", self.ai_modules), ("ao", self.ao_modules)):
            for module_index, (slave, _) in enumerate(modules):
                position = self.master.slaves.index(slave)+1
                module = configuration.get("modules",{}).get(self.module_id(slave),{})
                selection = module.get("filter","current")
                parameter = 0x1C33 if kind == "ai" else 0x1C32
                supported = read_int(slave, parameter, 4, 2)
                minimum = read_int(slave, parameter, 5, 4)
                mode = read_int(slave, parameter, 1, 2)
                if h["sync"] != "current":
                    requested = {"freerun": 0, "sm": 1, "dc": (3 if supported & 8 else 2) if kind == "ai" else (2 if supported & 4 else 3)}[h["sync"]]
                    mask = (4|8) if h["sync"] == "dc" else 1 << requested
                    if not supported & mask:
                        raise ValueError(f"{slave.name} 不支持选择的同步模式")
                    if minimum and h["period_ms"]*1000000 < minimum:
                        raise ValueError(f"{slave.name} 周期低于设备报告的最小周期")
                    if h["sync"] != "dc":
                        slave.dc_sync(False, 0)
                    if kind == "ai":
                        selected_filter = selection
                        if h["sync"] in ("sm", "dc"):
                            selected_filter = "off"
                        elif h["sync"] == "freerun" and selected_filter == "current":
                            selected_filter = "fir50"
                        self.set_filter(slave, selected_filter, checked_write)
                    checked_write(slave, parameter, 1, requested, 2)
                    mode = requested
                elif kind == "ai" and selection != "current":
                    self.set_filter(slave, selection, checked_write)
                    mode = read_int(slave, parameter, 1, 2)
                detail = dict(id=self.module_id(slave),position=position,name=slave.name, kind=kind, sync_mode=mode, supported_modes=supported,
                              minimum_cycle_ns=minimum)
                self.management.configured_parameter("sync", f"{detail['id']}/sync", [mode])
                if kind == "ai":
                    detail.update(filter_enabled=read_int(slave, 0x8000, 6, 1), filter_index=read_int(slave, 0x8000, 0x15, 2))
                    self.management.configured_parameter("ai_filter", f"modules/{detail['id']}/filter",
                                                         [detail["filter_enabled"], detail["filter_index"]])
                else:
                    detail["outputs"] = []
                    for channel in range(4):
                        physical = self.channels["ao"][module_index*4+channel]["id"]
                        profile = profiles.get(physical, {})
                        self.zero_values[module_index*4+channel] = drive_voltage(0, profile)
                        rule = policies.get(physical, {"action": "zero", "voltage": 0})
                        value = 0 if rule["action"] != "value" else rule["voltage"]
                        idx = 0x8000+channel*16
                        checked_write(slave, idx, 0x13, raw_voltage(drive_voltage(value, profile)), 2, True)
                        action = 2 if rule["action"] == "hold" else 0
                        checked_write(slave, idx, 5, action, 1)
                        detail["outputs"].append(dict(channel=channel+1, watchdog_action=rule["action"], default_raw=read_int(slave,idx,0x13,2,True), zero_command_v=self.zero_values[module_index*4+channel]))
                        self.management.configured_parameter("policy", f"faults/policies/bus/{physical}",
                                                             [action, detail["outputs"][-1]["default_raw"]])
                self.hardware_details.append(detail)

    @staticmethod
    def set_filter(slave, selection, checked_write):
        if selection == "current":
            return
        checked_write(slave, 0x8000, 6, 0, 1)
        if selection != "off":
            index = 0 if selection == "fir50" else 1 if selection == "fir60" else int(selection[3:])+1
            checked_write(slave, 0x8000, 0x15, index, 2)
            checked_write(slave, 0x8000, 6, 1, 1)

    def configure_typed(self, configuration):
        self._check_owner()
        pending = []
        self.typed_parameter_values = {}
        for pair in getattr(self, "typed_modules", []):
            slave, module, _ = pair
            revision = slave.rev >> 16
            supported = (16,20) if module["kind"] == "counter" else (22,)
            if revision not in supported:
                raise ValueError(f"{slave.name} Revision {revision} 的参数尚未核对")
            options = configuration.get("modules",{}).get(module["id"],{})
            def write(index, sub, value, size):
                slave.sdo_write(index,sub,int(value).to_bytes(size,"little"))
                if read_int(slave,index,sub,size) != value:
                    raise ValueError(f"{slave.name} 参数 {index:04X}:{sub:02X} 回读不一致")
            inputs = read_mapping(slave,0x1C13)
            outputs = read_mapping(slave,0x1C12) if module["kind"] == "counter" else []
            # 新类型使用各自明确支持的自由运行模式，电压模块的全局同步选择不扩散到此处。
            slave.dc_sync(False,0)
            if module["kind"] == "counter":
                write(0x1C32,1,0,2)
                write(0x1C33,1,0,2)
                modes = options.get("counter_modes",["encoder","encoder"])
                scaling = []
                for i in range(2):
                    write(0x8000+16*i,3,int(modes[i] == "counter"),1)
                    if read_int(slave,0x8000+16*i,10,1):
                        raise ValueError("EL5152 启用了微增量，当前驱动需要关闭微增量后核对")
                    scale = dict(period_ns=read_int(slave,0x8000+16*i,0x14,2),frequency=read_int(slave,0x8000+16*i,0x13,2))
                    if not scale["frequency"] or not scale["period_ns"]:
                        raise ValueError("EL5152 周期或频率比例无效")
                    scaling.append(scale)
                self.typed_parameter_values[f"modules/{module['id']}/counter_modes"] = list(modes)
                pending.append((pair,inputs,outputs,scaling))
            else:
                write(0x1C33,1,0,2)
                sensors, wires = options.get("sensor_types",[0,0]),options.get("wire_modes",[0,0])
                presentations = []
                for i in range(2):
                    index = 0x8000+16*i
                    if read_int(slave,index,1,1) or read_int(slave,index,5,1) or read_int(slave,index,10,1):
                        raise ValueError("EL3202 用户缩放、Siemens 编码或用户校准已启用，需要先核对")
                    presentation = read_int(slave,index,2,1)
                    if presentation not in (0,1,2):
                        raise ValueError("EL3202 数值表示方式不受支持")
                    presentations.append(presentation)
                    write(index,0x19,sensors[i],2)
                    write(index,0x1A,wires[i],2)
                    write(index,6,1,1)
                write(0x8000,0x15,options.get("filter",0),2)
                for key,value in (("sensor_types",sensors),("wire_modes",wires),("filter",options.get("filter",0))):
                    self.typed_parameter_values[f"modules/{module['id']}/{key}"] = value
                pending.append((pair,inputs,outputs,presentations))
        for path, value in self.typed_parameter_values.items():
            self.management.remember_parameter(path, value)
        return pending

    def read_typed(self):
        self._check_owner()
        self.typed_samples = []
        acknowledged = getattr(self,"last_wkc",None) == self.expected
        for slave,module,codec in getattr(self,"typed_modules",[]):
            values = codec.decode(slave.input,acknowledged) if module["kind"] == "counter" else codec.decode(slave.input)
            channels = [c for c in self.channels["typed"] if c["module_id"] == module["id"]]
            for channel,value in zip(channels,values):
                if not acknowledged:
                    value.update(value=None,valid=False)
                self.typed_samples.append(dict(id=channel["id"],channel_id=channel["id"],**value))

    def request_counter(self, channel_id, value):
        self._check_owner()
        channel = next((c for c in self.channels.get("typed",[]) if c["id"] == channel_id and c["kind"] == "counter"),None)
        if channel is None:
            raise ValueError("找不到已配置的计数通道")
        pair = next(p for p in self.typed_modules if p[1]["id"] == channel["module_id"])
        pair[2].request(channel["channel"]-1,value)

    def counter_status(self):
        self._check_owner()
        result = {}
        for slave,module,codec in getattr(self,"typed_modules",[]):
            if module["kind"] == "counter" and codec:
                for index,status in codec.results.items():
                    result[f"{module['id']}:CNT{index+1}"] = dict(status)
        return result

    def cancel_counters(self, reason):
        self._check_owner()
        for slave,module,codec in getattr(self,"typed_modules",[]):
            if module["kind"] == "counter" and codec:
                codec.cancel(reason)

    def state_poll_start(self):
        self.management.start("state")

    def state_poll_step(self, deadline_ns, expected_budget_ns=None):
        return self.management.step("state", deadline_ns, expected_budget_ns)

    def diagnostic_poll_start(self):
        self.management.start("diagnostic")

    def diagnostic_poll_step(self, deadline_ns, expected_budget_ns=None, *, maintenance=False):
        return self.management.step("diagnostic", deadline_ns, expected_budget_ns, maintenance=maintenance)

    def diagnostic_cached(self):
        return self.management.diagnostic_cached()

    def diagnostic_snapshot(self):
        """一次性同步采集，用于独立诊断；PDO 调度使用单项接口。"""
        self.diagnostic_poll_start()
        while self.diagnostic_poll_step(None) is not None:
            pass
        return self.diagnostic_cached()

    def parameter_poll_start(self):
        self.management.start("parameter")

    def parameter_poll_step(self, deadline_ns=None, expected_budget_ns=None, *, maintenance=False):
        return self.management.step("parameter", deadline_ns, expected_budget_ns, maintenance=maintenance)

    def exchange(self, values):
        self._check_owner()
        self.last_send_ns = self.last_receive_ns = self.last_wkc = None
        self.last_zero_ack = False
        if len(values) != len(self.channels["ao"]):
            raise ValueError("输出通道数量不匹配")
        for i, (slave, mapping) in enumerate(self.ao_modules):
            slave.output = mapping.encode(values[i*4:i*4+4])
        for slave,module,codec in getattr(self,"typed_modules",[]):
            if module["kind"] == "counter":
                slave.output = codec.output()
        self.last_send_ns = time.perf_counter_ns()
        self.master.send_processdata()
        try:
            self.last_wkc = self.master.receive_processdata((getattr(self, "configuration", None) or {}).get("hardware", {}).get("receive_timeout_us", 2000))
        finally:
            self.last_receive_ns = time.perf_counter_ns()
        self.last_zero_ack = self.last_wkc == self.expected and all(v == z for v, z in zip(values, self.zero_values))
        return self.last_wkc

    def check_op(self):
        self._check_owner()
        self.devices = self.refresh_devices() if getattr(self,"topology",None) else identities(self.master)
        return all(s.state == OP and s.al_status == 0 for s in self.master.slaves)

    def read(self):
        self._check_owner()
        raw, flags = [], []
        for slave, mapping in self.ai_modules:
            r, f = mapping.decode(slave.input)
            raw.extend(r)
            flags.extend(f)
        self.read_typed()
        return raw, flags

    def close(self, safe=True):
        self._check_owner()
        zero_ack = False
        self.cancel_counters("连接关闭，计数预置已撤销")
        try:
            if not self.opened:
                return False
            if self.output_ready and safe:
                zero_wkc = self.exchange(self.zero_values)
                zero_ack = self.check_op() and zero_wkc == self.expected
        finally:
            try:
                if self.opened:
                    try:
                        if self.devices:
                            self.master.state = INIT
                            self.master.write_state()
                    finally:
                        self.master.close()
                        self.opened = False
            finally:
                self.bus_lock.close()
        return zero_ack
