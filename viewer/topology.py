"""EtherCAT 站组、模块和通道身份；扫描顺序不作为持久配置主键。"""
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
from uuid import uuid4


PRODUCTS = {
    0x044C2C52: ("EK1100", "coupler", 0),
    0x0C203052: ("EL3104", "ai", 4),
    0x10263052: ("EL4134", "ao", 4),
    0x14203052: ("EL5152", "counter", 2),
    0x0C823052: ("EL3202", "temperature", 2),
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def descriptor(slave, position, inspect=False):
    model, kind, count = PRODUCTS.get(slave.id, (slave.name, "unsupported", 0)) if slave.man == 2 else (slave.name, "unsupported", 0)
    row = dict(position=position, slave_position=position, name=model, vendor=slave.man, product=slave.id, revision=slave.rev,
               kind=kind, channel_count=count, serial=None, alias=None, port_links=None, pdo={}, issues=[])
    if inspect:
        from .pdo import read_int, read_mapping
        try:
            row["serial"] = read_int(slave, 0x1018, 4, 4)
        except Exception:
            pass
        for key, address, size in (("alias", 0x0012, 2), ("port_links", 0x0110, 2)):
            try:
                raw = slave._fprd(address, size, 2000)
                if len(raw) == size:
                    value = int.from_bytes(raw, "little")
                    row[key] = value if key == "alias" else [bool(value & (1 << (4 + port))) for port in range(4)]
            except Exception:
                pass
        assignments = {"ai": (0x1C13,), "ao": (0x1C12,), "counter": (0x1C12, 0x1C13), "temperature": (0x1C13,)}
        for assignment in assignments.get(kind, ()):
            try:
                row["pdo"][str(assignment)] = [asdict(entry) for entry in read_mapping(slave, assignment)]
            except Exception as exc:
                row["issues"].append(f"PDO 读取失败：{type(exc).__name__} {exc}")
    # 常见 Beckhoff 1018:04 仅记录生产周，并非唯一序列号。
    row["serial_unique_candidate"] = bool(row["serial"] and row["serial"] > 0xffff)
    return row


def physical_signature(row):
    return {key: row.get(key) for key in ("vendor", "product", "revision", "serial", "alias", "station_index", "slot", "pdo")}


def serial_key(row):
    serial = row.get("serial")
    if type(serial) is int and serial > 0xffff:
        return row.get("vendor"), row.get("product"), serial
    return None


def identity_index(rows, key):
    result = defaultdict(list)
    for row in rows:
        value = key(row)
        if value:
            result[value].append(row)
    return result


def match_identity(row, aliases, serials, old_aliases, old_serials, old_slots):
    alias, serial = row["alias"], serial_key(row)
    matching_aliases, matching_serials = old_aliases.get(alias, []), old_serials.get(serial, [])
    duplicate_alias = alias and (len(aliases[alias]) > 1 or len(matching_aliases) > 1)
    duplicate_serial = serial and (len(serials[serial]) > 1 or len(matching_serials) > 1)
    if duplicate_alias:
        row["identity_issues"].append("站别名在本次扫描或已保存拓扑中重复")
    if duplicate_serial:
        row["identity_issues"].append("序列号在本次扫描或已保存拓扑的同型号模块中重复")

    alias_match = None
    if alias and not duplicate_alias and matching_aliases:
        old = matching_aliases[0]
        if (old.get("vendor"), old.get("product")) == (row["vendor"], row["product"]):
            alias_match = old
    serial_match = matching_serials[0] if serial and not duplicate_serial and matching_serials else None
    if alias_match:
        old_serial = serial_key(alias_match)
        if (serial_match and serial_match["id"] != alias_match["id"]) or (old_serial and serial and old_serial != serial):
            row["identity_issues"].append("站别名与序列号指向不同设备，需人工核对")
            return None, "new", True
        return alias_match, "alias", False
    if serial_match:
        return serial_match, "serial", False

    exact = old_slots.get(digest(physical_signature(row)), [])
    if len(exact) > 1:
        row["identity_issues"].append("存在多个相同的已保存槽位候选，需人工核对")
        return None, "new", True
    if exact:
        return exact[0], "station_slot", False
    return None, "new", False


def discover(slaves, bus_id="", previous=None, inspect=False):
    previous = previous or {}
    rows = [descriptor(slave, i, inspect) for i, slave in enumerate(slaves, 1)]
    old_modules = previous.get("modules", [])
    issues, stations, modules = [], [], []
    if not rows or rows[0]["kind"] != "coupler":
        issues.append("总线需要以支持的 EK1100 耦合器开始")
    alias_key = lambda row: row.get("alias")
    aliases, old_aliases = identity_index(rows, alias_key), identity_index(old_modules, alias_key)
    serials, old_serials = identity_index(rows, serial_key), identity_index(old_modules, serial_key)
    old_slots = identity_index(old_modules, lambda row: digest(physical_signature(row)))
    station_index, slot = 0, 0
    matches = []
    for row in rows:
        if row["kind"] == "coupler":
            station_index += 1
            slot = 0
        else:
            slot += 1
        row.update(station_index=station_index, slot=slot, identity_issues=[])
        matches.append(match_identity(row, aliases, serials, old_aliases, old_serials, old_slots))

    used = Counter(match["id"] for match, _, _ in matches if match)
    station, identity_issues, review_required = None, [], False
    for row, (match, basis, conflict) in zip(rows, matches):
        if match and used[match["id"]] > 1:
            row["identity_issues"].append("多个当前设备竞争同一已保存身份，需人工核对")
            match, basis, conflict = None, "new", True
        if conflict:
            review_required = True
        if basis == "station_slot":
            row["identity_limit"] = "仅按原站组与槽位复用，无法识别相同模块的物理对调"
        row["id"] = match["id"] if match else uuid4().hex
        row["module_id"] = row["id"]
        row["identity_basis"] = basis
        station_index, slot = row["station_index"], row["slot"]
        if row["kind"] == "coupler":
            station = dict(id=row["id"], index=station_index, name=f"耦合器 {station_index}", coupler_id=row["id"],
                           upstream_station_id=stations[-1]["id"] if stations else None, modules=[])
            stations.append(station)
        row["station_id"] = station["id"] if station else None
        row["label"] = f"耦合器 {station_index} / {row['name']} 槽位 {slot}"
        row["pdo_signature"] = digest(row["pdo"])
        if station:
            station["modules"].append(row["id"])
        if row["kind"] == "unsupported":
            row["issues"].append(f"尚未支持 {row['name']}，需要核对型号驱动")
        if row["port_links"] and row["port_links"][3]:
            row["issues"].append("检测到额外分支端口，当前直线级联模型无法确认")
        issues.extend(f"从站 {row['position']} {row['name']}：{reason}" for reason in row["issues"])
        identity_issues.extend(f"从站 {row['position']} {row['name']}：{reason}" for reason in row["identity_issues"])
        modules.append(row)
    channels = {"ai": [], "ao": [], "typed": []}
    for module in modules:
        kind = module["kind"]
        if kind not in ("ai", "ao", "counter", "temperature"):
            continue
        prefix = {"ai": "AI", "ao": "AO", "counter": "CNT", "temperature": "RTD"}[kind]
        for channel in range(1, module["channel_count"]+1):
            unit = {"ai": "V", "ao": "V", "counter": "count", "temperature": "°C"}[kind]
            record = dict(id=f"{module['id']}:{prefix}{channel}", bus_id=bus_id, module_id=module["id"],
                          station_id=module["station_id"], station_index=module["station_index"],
                          slave_position=module["position"], module=module["name"], channel=channel,
                          kind=kind, unit=unit, direction="output" if kind == "ao" else "input",
                          label=f"耦合器 {module['station_index']} / {module['name']} 槽位 {module['slot']} / {prefix}{channel}")
            if kind == "counter":
                entry = next((e for e in module["pdo"].get(str(0x1C13),[]) if e["index"] == 0x6000+(channel-1)*16 and e["sub"] == 0x11),None)
                width = entry["width"] if entry else 32
                record.update(bit_width=width,data_type=f"int{width}",min=-(1 << (width-1)),max=(1 << (width-1))-1)
            channels[kind if kind in ("ai","ao") else "typed"].append(record)
    signature = digest([physical_signature(row) for row in modules])
    changed = signature != previous.get("fingerprint")
    if review_required and not changed:
        issues.extend(identity_issues)
    identity_notice = ("无可靠身份的同型号模块只能按站组与槽位绑定，物理对调后请重新核对。"
                       "序列号和站别名按本次及已保存的拓扑判定唯一性。")
    if identity_issues:
        identity_notice += " " + "；".join(identity_issues)
    return dict(bus_id=bus_id, stations=stations, modules=modules, channels=channels, fingerprint=signature,
                issues=issues, changed=changed, confirmed=bool(previous.get("confirmed") and not changed and not review_required),
                identity_notice=identity_notice, identity_issues=identity_issues,
                identity_review_required=review_required or bool(changed and identity_issues))


def confirm(topology):
    if topology.get("issues"):
        raise ValueError("拓扑包含未解决问题："+"；".join(topology["issues"]))
    result = deepcopy(topology)
    result["confirmed"] = True
    result["changed"] = False
    result["identity_review_required"] = False
    return result
