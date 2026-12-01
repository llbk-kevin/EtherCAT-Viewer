"""多总线配置在隔离目录验证，不连接网卡。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json

import pytest

from viewer.configuration import get_value, make_plan
from viewer.settings import BusSettings, Settings, bus_defaults, defaults, stored_bus, validate, validate_bus


def document():
    data = defaults()
    data["buses"] = [stored_bus(bus_defaults("bus-a", "总线 A")), stored_bus(bus_defaults("bus-b", "总线 B"))]
    return data


def test_bus_views_share_revision_but_keep_independent_parameters(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path/"settings.json")
    store = Settings()
    store.save(document(), 0)
    first, second = BusSettings(store,"bus-a"), BusSettings(store,"bus-b")
    one, two = first.data, second.data
    one["hardware"]["period_ms"] = 5
    first.save(one,one["revision"])
    two["hardware"]["period_ms"] = 20
    with pytest.raises(ValueError, match="其他页面"):
        second.save(two,two["revision"])
    two = second.data
    two["hardware"]["period_ms"] = 20
    second.save(two,two["revision"])
    assert first.data["hardware"]["period_ms"] == 5
    assert second.data["hardware"]["period_ms"] == 20
    assert first.data["revision"] == second.data["revision"] == 3
    assert Settings().data == store.data


def test_concurrent_bus_save_has_one_winner_without_lost_update(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path/"settings.json")
    store = Settings()
    store.save(document(),0)
    views = [BusSettings(store,"bus-a"), BusSettings(store,"bus-b")]
    candidates = [view.data for view in views]
    for candidate in candidates:
        candidate["hardware"]["period_ms"] = 12
    def save(index):
        try:
            views[index].save(candidates[index],1)
            return True
        except ValueError:
            return False
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(save,range(2)))
    assert sum(results) == 1
    assert store.data["revision"] == 2
    assert sorted(b["hardware"]["period_ms"] for b in store.data["buses"]) == [10,12]


def test_same_adapter_cannot_belong_to_two_buses():
    data = document()
    data["buses"][0]["hardware"]["interface"] = r"\Device\NPF_{ABC}"
    data["buses"][1]["hardware"]["interface"] = r"\device\npf_{abc}"
    with pytest.raises(ValueError,match="同一物理网卡"):
        validate(data)


def test_old_file_is_preserved_and_archived_on_first_native_save(tmp_path,monkeypatch):
    target = tmp_path/"settings.json"
    old = '{"version": 3, "revision": 42, "hardware": {"interface": "old"}}'
    target.write_text(old,encoding="utf-8")
    monkeypatch.setattr("viewer.settings.settings_path",lambda:target)
    store = Settings()
    assert store.error and target.read_text(encoding="utf-8") == old
    assert not store.data["buses"][0]["startup"]["auto_connect"]
    store.save(store.data,0)
    assert target.with_name("settings-before-v4.json").read_text(encoding="utf-8") == old
    assert target.with_suffix(".backup.json").read_text(encoding="utf-8") == old
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == 4


def test_module_capabilities_follow_identity_not_id_suffix():
    data = bus_defaults("a")
    data["topology"]["modules"] = [dict(id="opaque-temperature",model="EL3202",position=8),
                                    dict(id="opaque-counter",model="EL5152",position=7)]
    checked = validate_bus(data)
    assert checked["modules"]["opaque-temperature"]["sensor_types"] == [0,0]
    assert checked["modules"]["opaque-counter"]["counter_modes"] == ["encoder","encoder"]
    path = ["modules","opaque-temperature","sensor_types","1"]
    plan = make_plan(checked,[dict(path=path,base=0,value=2)],dict(connection="OP"))
    assert get_value(plan["config"],path) == 2
    assert plan["config"]["modules"]["opaque-temperature"]["sensor_types"][0] == 0
    assert plan["mode"] == "reconnect"
    assert plan["config"]["hardware"]["sync"] == "current"


def test_global_startup_is_shared_without_copying_bus_auto_connect(tmp_path,monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    store = Settings()
    store.save(document(),0)
    first, second = BusSettings(store,"bus-a"),BusSettings(store,"bus-b")
    candidate = first.data
    candidate["startup"]["open_browser"] = False
    first.save(candidate,candidate["revision"])
    assert second.data["startup"]["open_browser"] is False
    assert second.data["startup"]["auto_connect"] is False
    assert set(store.data["buses"][0]["startup"]) == {"auto_connect"}


def test_unconfirmed_topology_cannot_auto_connect():
    data = bus_defaults("a")
    data["hardware"]["interface"] = "nic"
    data["topology"]["fingerprint"] = "fingerprint"
    data["startup"]["auto_connect"] = True
    with pytest.raises(ValueError,match="已确认拓扑"):
        validate_bus(data)
