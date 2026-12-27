"""直接调用网页命令处理器，使用内存会话和独立下载目录，不启动服务。"""
import asyncio
import os
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
import pytest

from viewer import releases, server
from viewer.requests import RequestLedger


HOST = "127.0.0.1:8765"
ACTIONS = ("check_update", "download_update", "show_update")


def command(action, sequence=1, **extra):
    args = {"bus_id": "test", "connection_epoch": None}
    if action == "download_update":
        args["version"] = "1.2.3"
    return server.Command(action=action, args=args | extra, sequence=sequence, id=f"update-{sequence}")


@pytest.fixture
def page(monkeypatch, tmp_path):
    root = tmp_path / "测试 用户"
    monkeypatch.setattr(releases, "settings_path", lambda: root / "settings.json")
    monkeypatch.setattr(releases, "_open", lambda url: pytest.fail(f"不应发出请求 {url}"))
    show = Mock()
    monkeypatch.setattr(os, "startfile", show, raising=False)
    # 即使配置恢复中且未连接设备，管理页也可以更新。模型不提供设备接口。
    runtime = SimpleNamespace(controller="owner", clients={"owner": object(), "reader": object()},
                              settings=SimpleNamespace(error="配置待恢复"), http_requests=RequestLedger(),
                              heartbeat=lambda: None, status_for=lambda token: {"bus_id": "test"})
    manager = SimpleNamespace(runtime=lambda bus: runtime)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(service=manager)),
                              headers={"host": HOST, "origin": "http://" + HOST, "x-viewer-session": "owner"},
                              query_params={"bus_id": "test"})
    return SimpleNamespace(request=request, runtime=runtime, folder=root / "updates", show=show)


def test_settings_buttons_use_only_version_and_fixed_directory(page, monkeypatch):
    check = Mock(return_value={"version": "1.2.3", "available": True})
    download = Mock(return_value={"version": "1.2.3", "path": str(page.folder / "viewer.exe")})
    monkeypatch.setattr(releases, "check_update", check)
    monkeypatch.setattr(releases, "download_update", download)

    async def exercise():
        result = await server.commands(command("check_update"), page.request)
        assert result["ok"] and result["update"] == check.return_value
        assert not page.folder.exists()
        request = command("download_update", 2)
        result = await server.commands(request, page.request)
        assert result["ok"] and result["update"] == download.return_value
        assert await server.commands(request, page.request) == result
        page.show.assert_not_called()
        page.folder.mkdir(parents=True)
        show = command("show_update", 3)
        assert (await server.commands(show, page.request))["update"] == {}
        await server.commands(show, page.request)
        page.request.headers["x-viewer-session"] = "reader"
        assert (await server.command_result(request.id, page.request))["state"] == "expired_or_unknown"

    asyncio.run(exercise())
    check.assert_called_once_with()
    download.assert_called_once_with("1.2.3", page.folder)
    page.show.assert_called_once_with(str(page.folder))


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize("headers", [
    {"x-viewer-session": "reader"}, {"x-viewer-session": "unknown"},
    {"origin": "https://example.invalid"}, {"origin": None},
])
def test_update_actions_require_same_origin_live_controller(page, action, headers, monkeypatch):
    handler = Mock()
    monkeypatch.setattr(server, "update_command", handler)
    page.request.headers.update(headers)
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command(action), page.request))
    assert error.value.status_code == 403
    handler.assert_not_called()


def test_controller_is_rechecked_after_admission(page, monkeypatch):
    ledger = page.runtime.http_requests
    execute = ledger.execute
    handler = Mock()
    monkeypatch.setattr(server, "update_command", handler)

    async def transfer(*args, **kwargs):
        page.runtime.controller = "reader"
        return await execute(*args, **kwargs)

    monkeypatch.setattr(ledger, "execute", transfer)
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command("show_update"), page.request))
    assert error.value.status_code == 403
    handler.assert_not_called()


@pytest.mark.parametrize("action, args, status", [
    ("check_update", {"bus_id": None}, 400),
    ("check_update", {"version": "1.2.3"}, 409),
    ("check_update", {"url": "https://example.invalid/latest"}, 409),
    ("download_update", {"directory": "../elsewhere"}, 409),
    ("download_update", {"url": "https://example.invalid/update.exe"}, 409),
    ("download_update", {"current": "0.0.0"}, 409),
    ("download_update", {"internal": True}, 403),
    ("show_update", {"path": "other.exe"}, 409),
    ("show_update", {"version": "1.2.3"}, 409),
])
def test_update_commands_reject_unexpected_inputs(page, action, args, status, monkeypatch):
    handler = Mock()
    monkeypatch.setattr(server, "update_command", handler)
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command(action, **args), page.request))
    assert error.value.status_code == status
    handler.assert_not_called()


@pytest.mark.parametrize("version", [None, 123, "v1.2.3", "1.2.3.dev1", "../1.2.3", "https://example.invalid/file"])
def test_bad_versions_are_rejected_before_network_or_filesystem_access(page, version):
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command("download_update", version=version), page.request))
    assert error.value.status_code == 409
    assert not page.folder.exists()
    page.show.assert_not_called()


def test_show_requires_existing_updates_directory(page):
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command("show_update"), page.request))
    assert error.value.status_code == 409
    assert not page.folder.exists()
    page.show.assert_not_called()


def test_publish_failure_is_reported_to_page_and_does_not_open_folder(page, monkeypatch):
    monkeypatch.setattr(releases, "download_update", Mock(side_effect=OSError("下载目录不可写")))
    with pytest.raises(HTTPException) as error:
        asyncio.run(server.commands(command("download_update"), page.request))
    assert error.value.status_code == 409
    assert "下载目录不可写" in error.value.detail
    page.show.assert_not_called()


def test_interrupted_client_retries_only_original_command_while_others_are_busy(page, monkeypatch):
    started, resume = Event(), Event()

    def blocked_download(version, directory):
        started.set()
        assert resume.wait(5)
        return {"version": version, "path": str(directory / "viewer.exe")}

    download = Mock(side_effect=blocked_download)
    check = Mock(return_value={"version": "1.2.3"})
    monkeypatch.setattr(releases, "download_update", download)
    monkeypatch.setattr(releases, "check_update", check)

    async def exercise():
        request = command("download_update")
        original = asyncio.create_task(server.commands(request, page.request))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            original.cancel()
            with pytest.raises(asyncio.CancelledError):
                await original
            assert (await server.command_result(request.id, page.request))["state"] == "pending"
            for other in (command("download_update", version="1.2.4"), command("check_update", 2)):
                with pytest.raises(HTTPException) as error:
                    await server.commands(other, page.request)
                assert error.value.status_code == 409
            check.assert_not_called()
        finally:
            resume.set()
        retry = await server.commands(request, page.request)
        assert retry["ok"] and retry["update"]["version"] == "1.2.3"
        assert await server.command_result(request.id, page.request) == {"state": "complete", "response": retry}
        assert (await server.commands(command("check_update", 3), page.request))["ok"]

    asyncio.run(exercise())
    download.assert_called_once_with("1.2.3", page.folder)
    check.assert_called_once_with()


def test_failed_check_is_not_replayed_and_releases_download_lock(page, monkeypatch):
    check = Mock(side_effect=[RuntimeError("网络中断"), {"version": "1.2.3"}])
    monkeypatch.setattr(releases, "check_update", check)

    async def exercise():
        for _ in range(2):
            with pytest.raises(HTTPException) as error:
                await server.commands(command("check_update"), page.request)
            assert error.value.status_code == 409
            assert error.value.detail == "网络中断"
        assert (await server.commands(command("check_update", 2), page.request))["ok"]

    asyncio.run(exercise())
    assert check.call_count == 2
