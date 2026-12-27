"""按字段比较、关联规划与应用类别；不接触硬件或磁盘。"""
from copy import deepcopy
from .calibration import drive_voltage
from .pdo import raw_voltage
from .settings import validate_bus as validate, module_models, MODULE_DEFAULTS

MISSING = None


def expected_parameter(config, status, path, saved):
    """保存的故障电压仅在授权后生效。比较时使用当前锁定状态及 DAC 量化结果。"""
    if list(path[:3]) != ["faults", "policies", "bus"]:
        return saved
    zero = dict(action="zero", voltage=0)
    if not saved or saved.get("action") == "zero":
        return zero
    if saved["action"] == "hold":
        return dict(action="hold", voltage=0)
    ident = path[-1]
    if ident in status.get("manual_zero_channels", ()):
        return zero
    profile = config["channels"].get(ident, {})
    if raw_voltage(drive_voltage(saved["voltage"], profile)) == raw_voltage(drive_voltage(0, profile)):
        return zero
    return saved


class SettingError(ValueError):
    def __init__(self, message, paths=()):
        super().__init__(message)
        self.paths = list(paths)


def get_value(data, path):
    value = data
    for depth, key in enumerate(path):
        if isinstance(value, list):
            if path[:depth] != ["bridge", "cards"] and key in ("0", "1") and int(key) < len(value):
                value = value[int(key)]
            else:
                value = next((row for row in value if isinstance(row, dict) and row.get("id") == key), None)
        elif isinstance(value, dict):
            value = value.get(key)
        else:
            return None
    return deepcopy(value)


def put_value(data, path, value):
    target = data
    for depth, key in enumerate(path[:-1]):
        if isinstance(target, list):
            if path[:depth] != ["bridge", "cards"] and key in ("0", "1"):
                target = target[int(key)]
            else:
                target = next(row for row in target if row["id"] == key)
        else:
            target = target.setdefault(key, {})
    if isinstance(target, list):
        target[int(path[-1])] = deepcopy(value)
    else:
        target[path[-1]] = deepcopy(value)


def allowed(data, path):
    if not isinstance(path, list) or not all(isinstance(p, str) and p for p in path):
        return False
    catalog = data["topology"]["channels"]
    ao = {c["id"] for c in catalog["ao"]}
    voltage = ao | {c["id"] for c in catalog["ai"]}
    if len(path) == 2:
        return ((path[0] == "hardware" and path[1] in ("period_ms", "sync", "receive_timeout_us")) or
                (path[0] == "startup" and path[1] in ("auto_connect", "open_browser", "minimized", "login")) or
                (path[0] == "faults" and path[1] in ("consecutive", "duration_ms", "auto_reconnect", "web_wait_ms")))
    if len(path) == 3:
        if path[0] == "channels":
            if path[2] == "name":
                return path[1] in voltage or any(c["id"] == path[1] for c in catalog.get("typed", []))
            return path[1] in voltage and path[2] in ("calibration", "engineering", "measurements")
        return path[0] == "modules" and path[1] in data["modules"] and path[2] in MODULE_DEFAULTS.get(module_models(data).get(path[1]), {}) and path[2] in data["modules"][path[1]]
    if len(path) == 4 and path[0] == "modules":
        model = module_models(data).get(path[1])
        return (path[2] in MODULE_DEFAULTS.get(model, {}) and isinstance(data["modules"].get(path[1], {}).get(path[2]), list) and path[3] in ("0", "1"))
    if len(path) == 4 and path[0]=="channels" and path[1] in voltage:
        return ((path[2]=="calibration" and path[3] in ("enabled","gain","offset")) or
                (path[2]=="engineering" and path[3] in ("enabled","unit","voltage1","value1","voltage2","value2")))
    if len(path) == 4:
        return ((path[:2] == ["faults", "policies"] and path[2] in ("bus", "web", "tcp") and path[3] in ao) or
                (path[:2] == ["bridge", "cards"] and path[2] in {c["id"] for c in data["bridge"]["cards"]}
                 and path[3] in ("start_on_boot", "authorize_on_boot")))
    return False


def reconnect_required(paths, status, data=None):
    ao_ids = {c["id"] for c in (data or {}).get("topology", {}).get("channels", {}).get("ao", [])}
    dc = any(d.get("sync_mode") in (2, 3) for d in status.get("hardware_details", []))
    for path in paths:
        if path[0] == "modules" or path[:3] == ["faults", "policies", "bus"]:
            return True
        if path[0]=="channels" and path[1] in ao_ids and path[2]=="calibration":
            return True
        if path == ["hardware", "sync"] or (path == ["hardware", "period_ms"] and dc):
            return True
    return False


def operating_impact(current, status):
    """给确认人稳定的任务清单，波形正在变化的瞬时电压不参与比较。"""
    catalog = current.get("topology",{}).get("channels",{}).get("ao",[])
    cards = status.get("bridge",{}).get("cards",[])
    names = {c.get("id"): c.get("name") for c in cards}
    tasks, outputs = [], []
    waves = status.get("wave_tasks") or {}
    for index, owner in enumerate(status.get("output_owners", [])):
        if owner == "locked":
            continue
        channel = catalog[index] if index<len(catalog) else {}
        name = channel.get("label") or channel.get("id") or f"AO{index+1}"
        control = "网页" if owner=="web" else names.get(owner) or owner
        wave = waves.get(str(index),waves.get(index)) if isinstance(waves,dict) else None
        output = "波形" if wave else "直流"
        tasks.append(dict(id=channel.get("id",index),owner=owner,kind=output,
                          label=f"{name} · {control} · {output}"))
        outputs.append(index+1)
    listeners = [dict(id=c.get("id"),name=c["name"],controller=c.get("controller"),
                      authorized=bool(c.get("authorized")),connections=c.get("connections",0))
                 for c in cards]
    return dict(bus_id=current.get("id"), bus_name=current.get("name"),
                connection_epoch=status.get("connection_epoch"), recording_id=status.get("recording_id"),
                outputs=outputs, tasks=tasks, cards=[c["name"] for c in cards], listeners=listeners)


def changed_impact(plan, review):
    if review.get("mode") != plan["mode"]:
        return True
    if plan["mode"] != "reconnect":
        return False
    old, new = review.get("impacts"), plan["impacts"]
    if not isinstance(old,dict) or any(old.get(k)!=new.get(k) for k in ("bus_id","connection_epoch")):
        return True
    if new.get("recording_id") and old.get("recording_id") != new["recording_id"]:
        return True
    if not isinstance(old.get("tasks"),list) or any(t not in old["tasks"] for t in new["tasks"]):
        return True
    if not isinstance(old.get("listeners"),list):
        return True
    for card in new["listeners"]:
        previous = next((c for c in old["listeners"] if isinstance(c,dict) and c.get("id")==card["id"]),None)
        if (not previous or card["controller"] and card["controller"] != previous.get("controller")
                or card["authorized"] and not previous.get("authorized")
                or type(previous.get("connections")) is not int or card["connections"] > previous["connections"]):
            return True
    return False


def make_plan(current, requested, status=None):
    status = status or {}
    if not isinstance(requested, list) or not 1 <= len(requested) <= 256:
        raise SettingError("应用请求必须包含 1–256 个明确字段")
    candidate = deepcopy(current)
    selected, reasons = {}, {}
    for change in requested:
        path = change.get("path") if isinstance(change, dict) else None
        if not allowed(current, path):
            raise SettingError("不允许修改该配置字段", [path] if path else [])
        key = tuple(path)
        if any(key[:len(p)]==p or p[:len(key)]==key for p in selected) or "value" not in change or "base" not in change:
            raise SettingError("配置字段重复或缺少原始值", [path])
        actual = get_value(current, path)
        if actual != change["base"] and actual != change["value"]:
            raise SettingError("该字段已被其他页面或客户端更新，请核对后台现值后重新应用", [path])
        selected[key] = deepcopy(change)
        put_value(candidate, path, change["value"])

    def depend(path, value, reason):
        if get_value(candidate, path) == value:
            return
        if tuple(path) in selected:
            raise SettingError(reason + "；本次选择的参数相互冲突", [path])
        put_value(candidate, path, value)
        selected[tuple(path)] = dict(path=path, base=get_value(current, path), value=value)
        reasons[tuple(path)] = reason

    ai_modules = [k for k, model in module_models(candidate).items() if model == "EL3104"]
    explicit_sync = ("hardware", "sync") in selected
    filter_changes = [c for p, c in selected.items() if p[0] == "modules" and p[1] in ai_modules and p[-1] == "filter"]
    if filter_changes and not explicit_sync:
        wants_filter = any(c["value"] not in ("off", "current") for c in filter_changes)
        wants_off = any(c["value"] == "off" for c in filter_changes)
        if wants_filter and candidate["hardware"]["sync"] in ("sm", "dc"):
            depend(["hardware", "sync"], "freerun", "启用输入滤波需要自由运行模式")
        elif wants_off and candidate["hardware"]["sync"] == "freerun":
            depend(["hardware", "sync"], "sm", "关闭输入滤波需要切到帧同步")
    mode = candidate["hardware"]["sync"]
    for ident in (ai_modules if explicit_sync or filter_changes else []):
        value = candidate["modules"][ident]["filter"]
        if mode in ("sm", "dc") and value != "off":
            depend(["modules", ident, "filter"], "off", "帧同步／DC 必须关闭该模块输入滤波")
        elif mode == "freerun" and value in ("off", "current"):
            depend(["modules", ident, "filter"], "fir50", "自由运行需要启用输入滤波，默认使用 50 Hz FIR")
    if explicit_sync or filter_changes:
        requested_mode = candidate["hardware"]["sync"]
        mask = {"freerun":1,"sm":2,"dc":12}.get(requested_mode)
        for module in status.get("hardware_details",[]):
            if module.get("kind") in ("counter","temperature"):
                continue
            if mask and module.get("supported_modes") is not None and not module["supported_modes"] & mask:
                raise SettingError(module.get("name","模块")+" 不支持所选同步模式", [["hardware","sync"]])
    minimum = candidate["faults"]["duration_ms"] + max(50, candidate["hardware"]["period_ms"]*2)
    for ident, module in candidate["modules"].items():
        if "watchdog_ms" in module and module["watchdog_ms"] < minimum:
            if ("modules", ident, "watchdog_ms") in selected:
                raise SettingError(f"模块看门狗至少为 {minimum} ms，请先调整容错时间", [["modules", ident, "watchdog_ms"]])
            depend(["modules", ident, "watchdog_ms"], minimum, "看门狗必须覆盖容错窗口与通信周期余量")

    try:
        checked = validate(candidate)
    except ValueError as exc:
        raise SettingError(str(exc), [list(p) for p in selected]) from exc
    changes = [dict(path=list(p), base=get_value(current, list(p)), value=get_value(checked, list(p)),
                    related=p in reasons, reason=reasons.get(p, "")) for p in selected]
    paths = [c["path"] for c in changes]
    online = status.get("connection") == "OP"
    observed = status.get("parameter_readback", {}).get("values", {})
    drift = any("/".join(c["path"]) in observed and c["value"] != "current"
                and observed["/".join(c["path"])] != expected_parameter(checked, status, c["path"], c["value"])
                for c in changes)
    reconnect = reconnect_required(paths, status, current)
    return dict(config=checked, changes=changes,
                mode="reconnect" if online and reconnect else "live" if online else "offline",
                noop=checked == current and not drift,
                impacts=operating_impact(current, status))


def merge_cards(current, baseline, incoming):
    """按稳定 ID、按卡字段三方合并，不覆盖其他页面更新的启动开关。"""
    if any(not isinstance(data,dict) or not isinstance(data.get("cards"),list) for data in (current,baseline,incoming)):
        raise ValueError("虚拟卡配置必须包含卡列表")
    if not all(isinstance(c, dict) for data in (current, baseline, incoming) for c in data.get("cards", [])):
        raise ValueError("虚拟卡列表无效")
    if any(len({c.get("id") for c in data["cards"]})!=len(data["cards"]) for data in (current,baseline,incoming)):
        raise ValueError("虚拟卡 ID 重复")
    result = deepcopy(current)
    live = {c["id"]: c for c in result["cards"]}
    base = {c["id"]: c for c in baseline["cards"]}
    desired = {c["id"]: c for c in incoming["cards"]}
    for ident, before in base.items():
        if ident not in desired:
            if live.get(ident) != before:
                raise ValueError("待删除虚拟卡已被其他页面修改，请重新读取")
            result["cards"] = [c for c in result["cards"] if c["id"] != ident]
    for ident, draft in desired.items():
        if ident not in base:
            if ident in live:
                raise ValueError("新增虚拟卡 ID 已存在")
            result["cards"].append(deepcopy(draft))
            continue
        if ident not in live:
            raise ValueError("虚拟卡已被其他页面删除")
        for key, value in draft.items():
            before, actual = base[ident].get(key), live[ident].get(key)
            if value != before:
                if actual != before and actual != value:
                    raise ValueError(f"虚拟卡 {draft.get('name', ident)} 的 {key} 已被其他页面修改")
                live[ident][key] = deepcopy(value)
    if incoming.get("fingerprint") != baseline.get("fingerprint"):
        if current.get("fingerprint") != baseline.get("fingerprint"):
            raise ValueError("拓扑核对信息已变化")
        result["fingerprint"] = incoming["fingerprint"]
    return result
