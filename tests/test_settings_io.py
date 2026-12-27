"""用独立配置目录检验慢盘、并发修订与磁盘故障。"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
import json
import os

import pytest

from viewer.settings import BusSettings, Settings, bus_defaults, stored_bus


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path / "settings.json")
    settings = Settings()
    document = settings.data
    document["buses"] = [stored_bus(bus_defaults("a", "车间甲")), stored_bus(bus_defaults("b", "车间乙"))]
    settings.save(document, 0)
    return settings


@pytest.mark.parametrize("save_whole_document", [False, True], ids=["bus", "document"])
def test_readers_see_committed_revision_during_slow_fsync_and_competing_bus_save(
        store, monkeypatch, save_whole_document):
    first, second = BusSettings(store, "a"), BusSettings(store, "b")
    document = store.data
    a, b = first.data, second.data
    a["name"] = "甲的新配置"
    b["name"] = "乙的新配置"
    a["startup"]["open_browser"] = False
    document["buses"][0]["name"] = a["name"]
    document["startup"]["open_browser"] = False
    entered, release, second_attempt = Event(), Event(), Event()
    real_fsync = os.fsync

    def slow_sync(fd):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return real_fsync(fd)

    def save_second():
        second_attempt.set()
        return second.save(b, b["revision"])

    def read_shared_config():
        return store.data, first.data, second.data, store.error

    monkeypatch.setattr("viewer.settings.os.fsync", slow_sync)
    with ThreadPoolExecutor(max_workers=3) as pool:
        if save_whole_document:
            writing = pool.submit(store.save, document, document["revision"])
        else:
            writing = pool.submit(first.save, a, a["revision"])
        try:
            assert entered.wait(3)
            competing = pool.submit(save_second)
            assert second_attempt.wait(3)
            # 整个窗口内不放行 fsync；以前等待同一写锁的读取无法通过这两个检查。
            for checkpoint in range(2):
                doc, old_a, old_b, error = pool.submit(read_shared_config).result(timeout=2)
                assert doc["revision"] == old_a["revision"] == old_b["revision"] == 1
                assert old_a["name"] == "车间甲" and old_b["name"] == "车间乙"
                assert doc["startup"]["open_browser"] is old_b["startup"]["open_browser"] is True
                assert not error and not writing.done() and not competing.done()
                if checkpoint == 0:
                    assert not release.wait(0.3)
        finally:
            release.set()
        assert writing.result(timeout=3)["revision"] == 2
        with pytest.raises(ValueError, match="其他页面"):
            competing.result(timeout=3)

    assert first.data["name"] == "甲的新配置" and second.data["name"] == "车间乙"
    current = second.data
    assert current["revision"] == 2 and current["startup"]["open_browser"] is False
    current["name"] = "乙的新配置"
    assert second.save(current, 2)["revision"] == 3
    assert first.data["name"] == "甲的新配置" and second.data["name"] == "乙的新配置"
    assert Settings().data == store.data


@pytest.mark.parametrize("failure", ["main_fsync", "backup_fsync", "backup_replace", "main_replace"])
def test_disk_failure_preserves_committed_data_and_allows_retry(store, monkeypatch, failure):
    view = BusSettings(store, "a")
    initial = view.data
    initial["name"] = "上次保存"
    view.save(initial, initial["revision"])
    before, raw = store.data, store.path.read_bytes()
    backup = store.path.with_suffix(".backup.json")
    old_backup = backup.read_bytes()
    changed = view.data
    changed["name"] = "下次保存"
    real_fsync, real_replace = os.fsync, Path.replace
    calls = 0

    def fail_fsync(fd):
        nonlocal calls
        calls += 1
        if (failure == "main_fsync" and calls == 1) or (failure == "backup_fsync" and calls == 2):
            raise OSError("写入故障")
        return real_fsync(fd)

    def fail_replace(source, target):
        if (failure == "backup_replace" and target == backup) or (failure == "main_replace" and target == store.path):
            raise OSError("写入故障")
        return real_replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr("viewer.settings.os.fsync", fail_fsync)
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="写入故障"):
            view.save(changed, changed["revision"])
    assert store.path.read_bytes() == raw and store.data == before and Settings().data == before
    assert backup.read_bytes() == (raw if failure == "main_replace" else old_backup)
    assert not list(store.path.parent.glob("*.tmp"))
    assert view.save(changed, changed["revision"])["name"] == "下次保存"
    assert json.loads(backup.read_bytes()) == before


def test_returned_snapshots_cannot_modify_published_state(store):
    view = BusSettings(store, "a")
    original = store.data
    store.data["buses"].clear()
    view.data["startup"]["auto_connect"] = True
    new = view.data
    new["name"] = "已提交"
    saved = view.save(new, new["revision"])
    saved["hardware"]["interface"] = "外部修改"
    new["name"] = "再次修改"
    assert view.data["name"] == "已提交"
    assert view.data["hardware"]["interface"] == original["buses"][0]["hardware"]["interface"]
    assert not view.data["startup"]["auto_connect"]


def test_failed_repair_keeps_old_settings_and_error_until_successful_save(tmp_path, monkeypatch):
    target = tmp_path / "settings.json"
    previous = '{"version":3,"说明":"需要重新核对"}'.encode("utf-8")
    target.write_bytes(previous)
    monkeypatch.setattr("viewer.settings.settings_path", lambda: target)
    settings = Settings()
    old_error = settings.error
    assert old_error and settings.data["revision"] == 0
    archive = target.with_name("settings-before-v4.json")
    replace = Path.replace

    def fail_archive(source, destination):
        if destination == archive:
            raise OSError("归档写入失败")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_archive)
        with pytest.raises(OSError, match="归档写入失败"):
            settings.replace_invalid(settings.data, 0)
    assert target.read_bytes() == previous and not archive.exists()
    assert settings.data["revision"] == 0 and settings.error == old_error
    assert not list(tmp_path.glob("*.tmp"))
    settings.replace_invalid(settings.data, 0)
    assert settings.data["revision"] == 1 and not settings.error
    assert archive.read_bytes() == previous
    assert not target.with_suffix(".backup.json").exists()
