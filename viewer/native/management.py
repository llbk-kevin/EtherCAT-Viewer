"""按连接代次解码原生管理事件。输入只有已核对的配置、设备描述和 IPC 数据。"""

from copy import deepcopy
from threading import Lock
from types import SimpleNamespace

from ..contracts.protocol import ContractError, identifier, integer
from ..hardware_management import Access, COUNTERS, ESC_BLOCKS, FieldRead, ManagementReads


_PENDING = {"partial", "deferred", "needs_maintenance", "unavailable"}


def _parts(job, values):
    """FPRD 保留字节顺序，SDO 在对应字段的位宽上执行有符号转换。"""
    if not isinstance(values, list) or len(values) != len(job.accesses):
        raise ValueError("设备回读的分项数与字段定义不符")
    parts = []
    for access, raw in zip(job.accesses, values):
        if access.sub is None:
            if not isinstance(raw, list) or len(raw) != access.size:
                raise ValueError("ESC 寄存器回读长度不符")
            parts.append([integer(byte, 0, 255) for byte in raw])
        else:
            modulus = 1 << (8 * access.size)
            number = integer(raw, 0, modulus - 1)
            if access.signed and number >= modulus // 2:
                number -= modulus
            parts.append(number)
    return parts


def _al_state(data):
    state = data[0] | data[1] << 8
    if (state & 15) not in (1, 2, 3, 4, 8):
        raise ValueError("从站没有返回可识别的 AL 状态")
    code = data[4] | data[5] << 8
    return dict(al_state=state, al_status=code, op=(state & 31) == 8 and code == 0)


class NativeManagementCache:
    """每次原生连接建立后新建，description 可传 Hardware.describe 或该代已连接的 status。"""

    def __init__(self, bus_config, description, *, run_id, connection_epoch):
        self._lock = Lock()
        self.scope = (identifier(run_id), identifier(bus_config["id"]), identifier(connection_epoch))
        for key, expected in zip(("run_id", "bus_id", "connection_epoch"), self.scope):
            if key in description and description[key] != expected:
                raise ContractError("management_description_scope_mismatch")
        modules = sorted(bus_config["topology"]["modules"], key=lambda row: row["position"])
        devices = sorted(deepcopy(description["devices"]), key=lambda row: row["position"])
        if len(modules) != len(devices) or any(
            m["id"] != d["module_id"] or m["position"] != p or d["position"] != p
            for p, (m, d) in enumerate(zip(modules, devices), 1)
        ):
            raise ContractError("management_description_topology_mismatch")
        self._devices = devices
        values = deepcopy(description.get("parameter_values", description.get("parameter_readback", {}).get("values", {})))
        details = deepcopy(description["hardware_details"])
        for detail in details:
            if detail["kind"] in ("ai", "ao"):
                detail.update(sync_error=None, sync_counters=None)
        ids = [m["id"] for m in modules]
        # P1 的任务目录使用位置及稳定 ID，解码器只需要这些元数据，没有网卡或驱动对象。
        state = SimpleNamespace(
            master=SimpleNamespace(slaves=ids), module_id=str, hardware_details=details,
            parameter_values=values, parameter_modes={m["id"]: values.get(m["id"]+"/sync")
                                                      for m in modules if m["kind"] in ("ai", "ao")},
            ai_modules=[(m["id"], None) for m in modules if m["kind"] == "ai"],
            ao_modules=[(m["id"], None) for m in modules if m["kind"] == "ao"],
            typed_modules=[(m["id"], m, None) for m in modules if m["kind"] in ("counter", "temperature")],
        )
        self._decoder = ManagementReads(state)
        self._decoder.rows = [dict(position=d["position"], name=d["name"], al_state=None, al_status=None,
                                   counter_changes={}, fields={}, **dict.fromkeys(ESC_BLOCKS)) for d in devices]
        self._jobs = {("parameter", job.path): job for job in self._decoder.parameter_jobs()}
        for job in self._decoder.diagnostic_jobs():
            self._jobs[("state" if job.name == "al" else "diagnostic", job.path)] = job
        # 原生引擎还逐片回读 AO 的 SM2 控制、状态和激活寄存器，供看门狗确认。
        for module in modules:
            if module["kind"] == "ao":
                pos = module["position"]
                path = f"{pos}/sm2_control"
                self._jobs["diagnostic", path] = FieldRead(pos, path, "sm2_control", (Access(0x0814, 3),))
        self._versions = {}
        self._substitute_ns = {}
        self._latest = {}
        self._success = {("parameter", path): (None, value) for path, value in values.items()
                         if ("parameter", path) in self._jobs}
        self._parameter_fields = {}
        self._parameter_time = self._parameter_duration = None
        self.update_config(bus_config)

    def update_config(self, config):
        """在管理服务确认原生 runtime_config 成功后更新本代软件参数。"""
        with self._lock:
            state = self._decoder.bus
            previous = getattr(state, "configuration", None)
            if config["id"] != self.scope[1] or (previous is not None and previous["topology"] != config["topology"]):
                raise ContractError("management_config_topology_mismatch")
            software_values = {}
            for section, names in (("hardware", ("period_ms", "receive_timeout_us")),
                                   ("faults", ("consecutive", "duration_ms", "auto_reconnect", "web_wait_ms"))):
                for name in names:
                    software_values[f"{section}/{name}"] = config[section][name]
            state.configuration = deepcopy(config)
            state.parameter_values.update(software_values)
            self._snapshot = None

    def apply_substitute_reads(self, reads):
        """合并主站写入后实际成功的成对回读，禁止老状态或补发事件回退较新的观察。"""
        changed = []
        with self._lock:
            for ident, proof in reads.items():
                path = "faults/policies/bus/" + ident
                key = ("parameter", path)
                job = self._jobs.get(key)
                if job is None or job.name != "policy" or not isinstance(proof, dict):
                    raise ContractError("invalid_substitute_channel")
                stamp = integer(proof.get("time_ns"), 1)
                previous = self._parameter_fields.get(path, {})
                if stamp <= max(self._substitute_ns.get(path, 0), previous.get("polling", previous).get("time_ns", 0)):
                    continue
                # 仅 :05=0 的替代值在人工锁零时切换。原生端同时检查 :05 和 :13。
                value = self._decode("parameter", job, [0, integer(proof.get("raw"), 0, 65535)])
                row = dict(category="parameter", field="policy", path=path, position=job.position,
                           status="ok", value=value, time_ns=stamp, last_success_ns=stamp, last_success_value=value,
                           freshness="fresh", source="interlock", error=None)
                self._substitute_ns[path] = stamp
                self._success[key] = (stamp, value)
                self._parameter_fields[path] = row
                self._decoder.bus.parameter_values[path] = value
                self._snapshot = None
                changed.append(row)
        return changed

    def _decode(self, kind, job, values):
        parts = _parts(job, values)
        if kind == "parameter":
            return self._decoder.parameter_value(job.name, job.path, parts)
        if job.name == "al":
            _al_state(parts[0])
        return parts[0]

    def apply_event(self, event):
        """返回旧接口的单字段结果。跨代、其他事件和同字段的迟到/重复事件返回 None。"""
        with self._lock:
            return self._apply_event(event)

    def _apply_event(self, event):
        if event.get("name") != "management" or tuple(event.get(k) for k in
                ("run_id", "bus_id", "connection_epoch")) != self.scope:
            return None
        if type(event.get("event_version")) is not int or event["event_version"] != 1:
            raise ContractError("unsupported_management_event_version")
        seq = integer(event["event_seq"], 1)
        raw = event["details"]
        kind, path = raw["category"], raw["path"]
        key = (kind, path)
        job = self._jobs.get(key)
        if job is None:
            raise ContractError("unknown_management_path")
        if seq <= self._versions.get(key, 0):
            return None
        part = integer(raw["part_index"], 0, len(job.accesses)-1)
        access = job.accesses[part]
        if type(raw["signed"]) is not bool or type(raw["maintenance_pending"]) is not bool:
            raise ContractError("invalid_management_flags")
        signature = (integer(raw["position"], 1), raw["field"], integer(raw["part_count"], 1),
                     integer(raw["address"], 0, 65535), None if raw["sub"] is None else integer(raw["sub"], 0, 255),
                     integer(raw["size"], 1), raw["signed"])
        if signature != (job.position, job.name, len(job.accesses), access.address, access.sub, access.size, access.signed):
            raise ContractError("management_field_layout_mismatch")
        status = raw["status"]
        if status not in _PENDING | {"ok", "error"}:
            raise ContractError("invalid_management_read_status")
        if status == "ok" and raw.get("error") is not None:
            raise ContractError("management_read_status_mismatch")
        if (status == "ok" and part != len(job.accesses)-1) or (status == "partial" and part == len(job.accesses)-1):
            raise ContractError("management_part_status_mismatch")
        result = dict(deepcopy(raw), event_seq=seq, run_id=self.scope[0], bus_id=self.scope[1],
                      connection_epoch=self.scope[2], cycle_seq=event.get("cycle_seq"),
                      occurred_ns=event.get("occurred_ns"), value=None, op=None)
        result.setdefault("error", None)
        result.setdefault("duration_ms", None)
        if status == "error" and not result.get("error"):
            result["error"] = "设备管理读取失败"
        sampled = integer(result["time_ns"])
        if kind == "parameter" and sampled <= self._substitute_ns.get(path, -1):
            return None
        for stamp in ("queued_ns", "device_ns"):
            if result.get(stamp) is not None:
                integer(result[stamp])
        native_success = result.get("last_success_ns")
        if native_success is not None:
            integer(native_success)
        prev_ns, prev_value = self._success.get(key, (None, None))
        if status != "ok" and native_success is not None and (prev_ns is None or native_success > prev_ns):
            # IPC 丢过该字段的完成事件时，用原生端提供的上一组完整原始读数恢复证据。
            try:
                previous = self._decode(kind, job, raw["last_success_values"])
            except (TypeError, ValueError, KeyError) as exc:
                result["last_success_error"] = str(exc)
            else:
                prev_ns, prev_value = native_success, previous
                self._success[key] = prev_ns, prev_value
        if status == "ok":
            try:
                value = self._decode(kind, job, raw["values"])
            except (TypeError, ValueError, KeyError) as exc:
                status = "error"
                result["error"] = str(exc)
            else:
                result["value"] = value
                self._success[key] = native_success if native_success is not None else sampled, value
                if job.name == "al":
                    result.update(_al_state(value))
        last_ns, last_value = self._success.get(key, (None, None))
        result.update(status=status, last_success_ns=last_ns, last_success_value=last_value,
                      freshness="fresh" if status == "ok" else "stale" if last_value is not None else "unknown")
        if kind == "parameter":
            if last_value is not None:
                self._decoder.bus.parameter_values[path] = last_value
            if status in _PENDING:
                self._parameter_fields[path] = dict(path=path, status=status, value=None, freshness="expired",
                                                    last_success_ns=last_ns, last_success_value=last_value, polling=result)
            else:
                self._parameter_fields[path] = result
            if status in ("ok", "error") and (self._parameter_time is None or sampled >= self._parameter_time):
                self._parameter_time, self._parameter_duration = sampled, result.get("duration_ms")
        else:
            self._diagnostic_result(job, result, prev_ns, prev_value)
            if kind == "state":
                device = self._devices[job.position-1].copy()
                device.update(state_read_status=status, state_freshness=result["freshness"], state_last_success_ns=last_ns)
                if status in ("ok", "error"):
                    device.update(state=f"0x{result['al_state']:02X}" if status == "ok" else None,
                                  al_status=f"0x{result['al_status']:04X}" if status == "ok" else None)
                self._devices[job.position-1] = device
        self._versions[key] = seq
        if seq > self._latest.get(kind, {}).get("event_seq", 0):
            self._latest[kind] = result
        self._snapshot = None
        return result

    def _diagnostic_result(self, job, result, prev_ns, prev_value):
        decoder = self._decoder
        # P1 每轮新建快照；原生端独立轮询字段，失败时只撤销本字段的当前解码。
        index = job.position - 1
        decoder.update_diagnostic(job, dict(result, device_ns=result.get("device_ns") or 0), prev_ns, prev_value)
        row = decoder.rows[index]
        row["fields"][job.name] = result
        if job.name == "sm2_control":
            row["sm2_control"] = result["value"]
        if result["status"] != "ok" and job.name in COUNTERS:
            row["counter_changes"] = {k: v for k, v in row["counter_changes"].items() if k != job.name}
            if job.name == "watchdog":
                row.pop("process_data_watchdog_status", None)

    def _build_snapshot(self):
        rows = list(self._decoder.rows)
        fields = [r for row in rows for r in row["fields"].values()]
        expected = sum(kind != "parameter" for kind, _ in self._jobs)
        diagnostic = dict(
            collection_mode="latest_per_field", slaves=rows,
            started_ns=min((r["queued_ns"] if r.get("queued_ns") is not None else r["time_ns"] for r in fields), default=None),
            time_ns=max((r["time_ns"] for r in fields), default=None),
            device_ns=sum(r.get("device_ns") or 0 for r in fields),
            unknown_device_durations=sum(r.get("device_ns") is None for r in fields),
            pending=expected-len(fields)+sum(r["status"] == "deferred" and not r["maintenance_pending"] for r in fields),
            needs_maintenance=sum(bool(r["maintenance_pending"]) for r in fields),
        )
        diagnostic["duration_ms"] = diagnostic["device_ns"]/1e6
        return dict(devices=self._devices.copy(), hardware_details=self._decoder.bus.hardware_details.copy(),
                    management_status=self._latest.copy(), diagnostic=diagnostic,
                    parameter_readback=dict(values=self._decoder.bus.parameter_values.copy(),
                                            fields=self._parameter_fields.copy(),
                                            time_ns=self._parameter_time, last_duration_ms=self._parameter_duration))

    def snapshot(self, *, connected=True):
        """只读视图，可交给状态发布者。后续事件不会改写已经发出的快照。"""
        with self._lock:
            if self._snapshot is None:
                self._snapshot = self._build_snapshot()
            return dict(self._snapshot, parameter_readback=dict(self._snapshot["parameter_readback"], connected=connected))
