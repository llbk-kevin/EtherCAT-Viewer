"""逐项应用、关联参数、配置和真实回读模型的行为回归。"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
from threading import Event
import pytest

from viewer.configuration import make_plan, SettingError, merge_cards
from viewer.settings import bus_defaults as defaults, validate_bus as validate, Settings, BusSettings, stored_bus
from viewer.bridge.config import preset
from viewer.buses import BusManager
from viewer.diagnostics import Journal
from viewer.hardware import channel_catalog, EXPECTED
from viewer.server import Service
from test_hardware_settings import bus
from test_bridge import make_worker, apply


def configuration():
    data = defaults("default")
    data["topology"] = deepcopy(bus().topology)
    data["hardware"].update(sync="sm",interface=r"\Device\NPF_{TEST}")
    data["modules"]["fixture-ai"] = dict(filter="off")
    return validate(data)


def typed_configuration():
    data = configuration()
    data["topology"]["channels"]["typed"] = [
        dict(id="default/encoder", kind="counter"),
        dict(id="default/temperature", kind="temperature"),
    ]
    return data


def change(data,path,value):
    from viewer.configuration import get_value
    return dict(path=path,base=get_value(data,path),value=value)


def test_existing_v4_configuration_gets_empty_typed_names(tmp_path, monkeypatch):
    path = tmp_path/"settings.json"
    monkeypatch.setattr("viewer.settings.settings_path", lambda: path)
    document = dict(version=4, revision=8, buses=[stored_bus(typed_configuration())])
    path.write_text(json.dumps(document), encoding="utf-8")
    store = Settings()
    profiles = BusSettings(store, "default").data["channels"]
    assert store.error == ""
    assert store.data["revision"] == 8
    assert profiles["default/encoder"] == profiles["default/temperature"] == {"name": ""}


@pytest.mark.parametrize("field,value", [("calibration", {}), ("engineering", {}), ("measurements", [])])
def test_typed_channels_reject_voltage_fields_in_configuration_and_preview(field, value):
    data = typed_configuration()
    ident = "default/encoder"
    data["channels"][ident] = {field: value}
    with pytest.raises(ValueError, match="只允许设置名称"):
        validate(data)
    checked = validate(typed_configuration())
    with pytest.raises(SettingError, match="不允许修改"):
        make_plan(checked, [change(checked, ["channels", ident, field], value)])


def test_typed_name_preview_checks_stable_id_and_compares_the_field():
    data = validate(typed_configuration())
    path = ["channels", "default/encoder", "name"]
    request = change(data, path, "编码器" * 40)
    unrelated = deepcopy(data)
    unrelated["channels"]["default/temperature"]["name"] = "温度"
    plan = make_plan(unrelated, [request], {"connection": "OP"})
    assert plan["mode"] == "live" and plan["changes"][0]["value"] == ("编码器" * 40)[:100]
    assert plan["config"]["channels"]["default/temperature"]["name"] == "温度"
    unrelated["channels"]["default/encoder"]["name"] = "另一页面"
    with pytest.raises(SettingError, match="其他页面"):
        make_plan(unrelated, [request])
    with pytest.raises(SettingError, match="不允许修改"):
        make_plan(data, [change(data, ["channels", "other/encoder", "name"], "其他总线")])


def test_single_field_merge_allows_unrelated_revision_but_rejects_same_field():
    initial = configuration()
    request = change(initial,["hardware","period_ms"],2)
    current = deepcopy(initial)
    current["startup"]["open_browser"] = False
    current["revision"] = 17
    plan = make_plan(current,[request],dict(connection="OP"))
    assert plan["config"]["hardware"]["period_ms"] == 2
    assert not plan["config"]["startup"]["open_browser"]
    current["hardware"]["period_ms"] = 3
    with pytest.raises(SettingError,match="其他页面"):
        make_plan(current,[request])


def test_dependencies_are_explicit_and_do_not_apply_unrelated_drafts():
    data = configuration()
    plan = make_plan(data,[change(data,["modules","fixture-ai","filter"],"fir60")],dict(connection="OP"))
    assert plan["mode"] == "reconnect"
    assert plan["config"]["hardware"]["sync"] == "freerun"
    assert plan["config"]["modules"]["fixture-ai"]["filter"] == "fir60"
    assert any(c["path"]==["hardware","sync"] and c["related"] for c in plan["changes"])
    assert plan["config"]["hardware"]["period_ms"] == 10


def test_software_tolerance_lists_required_module_watchdog_change():
    data = configuration()
    plan = make_plan(data,[change(data,["faults","duration_ms"],700)],dict(connection="OP"))
    assert plan["config"]["modules"]["fixture-ao"]["watchdog_ms"] == 750
    assert plan["mode"] == "reconnect"
    with pytest.raises(SettingError,match="至少"):
        make_plan(data,[change(data,["modules","fixture-ao","watchdog_ms"],100)])


def test_unrelated_switch_does_not_reconfigure_preserved_filter():
    data = configuration()
    data["modules"]["fixture-ai"]["filter"] = "current"
    plan = make_plan(data,[change(data,["startup","open_browser"],False)],dict(connection="OP"))
    assert len(plan["changes"]) == 1 and plan["mode"] == "live"


def test_discovered_modules_get_native_defaults_and_keep_saved_values():
    data = defaults()
    data["topology"] = deepcopy(bus().topology)
    discovered = validate(data)
    assert discovered["modules"] == {"fixture-ai": {"filter": "current"}, "fixture-ao": {"watchdog_ms": 600}}
    discovered["modules"]["fixture-ai"]["filter"] = "fir60"
    discovered["modules"]["fixture-ao"]["watchdog_ms"] = 900
    assert validate(discovered)["modules"] == discovered["modules"]


def test_native_boot_options_preserve_card_ids_and_settings():
    data = configuration()
    data["bridge"] = preset(data["topology"]["channels"], data["topology"]["fingerprint"], "legacy")
    cards = data["bridge"]["cards"]
    data["startup"]["auto_connect"] = True
    cards[0].update(start_on_boot=True, authorize_on_boot=True)
    checked = validate(data)
    assert checked["startup"]["auto_connect"]
    assert checked["bridge"]["cards"] == cards


def test_same_value_save_does_not_touch_disk_or_revision(tmp_path,monkeypatch):
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    store = Settings()
    data = configuration()
    document = deepcopy(store.data)
    document["buses"] = [stored_bus(data)]
    store.save(document,0)
    before = store.path.stat().st_mtime_ns
    revision = store.data["revision"]
    assert store.save(store.data,revision)["revision"] == revision
    assert store.path.stat().st_mtime_ns == before
    assert not store.path.with_suffix(".backup.json").exists()


def test_card_merge_retains_other_clients_boot_setting_and_rejects_conflict():
    data = configuration()
    baseline = preset(data["topology"]["channels"],data["topology"]["fingerprint"],"legacy")
    current, draft = deepcopy(baseline),deepcopy(baseline)
    current["cards"][0]["start_on_boot"] = True
    draft["cards"][0]["name"] = "编辑后的名称"
    merged = merge_cards(current,baseline,draft)
    assert merged["cards"][0]["start_on_boot"] and merged["cards"][0]["name"] == "编辑后的名称"
    current["cards"][0]["name"] = "他人修改"
    with pytest.raises(ValueError,match="其他页面"):
        merge_cards(current,baseline,draft)


def test_runtime_rejection_preserves_running_wave_and_period():
    worker = make_worker()
    assert apply(worker,"arm",channels=[1])["ok"]
    assert apply(worker,"wave",channel=1,shape="sine",peak=.5,frequency=20)["ok"]
    waveform = worker.wave[0]
    data = deepcopy(worker.settings)
    data["hardware"]["period_ms"] = 50
    with pytest.raises(ValueError,match="频率"):
        worker.runtime_config(data)
    assert worker.wave[0] is waveform and worker.period_ms == 10


def test_sensor_freerun_does_not_block_voltage_module_frame_sync():
    data = configuration()
    data["hardware"]["sync"] = "current"
    plan = make_plan(data,[change(data,["hardware","sync"],"sm")],
                     dict(connection="OP",hardware_details=[dict(kind="ai",supported_modes=3),
                          dict(kind="counter",supported_modes=1),dict(kind="temperature",supported_modes=1)]))
    assert plan["config"]["hardware"]["sync"] == "sm"


def test_parameter_poll_reads_without_writes_and_marks_actual_filter():
    hardware = bus()
    hardware.configure(configuration())
    calls = []
    for slave in hardware.master.slaves:
        slave.sdo_write = lambda *_args:calls.append("write")
    results = []
    for _ in range(24):
        result = hardware.parameter_poll_step()
        if result:
            results.append(result)
    assert not calls
    assert hardware.parameter_values["modules/fixture-ai/filter"] == "off"
    assert hardware.parameter_values["modules/fixture-ao/watchdog_ms"] == 600
    assert hardware.parameter_values["hardware/sync"] == "sm"
    assert results and all("time_ns" in r and "duration_ms" in r for r in results)


def service(tmp_path,monkeypatch,config=None):
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    obj = Service.__new__(Service)
    store = Settings()
    document = deepcopy(store.data)
    document["buses"] = [stored_bus(config if config is not None else configuration())]
    store.save(document,0)
    obj.settings = BusSettings(store,"default")
    obj.bus_id = "default"
    obj.manager = None
    obj.config_lock = asyncio.Lock()
    obj.status = dict(connection="OP",ready=True,period_ms=10,hardware_details=[],output_owners=["web"]*4,
                      topology=deepcopy(obj.settings.data["topology"]),interface=obj.settings.data["hardware"]["interface"])
    obj.calls = []
    obj.generation = 1
    obj.manual_lock = False
    obj.publish_intent = True
    obj.emergency_seq = 0
    obj.worker = SimpleNamespace(emergency=lambda:obj.emergency_seq+1)
    obj.operation = None
    from viewer.supervision import TaskHealth
    obj.task_health = TaskHealth()
    obj.service_error = ""
    obj.heartbeat = lambda:None
    obj.record_stop = lambda:None
    obj.journal = SimpleNamespace(log=lambda *args,**kwargs:None)
    async def stop(_reason,**_options):
        obj.calls.append("stop_bridge")
    obj.bridge = SimpleNamespace(status=lambda:dict(cards=[]),cards={},config=deepcopy(obj.settings.data["bridge"]),stop=stop)
    async def request(action,args):
        obj.calls.append(action)
        if action == "runtime_config":
            return dict(obj.status,period_ms=args["config"]["hardware"]["period_ms"])
        if action == "disconnect":
            return dict(obj.status,connection="DISCONNECTED")
        return dict(obj.status,connection="OP")
    obj.bridge_request = request
    return obj


def test_typed_names_save_during_live_publication_without_worker_commands(tmp_path, monkeypatch):
    data = typed_configuration()
    data["bridge"] = preset(data["topology"]["channels"], data["topology"]["fingerprint"], "legacy")
    obj = service(tmp_path, monkeypatch, data)
    card_config = obj.bridge.config["cards"][0]
    obj.bridge.cards[card_config["id"]] = SimpleNamespace(config=card_config)
    obj.bridge.status = lambda: dict(cards=[card_config])
    obj.status.update(targets=[0.5, 0, 0, 0], connection_epoch="existing-epoch")
    obj.hub = obj.controller = obj.recording = obj.last_recording = obj.record_error = obj.nic = None
    obj.viewer_drops, obj.timing_summary = {}, {}
    paths = [["channels", ident, "name"] for ident in ("default/encoder", "default/temperature")]
    request = [change(obj.settings.data, path, name) for path, name in zip(paths, ("进给轴", "入口温度"))]
    plan = obj.settings_plan(request)
    obj.journal = Journal(tmp_path/"diagnostics")
    try:
        saved = asyncio.run(obj.apply_settings(request, plan["changes"]))
        status = obj.status_for("reader")
    finally:
        obj.journal.close()
    reloaded = BusSettings(Settings(), "default").data
    assert saved["mode"] == "live" and reloaded == saved["config"]
    assert status["channel_profiles"]["default/encoder"] == {"name": "进给轴"}
    assert status["channel_profiles"]["default/temperature"] == {"name": "入口温度"}
    assert status["connection_epoch"] == "existing-epoch" and status["targets"] == [0.5, 0, 0, 0]
    assert obj.bridge.cards[card_config["id"]].config is card_config
    assert obj.calls == [] and obj.publish_intent and obj.operation is None


def test_topology_confirmation_preserves_name_saved_during_review(tmp_path, monkeypatch):
    obj = service(tmp_path, monkeypatch, typed_configuration())
    obj.status["connection"] = "REVIEW"
    worker_config = deepcopy(obj.settings.data)
    worker_config["topology"]["confirmed"] = True
    manager = BusManager.__new__(BusManager)
    manager.lock = asyncio.Lock()
    manager.runtimes = {"default": obj}

    async def request(action, args):
        assert action == "confirm_topology"
        assert args["fingerprint"] == worker_config["topology"]["fingerprint"]
        assert args["config"]["channels"]["default/encoder"]["name"]=="送料轴"
        return dict(bus_config=deepcopy(args["config"]))
    obj.bridge_request = request

    async def review():
        changes = [change(obj.settings.data, ["channels", "default/encoder", "name"], "送料轴")]
        await obj.apply_settings(changes, obj.settings_plan(changes)["changes"])
        return await manager.manage_command("confirm_topology", {
            "bus_id": "default", "fingerprint": worker_config["topology"]["fingerprint"],
        }, "manager")

    saved = asyncio.run(review())["config"]
    assert saved["topology"]["confirmed"]
    assert saved["channels"]["default/encoder"] == {"name": "送料轴"}
    assert BusSettings(Settings(), "default").data == saved


def test_noop_does_not_send_worker_command(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","period_ms"],10)]
    plan = obj.settings_plan(request)
    revision = obj.settings.data["revision"]
    result = asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert result["noop"] and obj.calls == [] and obj.settings.data["revision"] == revision


def test_startup_option_saves_without_global_operation_or_worker_command(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data, ["startup", "open_browser"], False)]
    plan = obj.settings_plan(request)
    saved = asyncio.run(obj.apply_settings(request, plan["changes"]))
    assert not saved["config"]["startup"]["open_browser"]
    assert not Settings().data["startup"]["open_browser"]
    assert obj.operation is None and not obj.calls


def test_live_apply_changes_only_requested_parameter(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","period_ms"],2)]
    plan = obj.settings_plan(request)
    result = asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert result["config"]["hardware"]["period_ms"] == 2
    assert obj.calls == ["runtime_config"] and not obj.manual_lock


def test_reconnect_zeroes_and_revokes_publication_before_applying(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","sync"],"dc")]
    plan = obj.settings_plan(request)
    asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert obj.calls == ["stop_bridge","zero","disconnect","configure","connect"]
    assert obj.manual_lock and not obj.publish_intent
    assert obj.settings.data["hardware"]["sync"] == "dc"


def test_hardware_edit_does_not_commit_when_reconnect_requires_review(tmp_path,monkeypatch):
    obj=service(tmp_path,monkeypatch)
    request=[change(obj.settings.data,["hardware","sync"],"dc")]
    plan=obj.settings_plan(request)
    original=obj.bridge_request
    async def review(action,args):
        answer=await original(action,args)
        if action=="connect":
            return dict(connection="REVIEW",topology={"issues":["从站 5：SDO 0x1A04:02 读取失败"]})
        return answer
    obj.bridge_request=review
    with pytest.raises(SettingError,match="0x1A04:02"):
        asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert obj.settings.data["hardware"]["sync"]=="sm" and obj.operation["state"]=="failed"
    assert obj.calls[-2:]==["disconnect","configure"] and obj.manual_lock


def test_unapproved_dependency_never_touches_worker(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["faults","duration_ms"],700)]
    with pytest.raises(SettingError,match="关联"):
        asyncio.run(obj.apply_settings(request,request))
    assert not obj.calls


def test_failed_persistence_rolls_back_live_runtime(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","period_ms"],2)]
    plan = obj.settings_plan(request)
    before = deepcopy(obj.settings.data)
    monkeypatch.setattr(obj.settings,"save",lambda *_args:(_ for _ in ()).throw(OSError("磁盘写入失败")))
    with pytest.raises(SettingError,match="磁盘"):
        asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert obj.calls == ["runtime_config","runtime_config"] and obj.settings.data == before


def test_global_zero_during_reconnect_cancels_configuration_commit(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","sync"],"dc")]
    plan = obj.settings_plan(request)
    original = obj.bridge_request
    async def interrupted(action,args):
        result = await original(action,args)
        if action == "connect":
            obj.critical_zero()
        return result
    obj.bridge_request = interrupted
    with pytest.raises(SettingError,match="清零"):
        asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert obj.settings.data["hardware"]["sync"] == "sm"
    assert obj.calls[-2:] == ["disconnect","configure"] and obj.manual_lock


def test_current_mode_noop_and_unsupported_sync_rejected_before_hardware():
    data = configuration()
    data["hardware"]["sync"] = "current"
    request = [change(data,["hardware","sync"],"current")]
    status = dict(connection="OP",parameter_readback=dict(values={"hardware/sync":"sm"}))
    assert make_plan(data,request,status)["noop"]
    status["hardware_details"] = [dict(name="测试模块",supported_modes=3)]
    with pytest.raises(SettingError,match="不支持"):
        make_plan(data,[change(data,["hardware","sync"],"dc")],status)


def test_parent_child_changes_cannot_silently_override_each_other():
    data = configuration()
    ident = data["topology"]["channels"]["ai"][0]["id"]
    with pytest.raises(SettingError,match="重复"):
        make_plan(data,[change(data,["channels",ident,"calibration"],dict(enabled=False,gain=2,offset=0)),change(data,["channels",ident,"calibration","gain"],3)])


def test_tcp_saved_parameter_keeps_newer_boot_option_and_active_card_reference(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    data = deepcopy(obj.settings.data)
    data["bridge"] = preset(data["topology"]["channels"],data["topology"]["fingerprint"],"legacy")
    obj.settings.save(data,data["revision"])
    ident = data["bridge"]["cards"][0]["id"]
    card = SimpleNamespace(config={})
    obj.bridge.cards[ident] = card
    obj.set_bridge_configuration(obj.settings.data["bridge"])
    stale = deepcopy(obj.bridge.config)
    request = [change(obj.settings.data,["bridge","cards",ident,"start_on_boot"],True)]
    plan = obj.settings_plan(request)
    asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert card.config is next(c for c in obj.bridge.config["cards"] if c["id"]==ident)
    asyncio.run(obj.persist_bridge(stale,updates={ident:{"saved_divider":1234}}))
    saved = next(c for c in obj.settings.data["bridge"]["cards"] if c["id"]==ident)
    assert saved["start_on_boot"] and saved["saved_divider"] == 1234
    assert card.config["saved_divider"] == 1234
    assert card.config is next(c for c in obj.bridge.config["cards"] if c["id"]==ident)


def test_service_card_save_merges_metadata_under_configuration_lock(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    monkeypatch.setattr("viewer.server.local_addresses",lambda:["127.0.0.1"])
    data = deepcopy(obj.settings.data)
    data["bridge"] = preset(data["topology"]["channels"],data["topology"]["fingerprint"],"legacy")
    obj.settings.save(data,data["revision"])
    baseline = deepcopy(obj.settings.data["bridge"])
    incoming = deepcopy(baseline)
    incoming["cards"][0]["name"] = "只改名称"
    changed = deepcopy(obj.settings.data)
    changed["bridge"]["cards"][0]["start_on_boot"] = True
    obj.settings.save(changed,changed["revision"])
    saved = asyncio.run(obj.save_bridge(incoming,base=baseline))
    assert saved["cards"][0]["start_on_boot"] and saved["cards"][0]["name"] == "只改名称"


def test_invalid_approved_plan_has_no_side_effect(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    request = [change(obj.settings.data,["hardware","period_ms"],2)]
    with pytest.raises(SettingError,match="格式"):
        asyncio.run(obj.apply_settings(request,[None]))
    assert not obj.calls


def test_login_registry_failure_stays_on_the_setting(tmp_path,monkeypatch):
    obj = service(tmp_path,monkeypatch)
    monkeypatch.setattr("viewer.server.set_login",lambda *_args:(_ for _ in ()).throw(OSError("启动项写入被拒绝")))
    request = [change(obj.settings.data,["startup","login"],True)]
    plan = obj.settings_plan(request)
    with pytest.raises(SettingError,match="被拒绝"):
        asyncio.run(obj.apply_settings(request,plan["changes"]))
    assert obj.operation is None
    assert not obj.settings.data["startup"]["login"]
    assert not obj.calls
