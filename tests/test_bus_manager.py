import asyncio
from types import SimpleNamespace

import pytest

from viewer.buses import BusManager


def zero_status(ident):
    return dict(bus_id=ident, run_id="run", connection_epoch="epoch", connection="OP",
                channels={"ao":[{"id":"AO1"},{"id":"AO2"}]}, manual_zero_channels=["AO1","AO2"],
                output_owners=["locked","locked"], targets=[0,0], zero_interlock_pending=False,
                zero="confirmed", wkc=3, expected_wkc=3, safety_receipt=dict(
                    kind="zero_request", state="acknowledged", requested=[0.,0.], wkc=3))


def test_global_zero_revokes_every_lease_before_waiting_for_acknowledgements():
    actions = []
    manager = BusManager.__new__(BusManager)
    def runtime(name, fail=False):
        async def stop(reason,**options):
            assert options["emergency"]
            actions.append((name,"stop"))
        async def request(action,args):
            assert actions[:2] == [("A","revoke"),("B","revoke")]
            if fail:
                raise TimeoutError("测试回执超时")
            return zero_status(name)
        return SimpleNamespace(critical_zero=lambda:actions.append((name,"revoke")),
                               worker=SimpleNamespace(current_scope=("run",name,"epoch")),
                               bridge=SimpleNamespace(stop=stop),bridge_request=request,status={})
    manager.runtimes = {"A":runtime("A"),"B":runtime("B",True)}
    result = asyncio.run(manager.manage_command("zero",{},"manager"))
    assert result["bus_results"][0]["ok"]
    assert not result["bus_results"][1]["ok"]
    assert result["bus_results"][1]["zero"] == "输出状态无法确认"


@pytest.mark.parametrize("changed", [
    {"bus_id":"other"}, {"connection_epoch":"other"}, {"run_id":"other"}, {"connection":"FAULT"},
    {"zero_interlock_pending":True}, {"wkc":-1}, {"output_owners":["locked","web"]},
    {"manual_zero_channels":["AO1"]}, {"targets":[0,.5]}, {"targets":[False,False]},
    {"safety_receipt":None},
    {"safety_receipt":{"kind":"fault_policy","state":"acknowledged","wkc":3,"requested":[0,0]}},
    {"safety_receipt":{"kind":"zero_request","state":"unknown","wkc":3,"requested":[0,0]}},
    {"safety_receipt":{"kind":"zero_request","state":"acknowledged","wkc":3,"requested":[0]}},
    {"safety_receipt":{"kind":"zero_request","state":"acknowledged","wkc":3,"requested":[0,.5]}},
])
def test_zero_confirmation_needs_this_epoch_and_all_zero_targets(changed):
    from viewer.buses import confirmed_zero
    runtime = SimpleNamespace(worker=SimpleNamespace(current_scope=("run","A","epoch")))
    assert confirmed_zero(runtime, "A", zero_status("A"))
    assert not confirmed_zero(runtime, "A", dict(zero_status("A"), **changed))


def test_physical_interface_cannot_be_assigned_to_two_buses():
    manager = BusManager.__new__(BusManager)
    manager.runtimes = {"a":SimpleNamespace(settings=SimpleNamespace(data={"hardware":{"interface":"NPF-A"}}))}
    manager.check_interface("a","npf-a")
    with pytest.raises(ValueError,match="另一条总线"):
        manager.check_interface("b","npf-a")


@pytest.mark.parametrize("save_failure",[False,True])
def test_import_closes_old_runtimes_before_replacing_settings_and_restores_after_failure(tmp_path,monkeypatch,save_failure):
    from copy import deepcopy
    from viewer.settings import Settings,bus_defaults
    monkeypatch.setattr("viewer.settings.settings_path",lambda:tmp_path/"settings.json")
    manager=BusManager.__new__(BusManager)
    manager.closing=False
    manager.settings=Settings()
    old=manager.settings.data["buses"][0]["id"]
    manager.lock=asyncio.Lock()
    manager.controller="manager"
    manager.tasks={}
    actions=[]
    async def request(*_args):
        actions.append("disconnect")
    manager.runtimes={old:SimpleNamespace(bridge_request=request)}
    async def command(*_args):
        actions.append("zero")
    manager.manage_command=command
    async def close(ident):
        assert manager.settings.data["buses"][0]["id"]==old
        actions.append("close")
    manager.close_runtime=close
    def add(ident):
        runtime=SimpleNamespace(manual_lock=False)
        manager.runtimes[ident]=runtime
        return runtime
    manager.add_runtime=add
    manager.start_runtime=lambda runtime:actions.append("start")
    document=deepcopy(manager.settings.data)
    document["buses"]=[bus_defaults("replacement","新总线")]
    if save_failure:
        def fail(*_args):raise OSError("测试写盘失败")
        manager.settings.save=fail
        with pytest.raises(OSError,match="写盘失败"):
            asyncio.run(manager.import_configuration(document,0))
    else:
        asyncio.run(manager.import_configuration(document,0))
    assert actions==["zero","disconnect","close","start"]
    assert set(manager.runtimes)=={old if save_failure else "replacement"}
    assert all(r.manual_lock for r in manager.runtimes.values())
