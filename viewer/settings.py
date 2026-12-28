"""源码和单文件共用的版本化配置，修订号防止页面互相覆盖。"""
from copy import deepcopy
from contextlib import contextmanager
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from types import MappingProxyType
from uuid import uuid4
from .calibration import channel_name, drive_voltage, validate_profile
from .generator import validated_period
from .bridge.config import empty_config, validate_config


def settings_path():
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()/"AppData/Local")/"EtherCAT-Viewer"/"settings.json"


GLOBAL_STARTUP = {"open_browser": True, "minimized": False, "login": False}
MODULE_DEFAULTS = {
    "EL3104": {"filter": "current"},
    "EL4134": {"watchdog_ms": 600},
    "EL5152": {"counter_modes": ["encoder", "encoder"]},
    "EL3202": {"sensor_types": [0, 0], "wire_modes": [0, 0], "filter": 0},
}


def module_models(configuration):
    return {m["id"]: m.get("model", m.get("name", "")) for m in configuration.get("topology", {}).get("modules", [])}


def module_settings(configuration, slave_position, model):
    for module in configuration.get("topology", {}).get("modules", []):
        if (module.get("slave_position", module.get("position")) == slave_position
                and module.get("model", module.get("name")) == model):
            return configuration.get("modules", {}).get(module["id"], {})
    return {}


def validate_pair(value, choices, label):
    if not isinstance(value, list) or len(value) != 2 or any(v not in choices or isinstance(v, bool) for v in value):
        raise ValueError(label+"必须包含两路受支持的设置")
    if all(isinstance(choice, int) for choice in choices) and any(type(v) is not int for v in value):
        raise ValueError(label+"必须使用整数选项")


def bus_defaults(bus_id=None, name="总线 1"):
    return dict(version=4, revision=0, id=bus_id or uuid4().hex, name=name,
                hardware=dict(interface="", period_ms=10, sync="current", receive_timeout_us=2000),
                faults=dict(consecutive=10, duration_ms=500, auto_reconnect=True, web_wait_ms=5000,
                            policies={"bus": {}, "web": {}, "tcp": {}}),
                startup=dict(auto_connect=False, **GLOBAL_STARTUP),
                topology=dict(channels={"ai": [], "ao": [], "typed": []}, fingerprint="", devices=[],
                              stations=[], modules=[], confirmed=False, issues=[]),
                modules={}, channels={}, bridge=empty_config())


def stored_bus(bus):
    result = deepcopy(bus)
    result.pop("version", None)
    result.pop("revision", None)
    result["startup"] = {"auto_connect": bus["startup"]["auto_connect"]}
    return result


def defaults():
    return dict(version=4, revision=0, startup=dict(GLOBAL_STARTUP), buses=[stored_bus(bus_defaults())])


def integer(value, low, high, label):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}必须为 {low}–{high} 的整数")
    return value


def object_value(value, label):
    if not isinstance(value, dict):
        raise ValueError(label+"必须为对象")
    return value


def validate_bus(data):
    object_value(data, "总线配置")
    if data.get("version", 4) != 4:
        raise ValueError("总线配置版本必须为 4")
    ident = data.get("id")
    if (not isinstance(ident, str) or not ident or len(ident) > 64 or
            ident in {"__proto__", "constructor", "prototype", ".", ".."} or
            any(c in '<>:"/\\|?*' or ord(c) < 32 for c in ident)):
        raise ValueError("总线 ID 无效")
    out = bus_defaults(ident, str(data.get("name", "总线"))[:100])
    for section in ("hardware", "faults", "startup", "topology"):
        out[section].update(deepcopy(object_value(data.get(section, {}), section)))
    h, f = out["hardware"], out["faults"]
    if set(h) - {"interface", "period_ms", "sync", "receive_timeout_us"}:
        raise ValueError("硬件配置包含不支持的字段，滤波和看门狗按模块保存")
    if set(out["startup"]) - {"auto_connect", *GLOBAL_STARTUP}:
        raise ValueError("启动配置包含不支持的字段")
    if not isinstance(h["interface"], str):
        raise ValueError("网卡接口必须为文本")
    validated_period(h["period_ms"])
    if h["sync"] not in ("current", "freerun", "sm", "dc"):
        raise ValueError("同步模式无效")
    integer(h["receive_timeout_us"], 100, 20000, "收包超时 / μs")
    integer(f["consecutive"], 1, 10000, "连续异常次数")
    integer(f["duration_ms"], 1, 10000, "容错时间 / ms")
    integer(f["web_wait_ms"], 0, 3600000, "网页失联等待时间 / ms")
    if any(type(value) is not bool for value in out["startup"].values()):
        raise ValueError("启动选项必须为布尔值")
    if type(f["auto_reconnect"]) is not bool:
        raise ValueError("自动重连必须为布尔值")

    topology = out["topology"]
    if not isinstance(topology["fingerprint"], str):
        raise ValueError("拓扑签名必须为文本")
    for key in ("stations", "modules", "devices", "issues"):
        if not isinstance(topology[key], list):
            raise ValueError("拓扑 "+key+" 必须为列表")
    if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
           for row in topology["modules"]):
        raise ValueError("拓扑模块缺少稳定 ID")
    models = module_models(out)
    if any(not isinstance(model, str) for model in models.values()):
        raise ValueError("模块型号必须为文本")
    if len(models) != len(topology["modules"]):
        raise ValueError("拓扑模块 ID 重复")
    if type(topology["confirmed"]) is not bool:
        raise ValueError("拓扑确认状态无效")
    catalog = object_value(topology["channels"], "通道目录")
    all_channels = set()
    for kind in ("ai", "ao", "typed"):
        rows = catalog.setdefault(kind, [])
        if not isinstance(rows, list):
            raise ValueError("通道目录必须为列表")
        for channel in rows:
            if not isinstance(channel, dict) or not isinstance(channel.get("id"), str) or not channel["id"]:
                raise ValueError("通道缺少稳定 ID")
            if channel["id"] in all_channels:
                raise ValueError("真实通道 ID 重复")
            all_channels.add(channel["id"])
    voltage_ids = {row["id"] for kind in ("ai", "ao") for row in catalog[kind]}
    ao_ids = {row["id"] for row in catalog["ao"]}
    profile_data = object_value(data.get("channels", {}), "通道配置")
    if set(profile_data) - all_channels:
        raise ValueError("配置引用了未核对的通道")
    out["channels"] = {}
    for key in sorted(voltage_ids):
        try:
            out["channels"][key] = validate_profile(profile_data.get(key, {}))
        except ValueError as exc:
            raise ValueError(f"通道 {key} 设置无效，{exc}") from exc
    for key in sorted(all_channels - voltage_ids):
        profile = object_value(profile_data.get(key, {}), "计数或温度通道配置")
        if set(profile) - {"name"}:
            raise ValueError("计数和温度通道只允许设置名称")
        out["channels"][key] = dict(name=channel_name(profile))
    for key in ao_ids:
        drive_voltage(0, out["channels"][key])

    policies = object_value(f.get("policies", {}), "失联策略")
    f["policies"] = {}
    for kind in ("bus", "web", "tcp"):
        rules = object_value(policies.get(kind, {}), kind+"失联策略")
        if set(rules) - ao_ids:
            raise ValueError("失联策略引用了未核对的 AO 通道")
        f["policies"][kind] = {}
        for channel_id, rule in rules.items():
            actions = ("zero", "hold", "value", "continue") if kind == "web" else ("zero", "hold", "value")
            if not isinstance(rule, dict) or rule.get("action") not in actions:
                raise ValueError(kind+"的失联动作无效")
            value = rule.get("voltage", 0)
            drive_voltage(value, out["channels"][channel_id])
            f["policies"][kind][channel_id] = dict(action=rule["action"], voltage=value)

    module_data = object_value(data.get("modules", {}), "模块配置")
    if set(module_data) - models.keys():
        raise ValueError("模块参数引用了未核对的模块")
    out["modules"] = {}
    for module_id, model in models.items():
        if model not in MODULE_DEFAULTS:
            if module_data.get(module_id):
                raise ValueError("该模块没有可写参数："+model)
            continue
        module = deepcopy(MODULE_DEFAULTS[model])
        supplied = object_value(module_data.get(module_id, {}), "模块参数")
        if set(supplied) - module.keys():
            raise ValueError(model+"包含不支持的参数")
        module.update(deepcopy(supplied))
        if model == "EL3104":
            selection = module["filter"]
            if selection not in ("current", "off", "fir50", "fir60", *[f"iir{i}" for i in range(1, 9)]):
                raise ValueError("EL3104 输入滤波无效")
            if h["sync"] in ("sm", "dc") and selection not in ("current", "off"):
                raise ValueError("EL3104 帧同步／DC 必须关闭滤波")
            if h["sync"] == "freerun" and selection == "off":
                raise ValueError("EL3104 自由运行需要滤波")
        elif model == "EL4134":
            value = integer(module["watchdog_ms"], 10, 20000, "看门狗 / ms")
            if value < f["duration_ms"]+max(50, h["period_ms"]*2):
                raise ValueError("模块看门狗不足以覆盖容错窗口")
        elif model == "EL5152":
            validate_pair(module["counter_modes"], ("encoder", "counter"), "计数模式")
        elif model == "EL3202":
            validate_pair(module["sensor_types"], range(8), "探头类型")
            validate_pair(module["wire_modes"], (0, 1), "接线制")
            integer(module["filter"], 0, 11, "温度滤波")
        out["modules"][module_id] = module

    if out["startup"]["auto_connect"] and (not h["interface"] or not topology["fingerprint"] or not topology["confirmed"]):
        raise ValueError("自动连接需要已保存网卡和已确认拓扑")
    bridge = deepcopy(object_value(data.get("bridge", empty_config()), "桥接配置"))
    if bridge.get("version") != 1 or not isinstance(bridge.get("cards"), list):
        raise ValueError("桥接配置无效")
    if bridge["cards"]:
        bridge = validate_config(bridge, catalog, topology["fingerprint"],
                                 [c.get("host") for c in bridge["cards"] if isinstance(c, dict)], bus_id=ident)
    out["bridge"] = bridge
    out["revision"] = integer(data.get("revision", 0), 0, 2**53-1, "配置修订")
    return out


def validate(data):
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 4:
        raise ValueError("配置版本必须为 4，请重新发现并核对多总线拓扑；旧文件可供查阅")
    startup = dict(GLOBAL_STARTUP)
    startup.update(object_value(data.get("startup", {}), "系统启动配置"))
    if set(startup) != set(GLOBAL_STARTUP) or any(type(value) is not bool for value in startup.values()):
        raise ValueError("系统启动配置无效")
    buses = data.get("buses")
    if not isinstance(buses, list) or not buses:
        raise ValueError("配置至少包含一条总线")
    result, identifiers, adapters, endpoints, card_ids = [], set(), set(), set(), set()
    for source in buses:
        bus = validate_bus(source)
        if bus["id"] in identifiers:
            raise ValueError("总线 ID 重复")
        identifiers.add(bus["id"])
        interface = bus["hardware"]["interface"].casefold()
        if interface and interface in adapters:
            raise ValueError("同一物理网卡不能分配给多条总线")
        if interface:
            adapters.add(interface)
        for card in bus["bridge"]["cards"]:
            if card["id"] in card_ids:
                raise ValueError("虚拟卡 ID 跨总线重复")
            card_ids.add(card["id"])
            endpoint = (card["host"], card["port"])
            if card["enabled"] and endpoint in endpoints:
                raise ValueError("不同总线的虚拟卡监听地址和端口重复")
            if card["enabled"]:
                endpoints.add(endpoint)
        result.append(stored_bus(bus))
    return dict(version=4, revision=integer(data.get("revision", 0), 0, 2**53-1, "配置修订"),
                startup=startup, buses=result)


@contextmanager
def _staged_file(target, contents):
    """先在目标目录完整写入临时文件；调用方决定何时原子替换目标。"""
    stream = NamedTemporaryFile(dir=target.parent, prefix=target.name + ".", suffix=".tmp", delete=False)
    staged = Path(stream.name)
    try:
        with stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        yield staged
    except BaseException:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass  # 保留导致保存失败的原始错误。
        raise


class Settings:
    def __init__(self, *, path=None):
        self.path = settings_path() if path is None else Path(path)
        self._write_lock = Lock()
        self._snapshot_lock = Lock()
        try:
            self._committed = validate(json.loads(self.path.read_text(encoding="utf-8"))), ""
        except FileNotFoundError:
            self._committed = defaults(), ""
        except PermissionError as exc:
            self._committed = defaults(), f"没有读取配置的权限，请先核对目录访问权限：{exc}"
        except (ValueError, OSError, RecursionError) as exc:
            self._committed = defaults(), f"配置需要重新核对，原文件已保留：{exc}"

    def _snapshot(self):
        # 文档在发布后只读。持锁仅取得引用，复制、校验和磁盘操作都在锁外。
        with self._snapshot_lock:
            return self._committed

    @property
    def data(self):
        document, _ = self._snapshot()
        return deepcopy(document)

    @property
    def error(self):
        return self._snapshot()[1]

    def backup(self):
        """只读验证同目录的已知备份。失败时不替换当前文档。"""
        backup = self.path.with_suffix(".backup.json")
        return validate(json.loads(backup.read_text(encoding="utf-8")))

    def replace_invalid(self, data, revision):
        with self._write_lock:
            if not self.error:
                raise ValueError("配置状态已变化，请重新核对")
            committed = self._save_locked(data, revision, recovery=True)
        return deepcopy(committed)

    def save(self, data, revision):
        with self._write_lock:
            committed = self._save_locked(data, revision)
        return deepcopy(committed)

    def _save_locked(self, data, revision, *, recovery=False):
        current, error = self._snapshot()
        if error and not recovery:
            raise ValueError("配置读取失败，已暂停保存。请在系统设置中恢复备份、导入或明确重建配置")
        if type(revision) is not int or revision != current["revision"]:
            raise ValueError("配置已被其他页面修改，请重新读取后保存")
        checked = validate(data)
        if checked == current and not error:
            return current
        checked["revision"] = integer(revision + 1, 1, 2**53 - 1, "配置修订")
        formatted = json.dumps(checked, ensure_ascii=False, indent=2, allow_nan=False)
        encoded = formatted.replace("\n", os.linesep).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _staged_file(self.path, encoded) as temporary:
            if self.path.exists():
                previous = self.path.read_bytes()
                source = None
                try:
                    source = json.loads(previous.decode("utf-8"))
                    validate(source)
                except (ValueError, RecursionError):
                    if not recovery:
                        raise ValueError("磁盘配置已损坏，已停止保存并保留可用备份，请重启后恢复") from None
                    backup = self.path.with_name("settings-damaged-" + uuid4().hex + ".json")
                    if isinstance(source, dict) and source.get("version") in (1, 2, 3):
                        legacy = self.path.with_name("settings-before-v4.json")
                        backup = legacy if not legacy.exists() else legacy.with_stem(legacy.stem + "-" + uuid4().hex)
                else:
                    if recovery:
                        raise ValueError("磁盘配置已恢复，请先重启核对")
                    backup = self.path.with_suffix(".backup.json")
                with _staged_file(backup, previous) as candidate:
                    candidate.replace(backup)
            temporary.replace(self.path)
        with self._snapshot_lock:
            self._committed = checked, ""
        return checked


def _readonly_profile(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _readonly_profile(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_readonly_profile(item) for item in value)
    return value


class BusSettings:
    """单总线运行器使用的配置投影，持久化仍由共享文档串行完成。"""
    def __init__(self, store, bus_id):
        self.store, self.bus_id = store, bus_id
        self._profile_lock = Lock()
        self._profile_cache = None
        self._display_cache = None

    @property
    def path(self):
        return self.store.path

    @property
    def error(self):
        return self.store.error

    @property
    def data(self):
        document, _ = self.store._snapshot()
        return self._project(document)

    @property
    def channel_profiles(self):
        """读取已提交修订的不可变通道配置，供源批次及桥接共享。"""
        with self._profile_lock:
            document, _ = self.store._snapshot()
            key = self.store, self.bus_id, document["revision"]
            cached = self._profile_cache
            if cached is None or cached[0] != key:
                cached = key, _readonly_profile(self._bus(document)["channels"])
                self._profile_cache = cached
            return cached[1]

    def _bus(self, document):
        bus = next((b for b in document["buses"] if b["id"] == self.bus_id), None)
        if bus is None:
            raise ValueError("总线配置已删除")
        return bus

    def display(self):
        """修订内只读投影。状态推送不克隆拓扑、卡配置及校准历史。"""
        with self._profile_lock:
            document, _ = self.store._snapshot()
            key = self.store, self.bus_id, document["revision"]
            if self._display_cache is None or self._display_cache[0] != key:
                bus = self._bus(document)
                profiles = {channel: {k:deepcopy(v) for k,v in row.items() if k != "measurements"}
                            for channel,row in bus["channels"].items()}
                self._display_cache = key, dict(id=bus["id"], name=bus["name"], revision=document["revision"],
                                                hardware={"interface":bus["hardware"]["interface"]}, channels=profiles)
            return self._display_cache[1]

    def _project(self, document):
        result = deepcopy(self._bus(document))
        result.update(version=4, revision=document["revision"])
        result["startup"].update(document["startup"])
        return result

    def save(self, data, revision):
        with self.store._write_lock:
            if data.get("id") != self.bus_id:
                raise ValueError("总线身份不能通过参数保存改变")
            checked = validate_bus(data)
            document = self.store.data
            index = next((i for i, b in enumerate(document["buses"]) if b["id"] == self.bus_id), None)
            if index is None:
                raise ValueError("总线配置已删除")
            document["buses"][index] = stored_bus(checked)
            document["startup"].update({key:checked["startup"][key] for key in GLOBAL_STARTUP})
            committed = self.store._save_locked(document, revision)
        return self._project(committed)


def display_settings(settings):
    return settings.display() if isinstance(settings, BusSettings) else settings.data
