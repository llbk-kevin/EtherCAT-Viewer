"""电气校准与工程量映射；物理零值使用同一受校验的电气换算。"""
import math
from .pdo import validated_voltage


def finite(value, label):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{label}必须为有限数值")
    return float(value)


def channel_name(data):
    return str(data.get("name", ""))[:100]


def _enabled(options, label):
    enabled = options.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError(f"{label}开关必须为 JSON 布尔值 true 或 false")
    return enabled


def validate_profile(data):
    if not isinstance(data, dict):
        raise ValueError("通道配置必须是对象")
    if set(data)-{"name","calibration","engineering","measurements"}:
        raise ValueError("通道配置含不支持的字段")
    result = {}
    result["name"] = channel_name(data)
    calibration = data.get("calibration", {})
    if not isinstance(calibration, dict):
        raise ValueError("电气校准参数必须是对象")
    gain = finite(calibration.get("gain", 1), "校准增益")
    offset = finite(calibration.get("offset", 0), "校准偏移")
    if not 0.000001 <= gain <= 1000000:
        raise ValueError("校准增益必须为 0.000001–1000000 的正数")
    result["calibration"] = dict(enabled=_enabled(calibration, "电气校准"), gain=gain, offset=offset)
    engineering = data.get("engineering", {})
    if not isinstance(engineering, dict):
        raise ValueError("物理量映射参数必须是对象")
    values = {k: finite(engineering.get(k, v), k) for k, v in
              (("voltage1", 0), ("value1", 0), ("voltage2", 10), ("value2", 100))}
    if values["voltage1"] == values["voltage2"] or values["value1"] == values["value2"]:
        raise ValueError("两点映射的电压和物理量都不能相同")
    result["engineering"] = dict(enabled=_enabled(engineering, "物理量映射"),
                                  unit=str(engineering.get("unit", ""))[:30], **values)
    result["measurements"] = data.get("measurements", [])
    if not isinstance(result["measurements"], list) or len(result["measurements"]) > 100:
        raise ValueError("每通道最多保存 100 条两点校准记录")
    for measurement in result["measurements"]:
        if not isinstance(measurement,dict) or measurement.get("type") != "two_point":
            raise ValueError("校准记录只接受当前两点格式")
        points = [finite(measurement.get(key),"校准记录 "+key) for key in ("x1","y1","x2","y2")]
        if points[0] == points[2]:
            raise ValueError("校准记录的两个输入点不能相同")
    return result


def reviewed_output(config, live, args):
    """同时约束实时目录、已保存身份和本次操作者看到的换算关系。"""
    ident = args.get("channel_id")
    configured = config.get("topology",{}).get("channels",{}).get("ao",[])
    rows = live.get("channels",{}).get("ao",[])
    if (not isinstance(ident,str) or not ident or ident not in config["channels"] or
            not any(row["id"]==ident for row in configured)):
        raise ValueError("当前配置没有该输出通道")
    index = next((i for i,row in enumerate(rows) if row["id"]==ident),None)
    if index is None or ("channel" in args and (type(args["channel"]) is not int or args["channel"]!=index+1)):
        raise ValueError("通道标识与实时输出目录不一致")
    profile = config["channels"][ident]
    review = args.pop("profile_review",None)
    expected = {key:profile.get(key) for key in ("calibration","engineering")}
    if review!=expected or any(not isinstance(group,dict) or type(group.get("enabled")) is not bool or
             any(type(v) is bool for k,v in group.items() if k!="enabled") for group in review.values()):
        raise ValueError("通道校准或物理量映射已变化，请重新核对目标后再应用")
    return profile


def calibrated(voltage, profile):
    c = profile.get("calibration", {})
    return voltage * c.get("gain", 1) + c.get("offset", 0) if c.get("enabled") else voltage


def drive_voltage(voltage, profile):
    voltage = validated_voltage(voltage)
    c = profile.get("calibration", {})
    command = (voltage - c.get("offset", 0)) / c.get("gain", 1) if c.get("enabled") else voltage
    try:
        return validated_voltage(command)
    except ValueError as exc:
        raise ValueError(f"目标 {voltage:g} V 经校准后超出 DAC ±10 V，原输出保持") from exc


def engineering_value(voltage, profile):
    e = profile.get("engineering", {})
    if voltage is None or not e.get("enabled"):
        return None
    return e["value1"] + (voltage-e["voltage1"])*(e["value2"]-e["value1"])/(e["voltage2"]-e["voltage1"])


def engineering_voltage(value, profile):
    e = profile.get("engineering", {})
    if not e.get("enabled"):
        raise ValueError("该通道未启用物理量映射")
    return validated_voltage(e["voltage1"] + (finite(value, "物理量")-e["value1"])*
                             (e["voltage2"]-e["voltage1"])/(e["value2"]-e["value1"]))


def two_point(x1, y1, x2, y2):
    x1, y1, x2, y2 = [finite(v, "校准点") for v in (x1, y1, x2, y2)]
    if x1 == x2:
        raise ValueError("两次指令／原始电压不能相同")
    gain = (y2-y1)/(x2-x1)
    return validate_profile(dict(calibration=dict(enabled=True, gain=gain, offset=y1-gain*x1)))["calibration"]
