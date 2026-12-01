"""由 PDO 所在线程分步执行只读管理访问。所有时刻使用 perf_counter_ns。"""

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
import time

from .calibration import calibrated, drive_voltage
from .pdo import raw_voltage, read_int, volts


FPRD_TIMEOUT_US = 500
SDO_RESPONSE_US = 2000
# PySOEM 1.1.13 sdist: ethercatcoe.c/ecx_SDOread -> ecx_mbxsend(EC_TIMEOUTTXM)
# 再进入应答等待。此值仅用于准入，内部报文重试与 Windows 调度仍可超时。
SDO_RESERVE_NS = (20000 + SDO_RESPONSE_US) * 1000

# Beckhoff ESC Register Description v3.3, §§ 2.1, 2.9, 2.10:
# https://download.beckhoff.com/download/Document/io/ethercat-development-products/ethercat_esc_datasheet_sec2_registers_v3.3.pdf
ESC_BLOCKS = {
    "al": (0x0130, 6),
    "esc": (0x0000, 8),
    "link": (0x0110, 2),
    "errors": (0x0300, 14),
    "lost_link": (0x0310, 4),
    "watchdog": (0x0440, 4),
}
COUNTERS = {
    "errors": [
        *((port * 2 + i, name, port) for port in range(4)
          for i, name in enumerate(("invalid_frame", "rx_error"))),
        *((8 + port, "forwarded_rx_error", port) for port in range(4)),
        (12, "processing_unit_error", None), (13, "pdi0_error", None),
    ],
    "lost_link": [(port, "lost_link", port) for port in range(4)],
    "watchdog": [(2, "process_data_watchdog", None), (3, "pdi0_watchdog", None)],
}
SYNC_DIAGNOSTICS = {
    "sync_error": (0x20, 1), "missed_events": (0x0B, 2),
    "cycle_exceeded": (0x0C, 2), "short_shift": (0x0D, 2),
}


def counter_availability(esc, name, port):
    if not esc or esc[0] not in (0x02, 0x04, 0x05, 0x11, 0x12):
        return "unknown"
    if esc[0] == 0x02:
        return "unsupported" if name in (
            "forwarded_rx_error", "processing_unit_error", "pdi0_error",
            "process_data_watchdog", "pdi0_watchdog",
        ) else "unknown"
    if port is not None:
        port_type = (esc[7] >> (2 * port)) & 3
        if port_type < 2:
            return ("unsupported", "unconfigured")[port_type]
    if esc[0] == 0x12 and name in ("processing_unit_error", "pdi0_error"):
        return "unsupported"
    if esc[0] in (0x04, 0x05) and name in ("process_data_watchdog", "pdi0_watchdog"):
        return "unknown"  # IP 核的看门狗计数器可选，读取到零不足以确认已实现。
    return "supported"


def decode_counters(block, data, previous, sampled_ns, previous_ns, esc):
    counters = []
    for offset, name, port in COUNTERS[block]:
        support = counter_availability(esc, name, port)
        value = data[offset] if support == "supported" else None
        old = previous[offset] if previous is not None and value is not None else None
        delta = None
        reset_suspected = old is not None and value < old
        if value is None:
            state = support
        elif value == 255:
            state = "saturated"
        elif old is None:
            state = "baseline"
        elif reset_suspected:
            state = "decreased"
        else:
            delta = value - old
            state = "increased" if delta else "unchanged"
        counters.append(dict(
            name=name, port=port, register=ESC_BLOCKS[block][0] + offset,
            availability=support, raw=data[offset], value=value, previous=old,
            time_ns=sampled_ns, previous_ns=previous_ns, state=state, delta=delta,
            saturated=value == 255 if value is not None else None,
            minimum_delta=255-old if value == 255 and old is not None else None,
            reset_suspected=reset_suspected if old is not None else None,
        ))
    return counters


@dataclass(frozen=True)
class Access:
    address: int
    size: int
    sub: int | None = None  # None 为 FPRD，其余为 CoE SDO subindex。
    signed: bool = False


@dataclass
class FieldRead:
    position: int
    path: str
    name: str
    accesses: tuple[Access, ...]
    values: list = field(default_factory=list)
    queued_ns: int = 0


class ReadQueue:
    def __init__(self):
        self.online = deque()
        self.maintenance = {}
        self.success = {}

    def start(self, jobs):
        now = time.perf_counter_ns()
        for job in jobs:
            if job.path not in self.maintenance:
                job.queued_ns = now
                self.online.append(job)


class ManagementReads:
    def __init__(self, bus):
        self.bus = bus
        self.queues = {kind: ReadQueue() for kind in ("parameter", "diagnostic", "state")}
        self.rows = []
        self.reachable = {}
        self.diagnostic_start_ns = self.diagnostic_update_ns = None
        self.diagnostic_device_ns = 0

    def start(self, kind):
        self.bus._check_owner()
        queue = self.queues[kind]
        if queue.online:
            return
        if kind == "parameter":
            queue.start(self.parameter_jobs())
        elif kind == "state":
            queue.start(FieldRead(p, f"{p}/al", "al", (Access(*ESC_BLOCKS["al"]),))
                        for p in range(1, len(self.bus.master.slaves) + 1))
        else:
            self.diagnostic_start_ns = time.perf_counter_ns()
            self.diagnostic_update_ns = None
            self.diagnostic_device_ns = 0
            self.rows = [
                dict(position=p, name=slave.name, al_state=None, al_status=None,
                     counter_changes={}, fields={}, **dict.fromkeys(ESC_BLOCKS))
                for p, slave in enumerate(self.bus.master.slaves, 1)
            ]
            self.bus.hardware_details = [
                dict(d, sync_error=None, sync_counters=None) if d["kind"] in ("ai", "ao") else d
                for d in getattr(self.bus, "hardware_details", ())
            ]
            queue.start(self.diagnostic_jobs())
            for path, (last_ns, last_value) in queue.success.items():
                position, name = path.split("/")
                self.rows[int(position)-1]["fields"][name] = dict(
                    status="pending", freshness="stale", last_success_ns=last_ns, last_success_value=last_value)
            for job in queue.maintenance.values():
                last_ns, last_value = queue.success.get(job.path, (None, None))
                self.rows[job.position-1]["fields"][job.name] = dict(
                    status="needs_maintenance", freshness="stale" if last_ns else "unknown",
                    last_success_ns=last_ns, last_success_value=last_value,
                )

    def diagnostic_jobs(self):
        details = {d["position"]: d for d in getattr(self.bus, "hardware_details", ())}
        for position in range(1, len(self.rows) + 1):
            for name, (address, size) in ESC_BLOCKS.items():
                yield FieldRead(position, f"{position}/{name}", name, (Access(address, size),))
            kind = details.get(position, {}).get("kind")
            if kind in ("ai", "ao"):
                index = 0x1C33 if kind == "ai" else 0x1C32
                for name, (sub, size) in SYNC_DIAGNOSTICS.items():
                    yield FieldRead(position, f"{position}/{name}", name, (Access(index, size, sub),))

    def parameter_jobs(self):
        bus = self.bus
        for kind, modules in (("ai", bus.ai_modules), ("ao", bus.ao_modules)):
            for slave, _ in modules:
                position = bus.master.slaves.index(slave) + 1
                ident = bus.module_id(slave)
                bus.parameter_modes.setdefault(ident, None)
                sync_index = 0x1C33 if kind == "ai" else 0x1C32
                yield FieldRead(position, f"{ident}/sync", "sync", (Access(sync_index, 2, 1),))
                if kind == "ai":
                    yield FieldRead(position, f"modules/{ident}/filter", "ai_filter",
                                    (Access(0x8000, 1, 6), Access(0x8000, 2, 0x15)))
                else:
                    yield FieldRead(position, f"modules/{ident}/watchdog_ms", "watchdog_ms",
                                    (Access(0x0400, 2), Access(0x0420, 2)))
                    for i in range(4):
                        index = 0x8000 + 16*i
                        yield FieldRead(position, f"faults/policies/bus/{ident}:AO{i+1}", "policy",
                                        (Access(index, 1, 5), Access(index, 2, 0x13, signed=True)))
        for slave, module, _ in getattr(bus, "typed_modules", []):
            prefix = f"modules/{module['id']}/"
            position = bus.master.slaves.index(slave) + 1
            if module["kind"] == "counter":
                fields = [("counter_modes", (Access(0x8000, 1, 3), Access(0x8010, 1, 3)))]
            else:
                fields = [
                    ("sensor_types", (Access(0x8000, 2, 0x19), Access(0x8010, 2, 0x19))),
                    ("wire_modes", (Access(0x8000, 2, 0x1A), Access(0x8010, 2, 0x1A))),
                    ("filter", (Access(0x8000, 2, 0x15),)),
                ]
            for name, accesses in fields:
                yield FieldRead(position, prefix + name, name, accesses)

    def read_access(self, position, access):
        master = self.bus.master
        slave = master.slaves[position - 1]
        if access.sub is None:
            data = slave._fprd(access.address, access.size, FPRD_TIMEOUT_US)
            if len(data) != access.size:
                raise ValueError("ESC 寄存器回读长度不符")
            return list(data)
        previous = getattr(master, "sdo_read_timeout", 700000)
        master.sdo_read_timeout = SDO_RESPONSE_US
        try:
            return read_int(slave, access.address, access.sub, access.size, access.signed)
        finally:
            master.sdo_read_timeout = previous

    def remember_parameter(self, path, value):
        value = deepcopy(value)
        self.bus.parameter_values[path] = value
        self.queues["parameter"].success[path] = time.perf_counter_ns(), value

    def configured_parameter(self, name, path, values):
        """用配置阶段已取得的回读建立初值，避免在 OP 再读一次阻塞邮箱。"""
        try:
            value = self.parameter_value(name, path, values)
        except ValueError:
            # 未识别的现有设备模式保留原始 hardware_details，不能当作成功解码。
            return
        self.remember_parameter(path, value)

    def parameter_value(self, name, path, values):
        if name == "sync":
            raw = values[0]
            if raw not in (0, 1, 2, 3):
                raise ValueError(f"未识别的同步模式 {raw}")
            value = ("freerun", "sm", "dc", "dc")[raw]
            ident = path.rsplit("/", 1)[0]
            self.bus.parameter_modes[ident] = value
            for i, detail in enumerate(self.bus.hardware_details):
                if detail.get("id") == ident:
                    self.replace_detail(i, sync_mode=raw)
                    break
            modes = tuple(self.bus.parameter_modes.values())
            if None not in modes:
                self.bus.parameter_values["hardware/sync"] = modes[0] if len(set(modes)) == 1 else "mixed"
            return value
        if name == "ai_filter":
            enabled, code = values
            if not enabled:
                return "off"
            if code not in range(10):
                raise ValueError(f"未识别的滤波模式 {code}")
            return ("fir50", "fir60")[code] if code < 2 else f"iir{code-1}"
        if name == "watchdog_ms":
            divider, ticks = (int.from_bytes(bytes(v), "little") for v in values)
            return round((divider + 2) * 40 * ticks / 1_000_000)
        if name == "policy":
            channel = path.rsplit("/", 1)[1]
            settings = self.bus.configuration or {}
            profile = settings.get("channels", {}).get(channel, {})
            action, raw = values
            if action not in (0, 2):
                raise ValueError("未知硬件看门狗模式")
            if action == 2 or raw == raw_voltage(drive_voltage(0, profile)):
                return dict(action="hold" if action == 2 else "zero", voltage=0)
            configured = settings.get("faults", {}).get("policies", {}).get("bus", {}).get(channel, {})
            if configured.get("action") == "value" and raw == raw_voltage(drive_voltage(configured["voltage"], profile)):
                return dict(action="value", voltage=configured["voltage"])
            return dict(action="value", voltage=calibrated(volts(raw), profile))
        if name == "counter_modes":
            return ["counter" if v else "encoder" for v in values]
        return values if len(values) > 1 else values[0]

    def replace_detail(self, index, **changes):
        details = self.bus.hardware_details.copy()
        details[index] = dict(details[index], **changes)
        self.bus.hardware_details = details

    def step(self, kind, deadline_ns, expected_budget_ns=None, *, maintenance=False):
        self.bus._check_owner()
        queue = self.queues[kind]
        if maintenance:
            job = next(iter(queue.maintenance.values()), None)
        else:
            job = queue.online[0] if queue.online else None
        if job is None:
            return None
        if maintenance and not (self.bus.opened and self.bus.output_ready and getattr(self.bus, "last_zero_ack", False)):
            raise ValueError("维护读取需要先取得当前校准零值的通信回执")
        access = job.accesses[len(job.values)]
        sdo = access.sub is not None
        reserve = max(expected_budget_ns or 0, SDO_RESERVE_NS if sdo else FPRD_TIMEOUT_US * 1000)
        started = time.perf_counter_ns()
        synchronous = deadline_ns is None
        if deadline_ns is None:
            # 兼容独立同步调用。PDO 所在线程总是传入下一周期的绝对截止时刻。
            deadline_ns = started + reserve
        prev_ns, prev_value = queue.success.get(job.path, (None, None))
        result = dict(path=job.path, field=job.name, position=job.position, op=None, value=None,
                      address=access.address, sub=access.sub, size=access.size,
                      queued_ns=job.queued_ns, deadline_ns=deadline_ns, expected_budget_ns=reserve,
                      wait_ns=started-job.queued_ns, device_ns=0, error=None,
                      last_success_ns=prev_ns, last_success_value=prev_value)
        status = "deferred"
        if kind == "diagnostic" and job.name != "al" and not self.reachable.get(job.position):
            status = "unavailable"
        elif not synchronous and deadline_ns - time.perf_counter_ns() < reserve:
            if sdo and not maintenance:
                status = "needs_maintenance"
                job.values.clear()  # 维护时重新读取整个复合字段。
                queue.maintenance[job.path] = job
        else:
            try:
                before_io = time.perf_counter_ns()
                result["access_started_ns"] = before_io
                result["wait_ns"] = before_io - job.queued_ns
                try:
                    data = self.read_access(job.position, access)
                finally:
                    result["device_ns"] = time.perf_counter_ns() - before_io
                job.values.append(data)
                status = "partial"
                if len(job.values) == len(job.accesses):
                    value = self.parameter_value(job.name, job.path, job.values) if kind == "parameter" else data
                    if job.name == "al":
                        state = int.from_bytes(bytes(value[:2]), "little")
                        if (state & 15) not in (1, 2, 3, 4, 8):
                            raise ValueError("从站没有返回可识别的 AL 状态")
                        code = int.from_bytes(bytes(value[4:]), "little")
                        result.update(al_state=state, al_status=code, op=(state & 31) == 8 and code == 0)
                    result["value"] = value
                    status = "ok"
            except Exception as exc:
                status = "error"
                result["error"] = f"{type(exc).__name__}：{str(exc) or '设备未返回有效数据'}"
        finished = time.perf_counter_ns()
        if status == "ok":
            queue.success[job.path] = finished, result["value"]
            result.update(last_success_ns=finished, last_success_value=result["value"])
        if status not in ("deferred", "partial"):
            if maintenance:
                del queue.maintenance[job.path]
            else:
                queue.online.popleft()
        result.update(status=status, time_ns=finished, duration_ms=(finished-started)/1e6,
                      total_ns=finished-job.queued_ns, deadline_missed=finished > deadline_ns,
                      maintenance_pending=job.path in queue.maintenance,
                      freshness="fresh" if status == "ok" else "stale" if prev_ns is not None else "unknown")
        if status == "partial":
            job.queued_ns = finished
        if kind == "diagnostic":
            self.update_diagnostic(job, result, prev_ns, prev_value)
        elif kind == "state":
            devices = self.bus.devices.copy()
            device = devices[job.position - 1].copy()
            device.update(state_read_status=status, state_freshness=result["freshness"],
                          state_last_success_ns=result["last_success_ns"])
            if status in ("ok", "error"):
                device.update(state=f"0x{result['al_state']:02X}" if status == "ok" else None,
                              al_status=f"0x{result['al_status']:04X}" if status == "ok" else None)
            devices[job.position - 1] = device
            self.bus.devices = devices
            if getattr(self.bus, "topology", None):
                self.bus.topology["devices"] = devices
        elif status == "ok":
            self.bus.parameter_values[job.path] = result["value"]
        return result

    def update_diagnostic(self, job, result, prev_ns, prev_value):
        # 已交给故障事件或 IPC 发布者的快照须保持原采样时刻的内容。
        row = self.rows[job.position - 1].copy()
        self.rows[job.position - 1] = row
        name = job.name
        self.diagnostic_update_ns = result["time_ns"]
        self.diagnostic_device_ns += result["device_ns"]
        row["fields"] = {**row["fields"], name: result}
        data = result["value"]
        if name in ESC_BLOCKS:
            row[name] = data
        if name == "al":
            row.update(al_state=result.get("al_state"), al_status=result.get("al_status"))
            if result["status"] in ("ok", "error"):
                self.reachable[job.position] = result["status"] == "ok"
        elif name in COUNTERS and data is not None:
            counters = decode_counters(name, data, prev_value, result["time_ns"], prev_ns, row["esc"])
            row["counter_changes"] = {**row["counter_changes"], name: counters}
            if name == "watchdog":
                row["process_data_watchdog_status"] = "active_or_disabled" if data[0] & 1 else "expired"
        elif name in SYNC_DIAGNOSTICS:
            index = next(i for i, d in enumerate(self.bus.hardware_details) if d["position"] == job.position)
            if name == "sync_error":
                self.replace_detail(index, sync_error=bool(data) if data is not None else None)
            else:
                counters = self.bus.hardware_details[index]["sync_counters"] or {}
                self.replace_detail(index, sync_counters={**counters, name: data})

    def diagnostic_cached(self):
        """只读快照。返回后产生的管理任务不会改变该快照的行。"""
        queue = self.queues["diagnostic"]
        return dict(time_ns=self.diagnostic_update_ns, started_ns=self.diagnostic_start_ns,
                    duration_ms=self.diagnostic_device_ns/1e6, device_ns=self.diagnostic_device_ns,
                    slaves=list(self.rows),
                    pending=len(queue.online), needs_maintenance=len(queue.maintenance))
