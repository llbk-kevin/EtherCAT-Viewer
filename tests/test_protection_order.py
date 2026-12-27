"""离线验证命令保护顺序、管理页与 TCP 失联、固定网卡自动连接和配置导入。"""
import asyncio
import json
import subprocess
from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

from fastapi import HTTPException
import pytest
from starlette.websockets import WebSocketDisconnect

from test_adapters import INTERFACE, OTHER_GUID, adapter
from test_bus_manager import zero_status
from test_bridge_integrity import bridge_with_cards
from test_service_lifecycle import ModelRuntime, incoming
from viewer import adapters
from viewer.buses import BusManager
from viewer.native.service_runtime import NativeRuntime
from viewer.server import BootCard, Command, Service, commands, websocket
from viewer.settings import bus_defaults, stored_bus


@pytest.fixture(autouse=True)
def inline_workers(monkeypatch):
    # 只替换被测模块的线程投递。保留测试运行器自己的时钟、调度和超时。
    loop = SimpleNamespace(**vars(asyncio))
    loop.to_thread = AsyncMock(side_effect=lambda fn, *args, **kwargs: fn(*args, **kwargs))
    monkeypatch.setattr("viewer.buses.asyncio", loop)
    monkeypatch.setattr("viewer.server.asyncio", loop)
    monkeypatch.setattr("viewer.buses.Journal", lambda folder: Mock(persistence_error="", error=""))
    return loop


class ProtectionModel(ModelRuntime):
    spawn_task = Service.spawn_task
    presence = Service.presence
    settings_plan = Service.settings_plan
    critical_zero = Service.critical_zero
    unconfirmed_protection = Service.unconfirmed_protection

    def __init__(self, settings, journal, hub):
        super().__init__(settings, journal, hub)
        self.recent = []
        self.manual_lock = False
        self.worker.emergency = Mock(side_effect=lambda: self.emergency_seq + 1)
        self.protection_error = ""
        self.bridge.status = lambda: {}
        self.bridge.suspend = Mock()
        self.bridge_request = AsyncMock(wraps=self.bridge_request)

    async def bridge_request(self, action, args):
        if action == "zero":
            return zero_status(self.settings.data["id"])
        return await super().bridge_request(action, args)


@asynccontextmanager
async def model(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path", lambda: tmp_path / "settings.json")
    monkeypatch.setattr("viewer.buses.data_root", lambda: tmp_path)
    manager = BusManager(ProtectionModel)
    manager.start_runtime = lambda runtime: None
    try:
        data = manager.settings.data
        data["buses"].append(stored_bus(bus_defaults("second", "第二条总线")))
        manager.settings.save(data, data["revision"])
        manager.add_runtime("second")
        manager.clients.update(manager=asyncio.Queue(), reader=asyncio.Queue())
        manager.known_sessions.update(manager.clients)
        manager.claim("manager")
        await asyncio.gather(*manager.runtime().background_tasks)
        for runtime in manager.runtimes.values():
            runtime.bridge_request.reset_mock()
        yield manager
    finally:
        await manager.close()


async def post(manager, action, sequence, ident, **fields):
    args = dict(bus_id=next(iter(manager.runtimes)), connection_epoch="epoch", **fields)
    if action == "preview_settings":
        args["changes"] = [dict(path=["hardware", "period_ms"], base=10, value=5)]
    command = Command(id=ident, sequence=sequence, action=action, args=args)
    return await commands(command, incoming(manager))


def test_late_first_zero_revokes_each_bus_once_and_keeps_ordinary_watermark(tmp_path, monkeypatch):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            before = manager.settings.data
            assert (await post(manager, "preview_settings", 2, "preview"))["ok"]
            results = await asyncio.gather(*(post(manager, "zero", 1, "stop") for _ in range(2)))
            assert results[0] == results[1] == await post(manager, "zero", 1, "stop")
            assert results[0]["ok"]
            with pytest.raises(HTTPException) as reused:
                await post(manager, "zero", 3, "stop")
            assert reused.value.status_code == 409
            with pytest.raises(HTTPException) as stale:
                await post(manager, "bus_rename", 2, "late-edit", name="不应执行")
            assert stale.value.status_code == 409
            assert manager.settings.data == before
            for runtime in manager.runtimes.values():
                assert runtime.emergency_seq == 1
                runtime.bridge_request.assert_awaited_once_with("zero", {})
            assert (await post(manager, "preview_settings", 3, "newer"))["ok"]

    asyncio.run(check())


@pytest.mark.parametrize("cause", ["reader", "detached", "reacquired", "expired", "reused_sequence", "outside_window"])
def test_late_zero_requires_management_and_an_unused_recent_sequence(tmp_path, monkeypatch, cause):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            clock = Mock(return_value=100.)
            monkeypatch.setattr("viewer.requests.time", SimpleNamespace(monotonic=clock))
            high = 66 if cause == "outside_window" else 2
            await post(manager, "preview_settings", high, "preview")
            if cause in ("reader", "reacquired"):
                manager.claim("reader")
                if cause == "reacquired":
                    manager.claim("manager")
            elif cause == "detached":
                manager.detach("manager")
            elif cause == "expired":
                clock.return_value = 114.
                await post(manager, "preview_settings", 3, "second-preview")
                clock.return_value = 116.  # 后来的预览不能给既有空隙重新计时。
            sequence = high if cause == "reused_sequence" else 1
            with pytest.raises(HTTPException) as rejected:
                await post(manager, "zero", sequence, "stop")
            assert rejected.value.status_code == (403 if cause in ("reader", "detached") else 409)
            assert all(runtime.emergency_seq == 0 for runtime in manager.runtimes.values())

    asyncio.run(check())


def test_evicted_zero_cannot_revoke_again_with_the_same_or_another_id(tmp_path, monkeypatch):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            manager.http_requests.capacity = 1
            await post(manager, "zero", 1, "stop")
            await post(manager, "preview_settings", 2, "preview")
            assert manager.http_requests.query("manager", "stop")["state"] == "expired_or_unknown"
            for ident in ("stop", "another-id"):
                with pytest.raises(HTTPException) as old:
                    await post(manager, "zero", 1, ident)
                assert old.value.status_code == 409
            assert all(runtime.emergency_seq == 1 for runtime in manager.runtimes.values())

    asyncio.run(check())


def test_no_extra_emergency_generation_when_the_receipt_table_is_full(tmp_path, monkeypatch):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            primary = manager.runtime()
            primary.pending = {str(i): object() for i in range(256)}
            primary.generation = 1
            primary.worker.is_alive = lambda: not primary.stop.is_set()
            primary.bridge_request = partial(Service.bridge_request, primary)
            result = await post(manager, "zero", 1, "emergency")
            assert result == await post(manager, "zero", 1, "emergency")
            outcomes = {r["bus_id"]: r["ok"] for r in result["bus_results"]}
            assert not outcomes[primary.settings.data["id"]] and outcomes["second"]
            assert all(runtime.emergency_seq == 1 for runtime in manager.runtimes.values())

    asyncio.run(check())


def test_controller_detach_reports_absence_even_with_a_read_only_page(tmp_path, monkeypatch):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            manager.detach("manager", asyncio.Queue())  # 刷新前的旧连接退出无效。
            assert manager.controller == "manager"
            manager.detach("manager", manager.clients["manager"])
            await asyncio.gather(*manager.runtime().background_tasks)
            assert set(manager.clients) == {"reader"} and manager.controller is None
            for runtime in manager.runtimes.values():
                assert runtime.controller is None
                runtime.bridge_request.assert_awaited_once_with("web_presence", {"present": False})

    asyncio.run(check())


def test_read_only_websocket_never_renews_management_presence(tmp_path, monkeypatch):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            page = SimpleNamespace(
                app=incoming(manager).app, headers={"origin": "http://localhost", "host": "localhost"},
                query_params={}, accept=AsyncMock(), send_text=AsyncMock(),
                receive_text=AsyncMock(side_effect=WebSocketDisconnect(1000)))
            await asyncio.wait_for(websocket(page), 2)
            hello = json.loads(page.send_text.await_args.args[0])
            assert hello["token"] != manager.controller == "manager"
            await asyncio.gather(*manager.runtime().background_tasks)
            for runtime in manager.runtimes.values():
                runtime.bridge_request.assert_not_awaited()

    asyncio.run(check())


@pytest.fixture
def offline_service(tmp_path, monkeypatch):
    monkeypatch.setattr("viewer.server.data_root", lambda: tmp_path)
    monkeypatch.setattr(NativeRuntime, "start", lambda self: None)
    monkeypatch.setattr(NativeRuntime, "is_alive", lambda self: True)
    settings = SimpleNamespace(data=bus_defaults("line"), save=Mock(), error="")
    return Service(settings, Mock(persistence_error=""))


@pytest.fixture
def virtual_clock(monkeypatch, inline_workers):
    clock = SimpleNamespace(now=100., waits=[], on_wait=None)

    async def advance(delay):
        clock.now += delay
        clock.waits.append(delay)
        if clock.on_wait:
            pending = clock.on_wait()
            if pending is not None:
                await pending
        await asyncio.sleep(0)

    inline_workers.sleep = advance
    monkeypatch.setattr("viewer.server.time", SimpleNamespace(
        monotonic=lambda: clock.now, perf_counter_ns=lambda: int(clock.now * 1e9), time=lambda: clock.now))
    return clock


def test_delayed_presence_from_a_read_only_page_cannot_cancel_lost_retry(tmp_path, monkeypatch, virtual_clock):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            primary = manager.runtime()
            primary.bridge_request.side_effect = [HTTPException(503, "暂时繁忙"), {}]
            manager.detach("manager", manager.clients["manager"])
            virtual_clock.on_wait = lambda: manager.presence(True)
            await asyncio.gather(*primary.background_tasks)
            assert manager.controller is None and set(manager.clients) == {"reader"}
            lost = call("web_presence", {"present": False})
            assert primary.bridge_request.await_args_list == [lost, lost]
            assert manager.runtime("second").bridge_request.await_args_list == [lost]

    asyncio.run(check())


OTHER_INTERFACE = fr"\Device\NPF_{{{OTHER_GUID}}}"


@pytest.fixture
def connection(offline_service, virtual_clock, monkeypatch):
    service = offline_service
    config = service.settings.data
    config["hardware"]["interface"] = INTERFACE
    config["startup"]["auto_connect"] = True
    service.publish_intent = {"card": BootCard({"id": "card"})}
    inventory = Mock(return_value={"items": [adapter()]})
    probe = Mock(wraps=adapters.check_adapter)
    monkeypatch.setattr(adapters, "adapters", inventory)
    monkeypatch.setattr("viewer.server.adapters", inventory)
    monkeypatch.setattr("viewer.server.check_adapter", probe)
    response = dict(service.status, connection="OP", event_seq=1, session=1, ready=False)
    service.bridge_request = AsyncMock(side_effect=lambda action, args: response if action == "connect" else None)

    async def start(**kwargs):
        await service.begin_connect(INTERFACE, **kwargs)
        await service.operation_task

    return SimpleNamespace(service=service, config=config, clock=virtual_clock, probe=probe,
                           inventory=inventory, response=response, start=start)


@pytest.mark.parametrize("start_cards", [True, False])
def test_boot_waits_for_the_saved_guid_without_trying_an_available_alternative(connection, start_cards):
    case = connection
    service = case.service
    if not start_cards:
        service.publish_intent.clear()
    other = dict(adapter(), guid=OTHER_GUID, interface=OTHER_INTERFACE)
    case.inventory.side_effect = [
        {"items": [other]}, {"items": [other, adapter(interface=None)], "error": None},
        {"items": [other, adapter(status="Disconnected")]}, {"items": [other, adapter()]}]
    asyncio.run(case.start(boot_cards=service.publish_intent))
    assert case.clock.waits == [1, 2, 5] and case.probe.call_args_list == [call(INTERFACE)] * 4
    assert service.operation["state"] == "done" and service.operation["retry_s"] == 0
    assert service.bridge_request.await_args_list == [
        call("disconnect", {}), call("configure", {"config": case.config}), call("connect", {"interface": INTERFACE})]
    service.settings.save.assert_called_once_with(case.config, case.config["revision"])
    assert case.config["hardware"]["interface"] == INTERFACE
    if start_cards:
        assert service.boot_scope.submit_before == case.clock.now + 30
    else:
        assert service.boot_scope is None


def test_disabled_reconnect_still_allows_the_first_boot_attempt(connection):
    connection.config["faults"]["auto_reconnect"] = False
    asyncio.run(connection.start(boot_cards=connection.service.publish_intent))
    assert connection.service.operation["state"] == "done"
    assert not connection.clock.waits
    connection.probe.assert_called_once_with(INTERFACE)


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("Get-NetAdapter", 5),
                                     subprocess.CalledProcessError(1, "Get-NetAdapter")])
def test_recovery_survives_a_transient_windows_inventory_failure(connection, failure):
    connection.inventory.side_effect = [failure, {"items": [adapter()]}]
    asyncio.run(connection.start(recover=True))
    assert connection.service.operation["state"] == "done"
    assert connection.clock.waits == [1] and connection.probe.call_args_list == [call(INTERFACE)] * 2


@pytest.mark.parametrize(("mode", "reconnect", "probes", "delays"), [
    ("manual", True, 1, []), ("boot", False, 1, []), ("recovery", False, 0, []),
    ("boot", True, 7, [1, 2, 5, 10, 30, 30]),
])
def test_adapter_retries_are_bounded_and_obey_auto_reconnect(connection, mode, reconnect, probes, delays):
    case = connection
    case.config["faults"]["auto_reconnect"] = reconnect
    case.inventory.return_value = {"items": []}
    options = {"manual": {}, "recovery": {"recover": True}, "boot": {"boot_cards": case.service.publish_intent}}[mode]
    asyncio.run(case.start(**options))
    assert case.service.operation["state"] == "failed"
    assert case.clock.waits == delays and case.probe.call_args_list == [call(INTERFACE)] * probes
    case.service.bridge_request.assert_not_awaited()
    case.service.settings.save.assert_not_called()


def test_manual_zero_cancels_adapter_backoff_immediately(connection):
    case = connection
    service = case.service
    case.inventory.side_effect = [{"items": []}, {"items": [adapter()]}]
    case.clock.on_wait = service.critical_zero
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(case.start(boot_cards=service.publish_intent))
    assert service.operation["state"] == "cancelled" and service.manual_lock
    assert service.status["connection"] == "DISCONNECTED"
    assert not service.publish_intent and service.boot_scope is None
    case.probe.assert_called_once_with(INTERFACE)
    service.bridge_request.assert_not_awaited()
    service.settings.save.assert_not_called()


@pytest.mark.parametrize("change", ["guid", "auto_connect", "auto_reconnect", "shutdown"])
def test_automatic_wait_rechecks_policy_before_each_probe(connection, change):
    case = connection
    case.inventory.side_effect = [{"items": []}, {"items": [adapter()]}]

    def changed():
        if change == "guid":
            case.config["hardware"]["interface"] = OTHER_INTERFACE
        elif change == "auto_connect":
            case.config["startup"]["auto_connect"] = False
        elif change == "auto_reconnect":
            case.config["faults"]["auto_reconnect"] = False
        else:
            case.service.stopping = True

    case.clock.on_wait = changed
    asyncio.run(case.start(boot_cards=case.service.publish_intent))
    case.probe.assert_called_once_with(INTERFACE)
    case.service.bridge_request.assert_not_awaited()
    case.service.settings.save.assert_not_called()
    assert not case.service.publish_intent


@pytest.mark.parametrize("during", ["probe", "disconnect", "configure"])
def test_new_adapter_selection_cannot_be_overwritten_by_an_inflight_boot(connection, during):
    case = connection

    def detected():
        if during == "probe":
            case.config["hardware"]["interface"] = OTHER_INTERFACE
        return {"items": [adapter()]}

    async def request(action, args):
        if action == during:
            case.config["hardware"]["interface"] = OTHER_INTERFACE
        return case.response if action == "connect" else None

    case.service.bridge_request.side_effect = request
    case.inventory.side_effect = detected
    asyncio.run(case.start(boot_cards=case.service.publish_intent))
    expected = {"probe": [], "disconnect": ["disconnect"], "configure": ["disconnect", "configure"]}
    assert [item.args[0] for item in case.service.bridge_request.await_args_list] == expected[during]
    case.service.settings.save.assert_not_called()
    assert case.config["hardware"]["interface"] == OTHER_INTERFACE
    assert not case.service.publish_intent


@pytest.mark.parametrize("result", ["REVIEW", "FAULT"])
def test_native_identity_or_connection_failure_never_replays_after_adapter_ready(connection, result):
    case = connection
    case.response.update(connection=result, topology={"issues": ["从站身份不一致"]}, reason="连接失败")
    asyncio.run(case.start(boot_cards=case.service.publish_intent))
    assert case.service.operation["state"] == "failed" and not case.clock.waits
    assert not case.service.publish_intent and case.service.boot_scope is None
    case.probe.assert_called_once_with(INTERFACE)
    assert [item.args[0] for item in case.service.bridge_request.await_args_list] == ["disconnect", "configure", "connect"]


@pytest.fixture
def congested_service(offline_service):
    service = offline_service
    service.status.update(connection="OP", desired_connected=True, session=1)
    normal = service.worker.commands
    assert normal.maxsize > 0
    for i in range(normal.maxsize):
        normal.put_nowait({"action": "set_output", "command_id": i + 1})
    service.command_seq = normal.maxsize
    return service


async def acknowledge_protection(service, operation, action, args, **result):
    worker = service.worker
    previous = dict(service.pending)
    task = asyncio.create_task(operation)
    async with asyncio.timeout(1):
        while worker.protections.empty() and not task.done():
            await asyncio.sleep(0)
        assert not worker.protections.empty(), f"普通命令积压时未交付 {action}"
        assert worker.commands.full()
        # 使用原生适配层实际取队顺序，仅替换最后一步管道发送。
        worker._send = Mock(side_effect=lambda request: worker._io_stop.set())
        worker._write_loop()
        worker._send.assert_called_once()
        request = worker._send.call_args.args[0]
        assert request["action"] == action
        assert request["args"] == dict(args, internal=True)
        assert not task.done()
        service.pending[request["id"]].set_result(dict(
            ok=True, outcome="completed", command_id=request["command_id"], result=result))
        await task
    assert worker.protections.empty() and service.pending == previous


async def tcp_owner(service):
    bridge, (session, _) = bridge_with_cards(request=AsyncMock(return_value={}), guard=service.can_authorize)
    session.card.authorized = True
    await session.claim()
    assert session.owner and session.output_owner
    service.bridge = bridge
    bridge.request = service.bridge_request
    bridge.fault_callback = service.source_fault
    return session


@pytest.mark.parametrize("pending", [0, 224, 255])
def test_tcp_owner_close_delivers_release_with_full_normal_queue(congested_service, pending):
    async def check():
        service = congested_service
        session = await tcp_owner(service)
        service.pending.update({str(i): object() for i in range(pending)})
        await acknowledge_protection(
            service, session.close("TCP 连接断开"), "bridge_release",
            dict(card=session.card.config["id"], token=session.token), policy_registered=True, policy_confirmed=True)
        assert session.writer.closed and session.card.controller is None and not session.card.authorized

    asyncio.run(check())


@pytest.mark.parametrize("state", ["OP", "STALE"])
def test_unqueueable_link_fault_revokes_outputs_instead_of_only_logging(congested_service, virtual_clock, monkeypatch, state):
    service = congested_service
    service.status.update(connection=state, interface=INTERFACE)
    for _ in range(service.protections.maxsize):
        service.protections.put_nowait({"action": "bridge_release"})
    inventory = Mock(return_value={"items": [adapter(status="Disconnected")]})
    monkeypatch.setattr("viewer.server.adapters", inventory)
    bridge_request = service.bridge_request

    async def request(action, args):
        if action != "configure":  # 初始化模拟完成，保留其后真实入队路径。
            return await bridge_request(action, args)

    service.bridge_request = AsyncMock(side_effect=request)
    virtual_clock.on_wait = Mock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service.supervise())
    assert [item.args[0] for item in service.bridge_request.await_args_list] == ["configure", "link_fault"]
    assert service.protection_error and service.emergency_seq == 1
    assert service.manual_lock and not service.can_authorize() and not service.pending


@pytest.mark.parametrize("action", ["web_presence", "runtime_fault"])
def test_loss_bypasses_full_normal_queue(congested_service, action):
    async def check():
        service = congested_service
        if action == "web_presence":
            await acknowledge_protection(service, service.presence(False), action, dict(present=False))
        else:
            await acknowledge_protection(service, service.source_fault("源数据中断"), action, dict(reason="源数据中断"))

    asyncio.run(check())


@pytest.mark.parametrize("owner", ["web", "web_stale", "tcp"])
def test_exhausted_protection_queue_blocks_new_authorization(congested_service, owner, virtual_clock):
    async def check():
        service = congested_service
        assert service.can_authorize()
        if owner == "tcp":
            session = await tcp_owner(service)
        elif owner == "web_stale":
            # 过期的是网页样本，不能据此认定原生端已经停止输出。
            service._observe_op_telemetry(virtual_clock.now - 2)
            service.check_ui_telemetry_timeout()
            assert service.status["connection"] == "STALE"
        full = service.worker.protections
        assert full.maxsize > 0
        for i in range(full.maxsize):
            full.put_nowait(dict(action="bridge_release", command_id=i + 1))
        async with asyncio.timeout(2):
            if owner == "tcp":
                await session.close("TCP 连接断开")
                while service.bridge.fault_pending:
                    await asyncio.sleep(0)
                assert session.writer.closed and service.bridge.suspended
            else:
                await service.presence(False)
        for name in service.task_health.tasks:
            service.task_health.progress(name)
        assert service.protection_error and not service.can_authorize()
        assert service.manual_lock and service.emergency_seq > 0
        assert not service.pending

    asyncio.run(check())


@pytest.mark.parametrize("state", ["op", "disconnected_unknown", "never_online"])
def test_import_requires_zero_evidence_for_previously_active_bus(tmp_path, monkeypatch, state):
    async def check():
        async with model(tmp_path, monkeypatch) as manager:
            runtime = manager.runtime()
            bus_id = runtime.settings.data["id"]
            unknown = dict(kind="close_zero", state="unknown", requested=[0.])
            if state == "op":
                runtime.status.update(connection="OP", desired_connected=True, session=1, ao=[.5])
            elif state == "disconnected_unknown":
                runtime.status.update(session=1, safety_receipt=unknown, zero="输出状态无法确认")

            async def request(action, args):
                if action == "zero":
                    raise ValueError("清零回执丢失" if state == "op" else "当前离线，输出状态无法确认")
                assert action == "disconnect"
                return dict(run_id="run", bus_id=bus_id, connection_epoch="epoch", connection="DISCONNECTED",
                            desired_connected=False, zero="输出状态无法确认",
                            safety_receipt=None if state == "never_online" else unknown)

            runtime.bridge_request.side_effect = request
            before = manager.settings.data
            saved = manager.settings.path.read_bytes()
            document = manager.settings.data
            document["buses"][0]["name"] = "导入的新名称"
            edit = post(manager, "config_save", 1, "import", config=document, revision=before["revision"])
            if state != "never_online":
                with pytest.raises(HTTPException) as error:
                    await edit
                assert error.value.status_code == 409
                results = {r["bus_id"]: r for r in error.value.detail["bus_results"]}
                assert set(results) == set(manager.runtimes)
                assert not results[bus_id]["ok"] and results["second"]["ok"]
                assert manager.settings.data == before and manager.settings.path.read_bytes() == saved
            else:
                assert (await edit)["ok"]
                assert manager.settings.data["buses"][0]["name"] == "导入的新名称"
            assert [call.args[0] for call in runtime.bridge_request.await_args_list] == ["zero", "disconnect"]

    asyncio.run(check())
