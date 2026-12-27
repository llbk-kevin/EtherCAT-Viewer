"""交接配置、虚拟卡授权及拓扑复核回归。仅使用临时文件和从站描述。"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from viewer.bridge.config import preset
from viewer.bridge.runtime import Bridge, Card, Session
from viewer.buses import BusManager
from viewer.calibration import calibrated, drive_voltage, engineering_value, engineering_voltage, validate_profile
from viewer.configuration import make_plan, SettingError
from viewer.requests import bind_write, WriteIntent
from viewer.settings import BusSettings, Settings, bus_defaults, stored_bus, validate, validate_bus
from viewer.topology import confirm, from_descriptors


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path / "settings.json")
    return Settings()


def descriptors():
    # 两个同型号 AO 使用不同的可辨识序列号，模拟更换其中一个。
    products = (0x044C2C52, 0x0C203052, 0x10263052, 0x10263052)
    return [dict(position=i, vendor=2, product=product, revision=1, serial=100000 + i)
            for i, product in enumerate(products, 1)]


@pytest.fixture
def bus():
    data = bus_defaults("fixture")
    data["hardware"]["interface"] = "model-only"
    topology = data["topology"] = confirm(from_descriptors(descriptors(), data["id"]))
    bridge = data["bridge"] = preset(topology["channels"], topology["fingerprint"], "legacy", data["id"])
    # 两张卡各取一个模块，ID 与列表下标相反，读写设置也不同。
    bridge["cards"] = bridge["cards"][::2]
    for card, ident in zip(bridge["cards"], ("1", "0"), strict=True):
        card.update(id=ident, ao_writable=[True, False])
    return validate_bus(data)


@pytest.mark.parametrize("field", ["calibration", "engineering"])
@pytest.mark.parametrize("invalid", ["false", "true", "", 0, 1, None, [], {}])
def test_profile_switch_requires_json_boolean_in_import_and_field_edit(bus, field, invalid):
    ident = bus["topology"]["channels"]["ao"][0]["id"]
    path = ["channels", ident, field, "enabled"]
    with pytest.raises(SettingError, match="布尔") as exc:
        make_plan(bus, [dict(path=path, base=False, value=invalid)])
    assert exc.value.paths == [path]
    bus["channels"][ident][field]["enabled"] = invalid
    with pytest.raises(ValueError, match="布尔"):
        validate(dict(version=4, buses=[stored_bus(bus)]))


@pytest.mark.parametrize("enabled", [False, True])
def test_profile_boolean_preserves_calibration_and_engineering_round_trip(enabled):
    profile = validate_profile(dict(
        calibration=dict(enabled=enabled, gain=1.25, offset=0.5),
        engineering=dict(enabled=enabled, voltage1=-5, value1=100, voltage2=5, value2=0)))
    assert profile["calibration"]["enabled"] is enabled
    assert profile["engineering"]["enabled"] is enabled
    assert drive_voltage(0, profile) == pytest.approx(-0.4 if enabled else 0)
    for voltage in (-5, 0, 2.5):
        assert calibrated(drive_voltage(voltage, profile), profile) == pytest.approx(voltage)
        value = engineering_value(voltage, profile)
        if enabled:
            assert value == pytest.approx(50 - 10 * voltage)
            assert engineering_voltage(value, profile) == pytest.approx(voltage)
        else:
            assert value is None
            with pytest.raises(ValueError):
                engineering_voltage(50, profile)


def test_card_output_requires_explicit_permissions(bus):
    del bus["bridge"]["cards"][0]["ao_writable"]
    with pytest.raises(ValueError, match="ao_writable"):
        validate_bus(bus)


def test_runtime_missing_permissions_grants_no_output_even_to_control_session(bus):
    bridge = Bridge(None, None, bus["id"])
    bridge.channels = bus["topology"]["channels"]
    config = bus["bridge"]["cards"][0]
    writer = SimpleNamespace(get_extra_info=lambda _: ("127.0.0.1", 6000))
    session = Session(bridge, Card(config), None, writer)
    session.output_owner = True
    assert bridge.writable(config) == session.output_indices([1]) == [0]
    del config["ao_writable"]
    assert bridge.writable(config) == []
    with pytest.raises(ValueError):
        session.output_indices([1])


@pytest.mark.parametrize("ident", ["web", "locked"])
def test_card_id_cannot_impersonate_output_owner(bus, ident):
    bus["bridge"]["cards"][0]["id"] = ident
    with pytest.raises(ValueError, match="保留"):
        validate_bus(bus)


@pytest.mark.parametrize("ident", ["0", "1"])
def test_numeric_card_id_is_not_a_list_index(bus, ident):
    path = ["bridge", "cards", ident, "authorize_on_boot"]
    plan = make_plan(bus, [dict(path=path, base=False, value=True)])
    assert plan["changes"][0]["path"] == path
    assert plan["changes"][0]["value"] is True
    for card in plan["config"]["bridge"]["cards"]:
        assert card["authorize_on_boot"] is (card["id"] == ident)


def test_empty_bus_list_is_invalid():
    with pytest.raises(ValueError, match="至少"):
        validate(dict(version=4, buses=[]))


def test_corrupt_settings_freeze_normal_saves_until_reviewed_recovery(store, bus):
    document = store.data
    document["buses"] = [stored_bus(bus)]
    first = store.save(document, 0)
    original = store.path.read_bytes()
    second = deepcopy(first)
    second["buses"][0]["name"] = "修改后的总线"
    second = store.save(second, first["revision"])
    backup = store.path.with_suffix(".backup.json")
    assert backup.read_bytes() == original
    damaged = '{"version": 4, "buses": [{"name": "损坏'.encode("utf-8")
    store.path.write_bytes(damaged)

    # 运行中遇到外部损坏，以及重启后使用临时默认配置，均不得覆盖磁盘证据。
    second["startup"]["open_browser"] = False
    with pytest.raises(ValueError):
        store.save(second, second["revision"])
    loaded = Settings()
    assert loaded.error
    temporary = loaded.data
    revision = temporary["revision"]
    projected = BusSettings(loaded, temporary["buses"][0]["id"])
    edited = projected.data
    edited["startup"]["open_browser"] = False
    with pytest.raises(ValueError):
        projected.save(edited, revision)
    with pytest.raises(ValueError):
        loaded.save(dict(temporary, startup=dict(temporary["startup"], minimized=True)), revision)
    reviewed = loaded.backup()
    assert reviewed == first
    with pytest.raises(ValueError):
        loaded.replace_invalid(reviewed, revision + 1)
    with pytest.raises(ValueError):
        loaded.replace_invalid(dict(reviewed, buses=[]), revision)
    assert loaded.error and loaded.data == temporary
    assert store.path.read_bytes() == damaged and backup.read_bytes() == original

    restored = loaded.replace_invalid(reviewed, revision)
    assert not loaded.error and restored == dict(first, revision=revision + 1)
    assert Settings().data == restored
    assert backup.read_bytes() == original
    assert [file.read_bytes() for file in store.path.parent.glob("settings-damaged-*.json")] == [damaged]
    with pytest.raises(ValueError):
        loaded.replace_invalid(reviewed, restored["revision"])


def test_backup_rejects_well_formed_but_invalid_document(store):
    backup = store.path.with_suffix(".backup.json")
    backup.write_text(json.dumps(dict(version=4, buses=[])), encoding="utf-8")
    with pytest.raises(ValueError):
        store.backup()
    assert not store.path.exists()


def review(store, bus, discovered, *, review_mappings):
    bridge = Bridge(None, None, bus["id"])
    bridge.replace_config(deepcopy(bus["bridge"]))
    runtime = SimpleNamespace(
        settings=BusSettings(store, bus["id"]), config_lock=asyncio.Lock(), controller="manager", emergency_seq=0,
        worker=SimpleNamespace(current_scope=("run", bus["id"], "epoch")),
        status=dict(connection="REVIEW", topology=discovered, interface=bus["hardware"]["interface"],
                    run_id="run", bus_id=bus["id"], connection_epoch="epoch"),
        bridge=bridge, set_bridge_configuration=bridge.replace_config)
    manager = BusManager.__new__(BusManager)
    manager.lock, manager.settings, manager.runtimes = asyncio.Lock(), store, {bus["id"]: runtime}
    requests = []

    async def request(action, args):
        assert action == "confirm_topology" and args["fingerprint"] == discovered["fingerprint"]
        requests.append(deepcopy(args["config"]))
        return dict(bus_config=deepcopy(args["config"]))

    runtime.bridge_request = request

    async def submit():
        args = dict(bus_id=bus["id"], fingerprint=discovered["fingerprint"], review_mappings=review_mappings)
        with bind_write(WriteIntent.capture(runtime, runtime.controller)):
            return await manager.manage_command("confirm_topology", args, runtime.controller)

    if review_mappings is not True:
        before = store.path.read_bytes()
        with pytest.raises(ValueError):
            asyncio.run(submit())
        assert not requests and store.path.read_bytes() == before
        assert bridge.config == bus["bridge"]
        return
    result = asyncio.run(submit())["config"]
    assert len(requests) == 1 and requests[0]["bridge"] == result["bridge"] == bridge.config
    assert result == BusSettings(Settings(), bus["id"]).data
    assert result["topology"]["confirmed"] and result["bridge"]["fingerprint"] == discovered["fingerprint"]
    return result


def test_append_temperature_module_preserves_reviewed_card_mappings(store, bus):
    store.save(dict(store.data, buses=[stored_bus(bus)]), 0)
    rows = descriptors() + [dict(position=5, vendor=2, product=0x0C823052, revision=1)]
    discovered = from_descriptors(rows, bus["id"], bus["topology"])
    assert discovered["changed"] and len(discovered["channels"]["typed"]) == 2
    review(store, bus, discovered, review_mappings=False)
    saved = review(store, bus, discovered, review_mappings=True)
    assert saved["bridge"]["cards"] == bus["bridge"]["cards"]


def test_replaced_output_module_cannot_inherit_mapping_calibration_or_policy(store, bus):
    card, unaffected = bus["bridge"]["cards"]
    old, stable = card["ao"][0], unaffected["ao"][0]
    for ident, config in ((old, card), (stable, unaffected)):
        config.update(start_on_boot=True, authorize_on_boot=True)
        bus["channels"][ident]["calibration"].update(enabled=True, offset=0.5)
        bus["faults"]["policies"]["bus"][ident] = dict(action="value", voltage=1)
    store.save(dict(store.data, buses=[stored_bus(bus)]), 0)
    rows = descriptors()
    rows[2]["serial"] = 900003
    discovered = from_descriptors(rows, bus["id"], bus["topology"])
    new = discovered["channels"]["ao"][0]["id"]
    assert old != new
    review(store, bus, discovered, review_mappings=False)
    review(store, bus, discovered, review_mappings="true")
    saved = review(store, bus, discovered, review_mappings=True)
    disabled, retained = saved["bridge"]["cards"]
    assert retained == unaffected and disabled["id"] == card["id"]
    assert disabled["ao"] == [None, None] and disabled["ao_writable"] == [False, False]
    assert not disabled["enabled"] and not disabled["start_on_boot"] and not disabled["authorize_on_boot"]
    assert old not in saved["channels"] and not saved["channels"][new]["calibration"]["enabled"]
    assert saved["channels"][stable] == bus["channels"][stable]
    assert saved["faults"]["policies"]["bus"] == {stable: dict(action="value", voltage=1)}
