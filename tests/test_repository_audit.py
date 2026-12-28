"""第三方原件阈值按完整组件和整笔 PR 分别判断，字节相等不触发。"""
import pytest

from repository_audit import audit, local_only, MIB


def test_split_component_and_replacement_count_whole_bytes():
    name = "viewer/native/third_party/one/"
    original = {name+"a": ("one", 8*MIB), name+"b": ("two", 2*MIB)}
    assert not audit(original, {})["ask_first"]
    current = {**original, name+"b": ("three", 2*MIB+1)}
    report = audit(current, original)
    assert report["byte_delta"] == 1
    assert report["pr_vendor_bytes"] == 2*MIB+1
    assert report["ask_first"] and report["oversized"] == ["one"]
    assert not audit(current, current)["ask_first"]


def test_pr_limit_does_not_mix_in_docs_or_deleted_objects():
    root = "viewer/native/third_party/"
    current = {root+"a/x": ("first",10*MIB), root+"b/y": ("second",10*MIB),
               "docs/experiments/results.json": ("samples",1000)}
    base = {root+"old/file": ("gone", 4*MIB)}
    assert not audit(current,base)["ask_first"]
    current["viewer/static/vendor/test/icon.svg"] = ("icon",1)
    report = audit(current,base)
    assert report["ask_first"] and report["oversized"] == []
    assert report["pr_vendor_bytes"] == 20*MIB+1


@pytest.mark.parametrize("path", ["recordings/run.json", "logs/local", ".tooling/install", "build/release.exe",
                                  "lib/settings.json", "my/SETTINGS.BACKUP.JSON", ".env.test", "a.ecvt",
                                  "credentials.pfx", "a.pcapng", "config/settings-before-v4.json", "data/old.csv",
                                  "project-backup.zip", "recordings.7z", "installer.msi"])
def test_local_paths_stay_private(path):
    assert local_only(path)
    assert not local_only("tests/frontend/receipt-sequence.csv")
    assert not local_only("viewer/native/third_party/soem/pysoem-1.1.13.tar.gz")
