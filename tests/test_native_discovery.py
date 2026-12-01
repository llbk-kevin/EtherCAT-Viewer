from copy import deepcopy
from types import SimpleNamespace

import pytest

from viewer.topology import descriptor,discover,from_descriptors,PRODUCTS


def raw():
    return [descriptor(SimpleNamespace(id=product,man=2,rev=0x00140000,name=model),i)
            for i,(product,(model,_,_)) in enumerate(PRODUCTS.items(),1)]


def test_native_descriptors_reuse_existing_identity_and_fingerprint_without_io():
    rows=raw()
    previous=from_descriptors(rows,"bus")
    previous["confirmed"]=True
    before=deepcopy(rows)
    same=from_descriptors(rows,"bus",previous)
    assert rows==before
    assert same["confirmed"] and same["fingerprint"]==previous["fingerprint"]
    assert [m["id"] for m in same["modules"]]==[m["id"] for m in previous["modules"]]
    assert same["channels"]==previous["channels"]


@pytest.mark.parametrize("change",[
    lambda rows:rows[0].update(position=2),
    lambda rows:rows[0].update(vendor=True),
    lambda rows:rows[0].update(serial=-1),
    lambda rows:rows[0].update(port_links=[0]*4),
    lambda rows:rows[1].update(pdo={str(0x1c13):[{"index":0x6000,"sub":17,"width":16,"offset":1}]}),
])
def test_native_descriptors_reject_malformed_schema(change):
    rows=raw();change(rows)
    with pytest.raises(ValueError):from_descriptors(rows,"bus")


def test_untrusted_kind_cannot_turn_an_encoder_into_voltage_output():
    rows=raw();rows[3].update(kind="ao",channel_count=4,name="EL4134")
    topology=from_descriptors(rows,"bus")
    assert topology["modules"][3]["kind"]=="counter"
    assert len(topology["channels"]["ao"])==4
