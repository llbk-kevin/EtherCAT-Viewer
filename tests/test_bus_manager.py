import asyncio
from types import SimpleNamespace

import pytest

from viewer.buses import BusManager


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
            return {"zero":"confirmed"}
        return SimpleNamespace(critical_zero=lambda:actions.append((name,"revoke")),
                               bridge=SimpleNamespace(stop=stop),bridge_request=request,status={})
    manager.runtimes = {"A":runtime("A"),"B":runtime("B",True)}
    result = asyncio.run(manager.manage_command("zero",{},"manager"))
    assert result["bus_results"][0]["ok"]
    assert not result["bus_results"][1]["ok"]
    assert result["bus_results"][1]["zero"] == "输出状态无法确认"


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
