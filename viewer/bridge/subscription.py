"""扩展协议中每个订阅可见的通道、转换参数和控制回执。"""
from . import protocol as wire


METADATA_MODES = ("every_frame", "on_change")


def public_card(card):
    return {key:card[key] for key in ("id","name","bus_id","profile","ai","ao","typed","ao_writable",
                                     "ao_range","sampling","send_ms","source_gap_policy") if key in card}


def mapped_catalog(card, channels):
    result = {}
    for kind in ("ai","ao","typed"):
        ids = set(card.get(kind,()))
        result[kind] = [row for row in channels.get(kind,()) if row["id"] in ids]
    return result


def card_capabilities(card, catalog):
    """声明本卡可提供的接口。当前连接是否获准写入由控制租约另行判定。"""
    channels = mapped_catalog(card, catalog)
    outputs = {row["id"] for row in channels["ao"]}
    can_write = any(key in outputs and allowed
                    for key, allowed in zip(card["ao"], card.get("ao_writable", ())))
    # 未映射的虚拟 AI 仍可订阅，按原约定返回 mapped=false 和无效值。
    has_adc = bool(card["ai"])
    functions = dict(adc=has_adc, dc=can_write, table_wave=can_write, range=has_adc,
                     info=True, typed_read=bool(channels["typed"]))
    unsupported = ["pwm", "dio", "counter_write", "uart", "trigger", "external_clock", "network_write"]
    unsupported.extend(key for key, enabled in functions.items() if not enabled)
    return dict(card=public_card(card), channels=channels, typed_channels=channels["typed"],
                metadata_modes=list(METADATA_MODES) if has_adc else [],
                supported=[key for key, enabled in functions.items() if enabled], unsupported=unsupported)


def check_capability_size(card, catalog):
    # E100 同时返回虚拟索引表和真实通道描述。为版本、运行参数和应答外层预留空间。
    if len(wire.json_bytes(card_capabilities(card, catalog))) + 8192 > wire.MAX_PAYLOAD:
        raise ValueError("E100 能力报文超过扩展 v1 的 1 MiB 上限，请拆分虚拟卡")


def projected_receipt(receipt, indices):
    if not receipt:
        return receipt
    result = dict(receipt)
    for key in ("requested", "last_ack", "safety_requested"):
        values = result.get(key)
        if isinstance(values,(list,tuple)):
            result[key] = [values[i] if i is not None and i<len(values) else None for i in indices]
    return result


class Profiles:
    """采样源快照在保持段起始时绑定。每段的参数序号只在本次 E110 内有意义。"""
    def __init__(self, card, virtual_channels, mode):
        if mode not in METADATA_MODES:
            raise ValueError("metadata 仅支持 every_frame 或 on_change")
        self.mode = mode
        self.ids = tuple(dict.fromkeys(card["ai"][i] for i in virtual_channels if card["ai"][i]))
        self.previous = self.delivered = None
        self.revision = 0

    def snapshot(self, profiles, sample_profiles=None):
        result = {}
        for ident in self.ids:
            source = (sample_profiles if sample_profiles is not None else profiles).get(ident,{})
            # 仅复制标量及两组浅层公式，避免拷贝每路最多 100 条测量记录。
            row = {}
            if "name" in source or "name" in profiles.get(ident,{}):
                row["name"] = profiles.get(ident,{}).get("name",source.get("name"))
            row.update({k:dict(source[k]) for k in ("calibration","engineering") if k in source})
            result[ident] = row
        return result

    def bind(self, meta, snapshot, resume):
        changed = self.delivered != snapshot
        if self.mode == "every_frame" or changed or resume:
            meta["channel_profiles"] = snapshot
            self.delivered = snapshot
        if self.mode == "on_change":
            if changed:
                self.revision += 1
            meta["profile_revision"] = self.revision

    def preflight(self, profiles, channels):
        # Reject an impossible first frame before cancelling a working subscription.
        count = len(channels)
        meta = dict(channels=channels,channel_profiles=self.snapshot(profiles),valid=[False]*count,
                    mapped=[False]*count,clipped=[False]*count,engineering=[None]*count)
        wire.data_frame(meta,b"\0"*(count*2))
