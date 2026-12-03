"""核对后端能力目录与实际驱动目录和离线产品图一致。"""
from pathlib import Path

from viewer.drivers.catalog import module_catalog
from viewer.topology import PRODUCTS


def test_supported_module_catalog_matches_topology_and_offline_images():
    catalog = module_catalog()
    products = {name: (kind, count) for name, kind, count in PRODUCTS.values()}
    assert set(catalog) == set(products)
    assert "4 路电压输出" in catalog["EL4134"]["description"]
    viewer = Path(__file__).resolve().parents[1] / "viewer"
    for model, (kind, count) in products.items():
        capability = catalog[model]
        assert capability["model"] == model
        assert capability["kind"] == kind
        assert capability["channelCount"] == count
        assert capability["description"]
        assert capability["unit"] == {"ai": "V", "ao": "V", "counter": "count", "temperature": "°C", "coupler": ""}[kind]
        assert capability["image"].startswith("/static/images/modules/")
        assert (viewer / capability["image"].lstrip("/")).read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
