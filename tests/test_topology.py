"""站组身份与扫描次序分离，避免扩展后将旧输出映射到另一片模块。"""
from types import SimpleNamespace
from copy import deepcopy
import pytest
from viewer.topology import PRODUCTS, discover, confirm


def slave(model, revision=1):
    product = next(product for product, row in PRODUCTS.items() if row[0] == model)
    return SimpleNamespace(man=2,id=product,rev=revision,name=model)


def chain():
    return [slave(model) for model in ("EK1100","EL3104","EL4134","EK1100","EL3104","EL4134","EL5152","EL3202")]


def test_two_couplers_have_typed_catalog_and_stable_confirmed_ids():
    scanned = discover(chain(),"bus-a")
    assert len(scanned["stations"]) == 2 and len(scanned["modules"]) == 8
    assert [len(scanned["channels"][kind]) for kind in ("ai","ao","typed")] == [8,8,4]
    assert {c["kind"] for c in scanned["channels"]["typed"]} == {"counter","temperature"}
    assert len({c["id"] for rows in scanned["channels"].values() for c in rows}) == 20
    saved = confirm(scanned)
    again = discover(chain(),"bus-a",saved)
    assert again["confirmed"] and not again["changed"]
    assert [m["id"] for m in again["modules"]] == [m["id"] for m in saved["modules"]]


def test_inserting_module_changes_fingerprint_without_renumbering_second_station_identity():
    saved = confirm(discover(chain(),"bus-a"))
    revised = chain()
    revised.insert(2,slave("EL3104"))
    found = discover(revised,"bus-a",saved)
    assert found["changed"] and not found["confirmed"]
    assert found["modules"][4]["id"] == saved["modules"][3]["id"]
    assert found["modules"][6]["id"] == saved["modules"][5]["id"]
    assert found["modules"][6]["position"] != saved["modules"][5]["position"]


def test_unknown_device_is_visible_and_blocks_confirmation():
    slaves = chain()+[SimpleNamespace(man=99,id=123,rev=1,name="未知模块")]
    found = discover(slaves,"bus-a")
    assert found["modules"][-1]["name"] == "未知模块" and found["issues"]
    assert len(found["channels"]["ao"]) == 8
    with pytest.raises(ValueError,match="未解决"):
        confirm(found)


def test_replacement_revision_requires_confirmation_and_new_identity():
    saved = confirm(discover(chain(),"bus-a"))
    slaves = chain()
    slaves[5].rev = 2
    found = discover(slaves,"bus-a",saved)
    assert found["changed"] and not found["confirmed"]
    assert found["modules"][5]["id"] != saved["modules"][5]["id"]
    assert saved["identity_notice"]


def test_bus_identity_is_in_channel_metadata_and_ids_never_collide():
    first, second = discover(chain(),"a"), discover(chain(),"b")
    a = {c["id"] for rows in first["channels"].values() for c in rows}
    b = {c["id"] for rows in second["channels"].values() for c in rows}
    assert not a & b
    assert all(c["bus_id"] == "a" for rows in first["channels"].values() for c in rows)
