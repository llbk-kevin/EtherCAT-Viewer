"""运行中变更须复核任务、通道转换与设备布局。使用内存请求和隔离配置。"""
import asyncio
from copy import deepcopy
from types import SimpleNamespace

from fastapi import HTTPException, Request
import pytest

from test_handover_settings import bus, descriptors, review, store
from viewer.configuration import changed_impact, make_plan, operating_impact
from viewer.requests import RequestLedger
from viewer.server import Command, Service, commands
from viewer.settings import MODULE_DEFAULTS, stored_bus
from viewer.topology import confirm, from_descriptors


@pytest.fixture
def active(bus):
    listener = dict(id="0", name="采集卡", connections=1, controller=None, authorized=False)
    return dict(connection="OP", connection_epoch="epoch", channels=deepcopy(bus["topology"]["channels"]),
                targets=[0.25] + [0] * 7, output_owners=["web"] + ["locked"] * 7,
                wave_tasks={}, recording_id=None, bridge=dict(cards=[listener]))


def reconnect_plan(bus, status):
    changes = [dict(path=["hardware", "sync"], base="current", value="sm")]
    plan = make_plan(bus, changes, status)
    assert plan["mode"] == "reconnect"
    assert plan["impacts"] == operating_impact(bus, status)
    return plan


@pytest.mark.parametrize("change", [
    "writer", "transfer", "wave", "listener", "client", "controller", "authorization", "recording", "epoch",
])
def test_reconnect_rejects_new_activity_after_preview(bus, active, change):
    preview = reconnect_plan(bus, active)
    assert preview["impacts"]["outputs"] == [1]
    assert preview["impacts"]["tasks"][0]["id"] == active["channels"]["ao"][0]["id"]
    listeners = active["bridge"]["cards"]
    if change == "writer":
        active["output_owners"][1] = "web"
    elif change == "transfer":
        active["output_owners"][0] = "0"
    elif change == "wave":
        active["wave_tasks"]["0"] = dict(shape="sine", frequency=1)
    elif change == "listener":
        listeners.append(dict(id="1", name="采集卡", connections=0))
    elif change == "client":
        listeners[0]["connections"] += 1
    elif change == "controller":
        listeners[0]["controller"] = "127.0.0.1:10001"
    elif change == "authorization":
        listeners[0]["authorized"] = True
    elif change == "recording":
        active["recording_id"] = "csv-1"
    elif change == "epoch":
        active["connection_epoch"] = "reconnected"
    assert changed_impact(reconnect_plan(bus, active), preview)


def test_reconnect_allows_voltage_updates_and_less_activity(bus, active):
    active["output_owners"][4] = "0"
    active["wave_tasks"]["0"] = dict(shape="sine", frequency=1)
    active["recording_id"] = "csv-1"
    listener = active["bridge"]["cards"][0]
    listener.update(authorized=True, connections=2, controller="127.0.0.1:10001")
    preview = reconnect_plan(bus, active)
    assert preview["impacts"]["outputs"] == [1, 5]
    active["targets"][0] = -0.5
    active["targets"][4] = 1
    assert not changed_impact(reconnect_plan(bus, active), preview)
    active["output_owners"][4] = "locked"
    active["recording_id"] = None
    listener.update(authorized=False, connections=1, controller=None)
    assert not changed_impact(reconnect_plan(bus, active), preview)
    active["bridge"]["cards"].clear()
    assert not changed_impact(reconnect_plan(bus, active), preview)


@pytest.fixture
def page(bus, active):
    # 跳过 Service.__init__，不创建主站、日志、监听器或后台任务。
    service = Service.__new__(Service)
    service.clients, service.controller = {"page": None}, "page"
    service.settings = SimpleNamespace(data=bus)
    service.worker = SimpleNamespace(current_scope=("run", bus["id"], "epoch"))
    service.status = active
    service.generation, service.emergency_seq = 1, 0
    service.http_requests, service.config_lock = RequestLedger(), asyncio.Lock()
    service.heartbeat = lambda: None
    service.status_for = lambda _: active
    service.journal = SimpleNamespace(log=lambda *args, **kwargs: None)
    service.bridge = SimpleNamespace(status=lambda: active["bridge"])
    service.critical_zero = lambda: pytest.fail("未复核不可触发重连清零")
    incoming = Request(dict(type="http", query_string=b"", app=SimpleNamespace(state=SimpleNamespace(service=service)),
                            headers=[(b"host", b"127.0.0.1"), (b"origin", b"http://127.0.0.1"),
                                     (b"x-viewer-session", b"page")]))
    return service, incoming


@pytest.mark.parametrize("include_review", [True, False])
def test_http_reconnect_rechecks_recording_before_stopping_tasks(page, include_review):
    service, incoming = page
    changes = [dict(path=["hardware", "sync"], base="current", value="sm")]

    async def check():
        preview = Command(id="read", sequence=1, action="preview_settings", args=dict(changes=changes))
        plan = (await commands(preview, incoming))["plan"]
        assert plan["mode"] == "reconnect" and plan["impacts"]["recording_id"] is None
        args = dict(connection_epoch="epoch", changes=changes, approved=plan["changes"])
        if include_review:
            args["review"] = plan
        service.recording, service.recording_id = True, "new-recording"
        apply = Command(id="apply", sequence=2, action="apply_settings", args=args)
        with pytest.raises(HTTPException) as error:
            await commands(apply, incoming)
        assert error.value.status_code == 409 and "影响" in error.value.detail["message"]
        assert service.recording and service.settings.data["hardware"]["sync"] == "current"

    asyncio.run(check())


@pytest.fixture
def worker_calls(monkeypatch):
    calls = []

    async def worker(_service, operation, params, generation):
        calls.append((operation, params))
        return dict(ok=True, result={})

    monkeypatch.setattr("viewer.server.worker_request", worker)
    return calls


@pytest.mark.parametrize("action,payload", [
    ("set_output", dict(voltage=0.5)),
    ("set_output", dict(engineering=25)),
    ("wave", dict(shape="sine", peak=0.5, frequency=1)),
])
@pytest.mark.parametrize("snapshot", [
    "missing", "partial", "calibration", "engineering", "numeric-true", "numeric-false", "current",
])
def test_http_output_requires_reviewed_channel_conversions(page, worker_calls, action, payload, snapshot):
    service, incoming = page
    ident = service.status["channels"]["ao"][0]["id"]
    profile = service.settings.data["channels"][ident]
    profile["calibration"].update(enabled=True, gain=1.1, offset=0.25)
    profile["engineering"].update(enabled=True, voltage1=0, voltage2=10, value1=0, value2=100)
    reviewed = {key: deepcopy(profile[key]) for key in ("calibration", "engineering")}
    args = dict(payload, connection_epoch="epoch", channel_id=ident)
    if snapshot != "missing":
        args["profile_review"] = reviewed
    if snapshot == "partial":
        del reviewed["engineering"]
    elif snapshot == "calibration":
        profile["calibration"]["offset"] = -0.25
    elif snapshot == "engineering":
        profile["engineering"]["value2"] = 200
    elif snapshot == "numeric-true":
        reviewed["engineering"]["enabled"] = 1
    elif snapshot == "numeric-false":
        profile["calibration"]["enabled"] = False
        reviewed["calibration"]["enabled"] = 0
    command = Command(id="output", sequence=1, action=action, args=args)
    if snapshot != "current":
        with pytest.raises(HTTPException) as error:
            asyncio.run(commands(command, incoming))
        assert error.value.status_code == 409 and "校准" in error.value.detail
        assert not worker_calls
        return
    assert asyncio.run(commands(command, incoming))["ok"]
    assert len(worker_calls) == 1 and worker_calls[0][0] == action
    sent = worker_calls[0][1]
    assert sent["channel_id"] == ident and "profile_review" not in sent
    if "engineering" in payload:
        assert sent["voltage"] == pytest.approx(2.5)
    else:
        assert all(sent[key] == value for key, value in payload.items())


@pytest.mark.parametrize("action,payload", [
    ("set_output", dict(voltage=0.5)),
    ("wave", dict(shape="sine", peak=0.5, frequency=1)),
])
@pytest.mark.parametrize("target", [
    "omitted", "unknown", "non_text", "input", "not_live", "no_profile", "not_configured",
])
def test_http_output_requires_a_known_live_configured_ao(page, worker_calls, action, payload, target):
    service, incoming = page
    live, config = service.status["channels"], service.settings.data
    ident = live["ao"][0]["id"]
    if target == "omitted":
        ident = None
    elif target == "unknown":
        ident = "removed:AO1"
    elif target == "input":
        ident = live["ai"][0]["id"]
    elif target == "not_live":
        live["ao"].pop(0)
    elif target == "no_profile":
        del config["channels"][ident]
    elif target == "not_configured":
        config["topology"]["channels"]["ao"].pop(0)
    profile = config["channels"].get(ident, {})
    # 不接受针对未知通道伪造的两个 null，即使恰好与空配置的 get 结果相等。
    reviewed = {key: deepcopy(profile.get(key)) for key in ("calibration", "engineering")}
    args = dict(payload, connection_epoch="epoch", profile_review=reviewed)
    if ident is not None:
        args["channel_id"] = [ident] if target == "non_text" else ident
    command = Command(id="invalid-target", sequence=1, action=action, args=args)
    with pytest.raises(HTTPException) as error:
        asyncio.run(commands(command, incoming))
    assert error.value.status_code == 409
    assert not worker_calls


@pytest.mark.parametrize("change", ["revision", "pdo"])
def test_same_serial_changed_layout_keeps_identity_but_resets_only_affected_outputs(store, bus, change):
    rows = descriptors()
    for output in rows[2:]:
        output["pdo"] = {str(0x1C12): [dict(index=0x7000 + i * 16, sub=1, width=16, offset=16 * i)
                                       for i in range(4)]}
    bus["topology"] = confirm(from_descriptors(rows, bus["id"], bus["topology"]))
    bus["bridge"]["fingerprint"] = bus["topology"]["fingerprint"]
    card, unaffected = bus["bridge"]["cards"]
    affected_id, stable_id = card["ao"][0], unaffected["ao"][0]
    modules = bus["topology"]["modules"]
    affected_module, stable_module = modules[2]["id"], modules[3]["id"]
    for target, ident, module in ((card, affected_id, affected_module), (unaffected, stable_id, stable_module)):
        target.update(start_on_boot=True, authorize_on_boot=True)
        bus["channels"][ident]["calibration"].update(enabled=True, offset=0.5)
        bus["modules"][module]["watchdog_ms"] = 900
        bus["faults"]["policies"]["bus"][ident] = dict(action="value", voltage=1)
    store.save(dict(store.data, buses=[stored_bus(bus)]), 0)
    if change == "revision":
        rows[2]["revision"] += 1
    else:
        # 位宽、总长度和设备序列号都不变，仅交换同一输出模块内两个 PDO 项的映射。
        first, second = rows[2]["pdo"][str(0x1C12)][:2]
        first["index"], second["index"] = second["index"], first["index"]
    discovered = from_descriptors(rows, bus["id"], bus["topology"])
    assert discovered["changed"] and not discovered["confirmed"]
    assert discovered["modules"][2]["identity_basis"] == "serial"
    assert discovered["modules"][2]["id"] == affected_module
    review(store, bus, discovered, review_mappings=False)
    saved = review(store, bus, discovered, review_mappings=True)
    disabled, retained = saved["bridge"]["cards"]
    assert saved["topology"]["modules"][2]["id"] == affected_module
    assert disabled["id"] == card["id"] and retained == unaffected
    assert disabled["ao"] == [None, None] and disabled["ao_writable"] == [False, False]
    assert not disabled["enabled"] and not disabled["start_on_boot"] and not disabled["authorize_on_boot"]
    assert saved["channels"][affected_id]["calibration"] == dict(enabled=False, gain=1, offset=0)
    assert saved["modules"][affected_module] == MODULE_DEFAULTS["EL4134"]
    assert saved["channels"][stable_id] == bus["channels"][stable_id]
    assert saved["modules"][stable_module] == bus["modules"][stable_module]
    assert saved["faults"]["policies"]["bus"] == {stable_id: dict(action="value", voltage=1)}
