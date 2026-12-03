"""向管理界面发布模块展示与参数能力，不执行硬件操作。"""
from copy import deepcopy


def field(key, label, options=None, **kwargs):
    return dict(key=key, label=label, kind="select" if options is not None else "number",
                fallback=kwargs.pop("fallback", options[0][0] if options else 0),
                **({"options": options} if options is not None else {}), **kwargs)


MODULE_CATALOG = {
    "EK1100": dict(kind="coupler", description="EtherCAT 耦合器", unit="", channelCount=0,
                   features=[], moduleFields=[], channelFields=[]),
    "EL3104": dict(kind="ai", description="4 路电压输入", unit="V", channelCount=4,
                   features=["voltage_profiles"],
                   moduleFields=[field("filter", "输入滤波", [["current", "保留设备设置"], ["off", "关闭"], ["fir50", "50 Hz FIR"], ["fir60", "60 Hz FIR"], *[[f"iir{i}", f"IIR {i}"] for i in range(1, 9)]])], channelFields=[]),
    "EL4134": dict(kind="ao", description="4 路电压输出", unit="V", channelCount=4,
                   features=["voltage_profiles", "output", "fault_policy"],
                   moduleFields=[field("watchdog_ms", "硬件看门狗", unit="ms", min=10, max=20000, step=1, fallback=600)], channelFields=[]),
    "EL5152": dict(kind="counter", description="2 路增量编码器 / 计数输入", unit="count", channelCount=2,
                   features=["encoder_preset"], moduleFields=[],
                   channelFields=[field("counter_modes", "计数工作模式", [["encoder", "增量编码器"], ["counter", "加减计数"]])]),
    "EL3202": dict(kind="temperature", description="2 路热电阻温度输入", unit="°C", channelCount=2,
                   features=[], moduleFields=[field("filter", "输入滤波", [[0, "50 Hz"], [1, "60 Hz"], [2, "100 Hz"], [3, "500 Hz"], [4, "1000 Hz"], [5, "2000 Hz"], [6, "3750 Hz"], [7, "7500 Hz"], [8, "15000 Hz"], [9, "30000 Hz"], [10, "5 Hz"], [11, "10 Hz"]], numeric=True)],
                   channelFields=[field("sensor_types", "探头类型", [[0, "Pt100"], [1, "Ni100"], [2, "Pt1000"], [3, "Pt500"], [4, "Pt200"], [5, "Ni1000"], [6, "Ni1000 TK5000"], [7, "Ni120"]], numeric=True), field("wire_modes", "接线制", [[0, "两线"], [1, "三线"]], numeric=True)]),
}


def module_catalog():
    """返回独立快照；未知型号由前端统一占位，不伪装成受支持设备。"""
    result = {name: dict(deepcopy(row), model=name, image=f"/static/images/modules/{name.lower()}.png")
              for name, row in MODULE_CATALOG.items()}
    help_text = {
        ("EL3104", "filter"): "按整片模块设置。50/60 Hz FIR 抑制相应工频干扰；IIR 级别越高平滑越强、响应越慢。启用滤波需要自由运行模式。",
        ("EL4134", "watchdog_ms"): "本模块的过程数据看门狗，需覆盖软件容错时间和至少两个通信周期的余量；实际支持情况以设备回读为准。",
        ("EL5152", "counter_modes"): "增量编码器模式根据 A、B 相位判断方向；加减计数模式按外部脉冲递增或递减。请按实际信号与接线选择。",
        ("EL3202", "filter"): "整片模块共用滤波，设备回读与转换时间按实际修订核对。",
        ("EL3202", "sensor_types"): "按实际传感器设置。重配前确认本总线零输出，完成后保持锁定。",
        ("EL3202", "wire_modes"): "按探头实际引线和端子接法选择。两线读数包含引线电阻，三线可补偿阻值接近的引线。断线或量程报警时不显示有效温度。",
    }
    for name, capability in result.items():
        for descriptor in capability["moduleFields"] + capability["channelFields"]:
            descriptor["help"] = help_text.get((name, descriptor["key"]), "")
    return result
