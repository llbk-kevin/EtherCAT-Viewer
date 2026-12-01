from types import SimpleNamespace

import pytest

from viewer import topology


def device(model="EL4134", *, alias=0, serial=0, revision=1):
    product = next(key for key, definition in topology.PRODUCTS.items() if definition[0] == model)
    return SimpleNamespace(man=2, id=product, name=model, rev=revision, alias=alias, serial=serial)


@pytest.fixture(autouse=True)
def read_identity(monkeypatch):
    descriptor = topology.descriptor

    def describe(slave, position, _inspect=False):
        return dict(descriptor(slave, position), alias=slave.alias, serial=slave.serial,
                    serial_unique_candidate=slave.serial > 0xffff)

    monkeypatch.setattr(topology, "descriptor", describe)


def scan(*modules, previous=None):
    return topology.discover([device("EK1100"), *modules], "line", previous)


def test_confirmed_duplicate_alias_and_serial_use_stable_slots():
    first, second = device(alias=4, serial=90_000), device(alias=4, serial=90_000)
    found = scan(first, second)
    assert found["identity_review_required"] and not found["confirmed"] and not found["issues"]
    assert any("别名" in issue for issue in found["identity_issues"])
    assert any("序列号" in issue for issue in found["identity_issues"])
    saved = topology.confirm(found)
    again = scan(second, first, previous=saved)
    assert again["confirmed"] and not again["identity_review_required"]
    assert [m["id"] for m in again["modules"]] == [m["id"] for m in saved["modules"]]
    assert all(m["identity_basis"] == "station_slot" and "对调" in m["identity_limit"]
               for m in again["modules"][1:])
    assert "物理对调后请重新核对" in again["identity_notice"]


def test_alias_unique_now_does_not_hide_saved_alias_collision():
    first, second = device(alias=4, serial=90_000), device(alias=4, serial=90_001)
    saved = topology.confirm(scan(first, second))
    found = scan(second, previous=saved)
    module = found["modules"][1]
    assert module["identity_basis"] == "serial" and module["id"] == saved["modules"][2]["id"]
    assert any("别名" in issue for issue in module["identity_issues"])
    assert found["identity_review_required"] and not found["confirmed"]


def test_unique_serial_follows_moved_module_and_revision_change_requires_review():
    first, second = device(serial=90_000), device(serial=90_001)
    saved = topology.confirm(scan(first, second))
    found = scan(device(serial=90_001, revision=2), first, previous=saved)
    assert found["changed"] and not found["confirmed"]
    for current, original in zip(found["modules"][1:], reversed(saved["modules"][1:])):
        assert current["identity_basis"] == "serial" and current["id"] == original["id"]


def test_reused_alias_with_conflicting_serial_never_reuses_old_output_id():
    first = device(alias=4, serial=90_000)
    saved = topology.confirm(scan(first))
    found = scan(device(alias=4, serial=90_005), previous=saved)
    assert found["identity_review_required"] and not found["confirmed"]
    assert found["modules"][1]["identity_basis"] == "new"
    assert found["modules"][1]["id"] != saved["modules"][1]["id"]
    assert not {c["id"] for c in found["channels"]["ao"]} & {c["id"] for c in saved["channels"]["ao"]}
    confirmed = topology.confirm(found)
    assert scan(device(alias=4, serial=90_005), previous=confirmed)["confirmed"]


def test_competing_distinct_keys_cannot_assign_same_saved_module_twice():
    first = device(alias=4, serial=90_000)
    saved = topology.confirm(scan(first))
    found = scan(device(alias=4), device(serial=90_000), previous=saved)
    assert found["identity_review_required"] and not found["confirmed"]
    assert all(m["id"] != saved["modules"][1]["id"] and m["identity_basis"] == "new"
               for m in found["modules"][1:])
    assert len({m["id"] for m in found["modules"]}) == 3
    assert sum("竞争同一已保存身份" in issue for issue in found["identity_issues"]) == 2


def test_short_production_week_serial_only_preserves_exact_slot():
    first = device(serial=2342)
    saved = topology.confirm(scan(first))
    stable = scan(first, previous=saved)
    assert stable["confirmed"] and stable["modules"][1]["identity_basis"] == "station_slot"
    moved = scan(device("EL3104"), first, previous=saved)
    assert moved["modules"][2]["identity_basis"] == "new"
    assert moved["modules"][2]["id"] != stable["modules"][1]["id"]
