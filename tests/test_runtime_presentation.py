"""旧页面用真实前端函数验证 P1 周期覆盖、回读过期与显式维护操作。"""
import json
from pathlib import Path
import shutil
import subprocess

import pytest


def run_js(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("此项需要 Node.js")
    prelude = """
const fs=require('node:fs'), vm=require('node:vm'), assert=require('node:assert/strict');
const c=vm.createContext({assert});
for(const name of ['settings','diagnostics'])
  vm.runInContext(fs.readFileSync('viewer/static/'+name+'.js','utf8'),c);
"""
    test_script = json.dumps("(async()=>{"+body+"})()")
    script = prelude + f"vm.runInContext({test_script},c).catch(e=>{{console.error(e);process.exitCode=1}});"
    result = subprocess.run([node, "-e", script], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stdout + result.stderr


def test_fragment_preserves_true_gaps_and_distinguishes_decimation():
    run_js(r"""
const row=(seq,time,interval=1)=>[time,interval,.3,1,10,10,4,"run","bus","epoch",seq];
const coverage={expected_cycles:1001,received_cycles:1001,missing_ranges:[],known_missing_cycles:0,anchor_present:true};
const event={fragment_state:"complete",coverage,before:{rows:[row(1,0),row(250,249)]},after:{rows:[row(1001,1000)]}};
let r=faultFragmentData(event);
assert.deepEqual(r.data[1],[1,1,1]);
assert.match(r.caption,/应有 1001 周期 · 实收 1001 周期/);
assert.match(r.caption,/3 个显示样本/);
event.fragment_state="missing";coverage.missing_ranges=[[3,6]];coverage.received_cycles=997;coverage.known_missing_cycles=4;
r=faultFragmentData(event);assert.deepEqual(r.data[1],[1,null,1,1]);assert.match(r.caption,/缺失 4 周期（序号 3–6）/);
event.before.rows.push([200,null,null,null,null,null,4,"run","bus","epoch",null]);
assert.deepEqual(faultFragmentData(event).data[1],[1,null,1,1]); // 已有后端断点不重复添加。
event.before.rows=[row(1,0)];event.after.rows=[row(2,5,5)];coverage.missing_ranges=[];
assert.deepEqual(faultFragmentData(event).data[1],[1,null,5]);
for(const [state,label] of [["incomplete","未完成"],["expired","已过期"],["collecting","采集中"]]){
  assert.ok(faultFragmentData({fragment_state:state,coverage:{expected_cycles:null,received_cycles:0}}).caption.includes(label));
}
const sameTime=faultFragmentData({before:{rows:[row(1,0),row(2,0)]},after:{rows:[row(2,0)]}});
assert.equal(sameTime.data[0].length,2);
const scheduled=faultFragmentData({fragment_state:"missing",before:{rows:[row(1,0),row(2,2)]},
  coverage:{expected_cycles:2,received_cycles:2,missing_ranges:[],schedule_status:"missing",expected_scheduled_slots:3,
  missed_scheduled_slots:1,schedule_gaps:[{previous_cycle_seq:1,next_cycle_seq:2,missed_slots:1}]}});
assert.deepEqual(scheduled.data[1],[1,null,1]);assert.match(scheduled.caption,/应有 2 周期 · 实收 2 周期/);
assert.match(scheduled.caption,/应有计划时隙 3 · 调度漏期 1 个时隙/);assert.doesNotMatch(scheduled.caption,/已确认缺失/);
""")


def test_esc_counter_labels_include_unknown_saturation_and_possible_reset():
    run_js(r"""
const row=(name,register,value,other={})=>({name,register,value,port:null,availability:"supported",...other});
const slave={fields:{errors:{time_ns:1000},lost_link:{status:"error",last_success_ns:1000},watchdog:{time_ns:2000}},
  process_data_watchdog_status:"active_or_disabled",
  counter_changes:{errors:[
    row("invalid_frame",768,1,{port:0,delta:1,previous:0}),
    row("rx_error",769,null,{port:0,availability:"unknown"}),
    row("forwarded_rx_error",776,255,{port:0,saturated:true,minimum_delta:2}),
    row("processing_unit_error",780,4,{previous:250,reset_suspected:true}),row("pdi0_error",781,null,{availability:"unsupported"})],
  watchdog:[row("process_data_watchdog",1090,0),row("pdi0_watchdog",1091,0)]}};
const text=escDiagnosticLines(slave).join("\n");
for(const expected of ["无效帧 1","接收错误 支持状态未知","转发错误 255（已饱和","至少增加 2","读数下降，可能已复位","PDI 接口错误 未实现",
  "链路中断计数 · 读取失败","过程数据看门狗超时","PDI 看门狗超时","运行中或已禁用"])assert.ok(text.includes(expected),expected);
const old=escDiagnosticLines({errors:Array(14).fill(0),lost_link:[0,0,0,0],watchdog:[0,255,3,2]}).join("\n");
assert.match(old,/过程数据看门狗超时 3/);assert.match(old,/看门狗状态 · 已超时/);assert.match(old,/历史原始回读/);
""")


def test_stale_readback_keeps_last_success_and_cannot_become_a_mismatch():
    run_js(r"""
const key="modules/rtd/sensor_types",path=["modules","rtd","sensor_types",1];
const field={last_success_ns:3e9,last_success_value:[1,2],value:[1,2],status:"ok"};
const state={parameter_readback:{connected:true,fields:{[key]:field},values:{[key]:[1,2]}},sampleAvailability:"live"};
assert.equal(settingReadback(state,path).value,2);
field.polling={status:"needs_maintenance",value:null};field.freshness="expired";
let value=settingReadback(state,path);
assert.equal(value.value,undefined);assert.equal(value.lastValue,2);assert.equal(value.lastNs,3e9);
const text=readbackNotice(value,String);assert.match(text,/人工零输出维护/);assert.match(text,/上次成功值 2/);assert.match(text,/3\.000 s/);
field.polling={status:"deferred",last_success_value:[3,4],last_success_ns:4e9};
assert.equal(settingReadback(state,path).lastValue,4);
state.parameter_readback.fields[key]={status:"error",error:"TimeoutError",last_success_value:[1,2],last_success_ns:3e9};
assert.match(readbackNotice(settingReadback(state,path),String),/TimeoutError.*上次成功值 2/);
state.parameter_readback.connected=false;
assert.equal(settingReadback(state,path).status,"offline");assert.equal(settingReadback(state,path).value,undefined);
state.parameter_readback.connected=true;
state.hardware_details=[{kind:"ai"},{kind:"ao"}];
state.parameter_readback.values["hardware/sync"]="sm";
state.parameter_readback.fields["ai/sync"]={status:"ok",last_success_ns:2e9};
state.parameter_readback.fields["ao/sync"]={polling:{status:"needs_maintenance",last_success_ns:5e9}};
const sync=settingReadback(state,["hardware","sync"]);
assert.equal(sync.value,undefined);assert.equal(sync.lastValue,"sm");assert.equal(sync.lastNs,2e9);
""")


def test_maintenance_needs_current_bus_and_explicit_confirmation_for_each_access():
    run_js(r"""
const make=()=>({children:[],append(...nodes){this.children.push(...nodes);},setAttribute(){}});
globalThis.document={createElement:make};
const calls=[],messages=[],panel=Object.create(SettingsPanel.prototype);
panel.state={bus_id:"a",bus_name:"台架",connection_epoch:"epoch-1",connection:"OP",ready:true,
  parameter_readback:{fields:{key:{polling:{status:"needs_maintenance"}}}},diagnostic:{needs_maintenance:0}};
panel.managed=()=>true;panel.notify=(message)=>messages.push(message);
panel.send=async(...args)=>{calls.push(args);return {maintenance:{protection:{state:"acknowledged"},readback:{status:"partial"}}};};
panel.buildMaintenance(make());const ui=panel.maintenance;
assert.equal(calls.length,0);assert.equal(ui.buttons.parameter.hidden,false);assert.equal(ui.buttons.diagnostic.hidden,true);
ui.buttons.parameter.onclick();assert.match(ui.note.textContent,/停止输出任务及桥接发布/);assert.equal(calls.length,0);
ui.cancel.onclick();await ui.apply.onclick();assert.equal(calls.length,0);
ui.buttons.parameter.onclick();panel.state.connection_epoch="epoch-2";await ui.apply.onclick();assert.equal(calls.length,0);
ui.buttons.parameter.onclick();await ui.apply.onclick();assert.deepEqual(calls,[["maintenance_read",{target:"parameter"}]]);
assert.match(messages[0],/部分读数/);await ui.apply.onclick();assert.equal(calls.length,1);
panel.state.parameter_readback.fields.key={polling:{status:"partial",maintenance_pending:true}};
panel.paintMaintenance();assert.equal(ui.buttons.parameter.hidden,false);
panel.managed=()=>false;panel.paintMaintenance();assert.equal(ui.buttons.parameter.disabled,true);
""")
