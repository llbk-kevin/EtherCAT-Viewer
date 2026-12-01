"""验证类型化图表与诊断文案，保留原始数据精度和历史来源。"""
import shutil
import subprocess
from pathlib import Path

import pytest


def run_js(body):
    node = shutil.which('node')
    if not node:
        pytest.skip('需要 Node.js')
    script = "const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');const c={};" \
        "for(const file of ['charts','diagnostics','bridge'])vm.runInNewContext(fs.readFileSync('viewer/static/'+file+'.js','utf8'),c);\n" + body
    result = subprocess.run([node,'-e',script],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True,encoding='utf-8')
    assert result.returncode == 0, result.stdout+result.stderr


def test_counter_and_temperature_ranges_do_not_use_voltage_zero_baseline():
    run_js(r"""
assert.deepEqual([...c.channelPlotRange('counter',2147483646,2147483647)],[2147483645,2147483648]);
assert.deepEqual([...c.channelPlotRange('counter',-3,-3)],[-4,-2]);
assert.deepEqual([...c.channelPlotRange('temperature',23.5,23.5)],[23,24]);
assert.deepEqual([...c.channelAxisValues('counter',[-1,-.5,0,1])],['-1','','0','1']);
assert.deepEqual([...c.channelAxisValues('temperature',[0,1],false)],['','']);
""")


def test_typed_samples_and_invalid_gaps_preserve_integer_values():
    run_js(r"""
const rows=[{x:0,seq:1,session:1,values:[2147483647]},{x:1,seq:2,session:1,values:[null]},{x:2,seq:3,session:1,values:[-2147483648]}];
assert.deepEqual([...c.plotData(rows,0,2,100,0)[1]],[2147483647,null,-2147483648]);
""")


def test_parameter_details_resolve_new_models_without_old_identifier_assumptions():
    run_js(r"""
const event={devices:[{module_id:'uuid',label:'总线 A／耦合器 2／EL3202'}],expected:0,parameter:{path:'modules/uuid/sensor_types/1',value:2}};
let text=c.parameterEventLines(event).join('\n');
assert.match(text,/耦合器 2／EL3202 · 通道 2 · 探头类型 · 期望：Pt100/);
assert.match(text,/实际回读：Pt1000/);assert.doesNotMatch(text,/失联策略/);
event.parameter={path:'modules/uuid/counter_modes/0',error:'TimeoutError',last_success_value:'encoder'};
text=c.parameterEventLines(event).join('\n');assert.match(text,/计数工作模式/);assert.match(text,/最后成功值：增量编码器/);
event.devices=[];event.parameter={path:'modules/old-identity/custom_parameter',value:12};
text=c.parameterEventLines(event).join('\n');assert.match(text,/modules\/old-identity\/custom_parameter/);assert.match(text,/参数 custom_parameter/);
""")


def test_bridge_summary_counts_only_mapped_typed_channels():
    run_js(r"""
const card={profile:'extended',ai:[null],ao:[],typed:['t1','c2']};
const catalog={typed:[{id:'t1',kind:'temperature'},{id:'c1',kind:'counter'},{id:'c2',kind:'counter'}]};
assert.match(c.bridgeChannelSummary(card,catalog),/1 计数 \/ 1 温度/);
card.profile='legacy';assert.doesNotMatch(c.bridgeChannelSummary(card,catalog),/温度/);
""")
