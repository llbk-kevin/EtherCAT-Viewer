"""用网页实际公共函数核对模块图、来源、读数和失效状态。"""
import shutil
import json
import subprocess
from pathlib import Path

import pytest
from viewer.topology import PRODUCTS


ROOT = Path(__file__).resolve().parents[1]


def run_ui(checks):
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js 验证网页模块显示")
    script = """
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const document={querySelectorAll:()=>[],createElement:tag=>({
  tag,replaceWith(other){this.replacement=other;}
})};
const code=fs.readFileSync("viewer/static/ui.js","utf8");
vm.runInNewContext(code+"\\n"+fs.readFileSync(0,"utf8"),{document,assert,fs});
"""
    subprocess.run([node, "-e", script], cwd=ROOT, input=checks, encoding="utf-8",
                   check=True, timeout=10)


def test_product_images_and_descriptions():
    models = [entry[0] for entry in PRODUCTS.values()]
    run_ui("const supported="+json.dumps(models)+";"+"""
assert.deepEqual(Object.keys(modulePresentation).sort(),supported.sort());
for(const name of supported){
  const image=modulePicture(name);
  assert.equal(image.tag,"img");
  assert.equal(fs.existsSync("viewer"+image.src),true);
  assert.equal(fs.readFileSync("viewer"+image.src).subarray(0,8).toString('hex'),'89504e470d0a1a0a');
  image.onerror();
  assert.match(image.replacement.className,/module-picture/);
  assert.equal(image.replacement.textContent,"暂无产品图");
}
assert.match(modulePresentation.EL4134.description,/4 路电压输出/);
assert.equal(modulePicture("未知型号").textContent,"暂无产品图");
""")


def test_al_state_distinguishes_unknown_preop_and_error_bit():
    run_ui("""
assert.equal(ethercatStateText(null),"状态未回读");
assert.equal(ethercatStateText(undefined),"状态未回读");
assert.equal(ethercatStateText("0x12"),"预运行 PREOP · 错误标志");
assert.equal(ethercatStateText(8),"运行 OP");
assert.equal(ethercatStateText("0x04"),"安全运行 SAFEOP");
assert.equal(ethercatStateText("bad"),"状态无法解析");
""")


def test_bridge_stop_summary_preserves_other_owners_and_deduplicates_channels():
    run_ui("""
assert.equal(bridgeStopSummary({}),"已停止监听");
assert.equal(bridgeStopSummary({card_stop:{zero_confirmed:[],unaffected:[{channel_id:"a",owner:"web",target:0.75}]}}),"已停止监听；1 路由其他控制方保持");
assert.equal(bridgeStopSummary({card_stops:[{zero_confirmed:["b"],unaffected:[]},{zero_confirmed:["b"],unaffected:[{channel_id:"a"}]}]}),"已停止监听；1 路零目标已获回执；1 路由其他控制方保持");
""")


def test_channel_labels_keep_origin_and_count_unit():
    run_ui("""
const source={id:"module:CNT1",kind:"counter",channel:1,label:"耦合器 2 / EL5152 槽位 1 / CNT1"};
assert.equal(channelDisplayName(source),"计数 1");
assert.equal(channelDisplayName(source,{[source.id]:{name:"卷轴"}}),"卷轴");
assert.equal(channelOrigin(source,"测试总线"),"测试总线 / 耦合器 2 / EL5152 槽位 1 / CNT1");
assert.equal(channelOrigin({...source,label:"测试总线／"+source.label},"测试总线"),channelOrigin(source,"测试总线"));
assert.equal(unitDisplay("count"),"计数");
""")


def test_encoder_auxiliary_data_and_temperature_precision():
    run_ui("""
const encoder={kind:"counter",unit:"count",valid:true,value:0,period_ns:1250,flags:{input_b:false}};
assert.equal(typedReading(encoder,encoder),"0 计数");
assert.equal(pulsePeriod(1250),"1.25 μs");
assert.equal(pulsePeriod(100),"100 ns");
assert.equal(pulsePeriod(2500000),"2.5 ms");
assert.equal(pulsePeriod(1500000000),"1.5 s");
assert.match(typedMeasurements(encoder),/脉冲周期 1.25 μs · B 低/);
assert.doesNotMatch(typedMeasurements(encoder),/A 低/);
const temperature={kind:"temperature",unit:"°C",value:-12.25,valid:true};
assert.equal(typedReading(temperature,temperature),"-12.3 °C");
assert.equal(typedReading({...temperature,resolution:0.01},temperature),"-12.25 °C");
""")


def test_failed_stale_offline_and_absent_readings():
    run_ui("""
const cached={kind:"counter",unit:"count",valid:true,value:100,period_ns:25000,flags:{input_a:true}};
for(const state of ["stale","offline","waiting"]){
  assert.equal(channelStatus(cached,state).kind,state);
  assert.equal(typedReading(cached,cached,state),"—");
  assert.equal(typedMeasurements(cached,state),"");
}
const alarm={...cached,valid:false,flags:{open_circuit:true}};
assert.equal(channelStatus(alarm).kind,"alarm");
assert.match(typedStatus(alarm),/探头断线/);
assert.equal(typedReading(alarm,cached),"—");
assert.equal(typedMeasurements(alarm),"");
assert.equal(channelStatus().kind,"waiting");
assert.equal(channelStatus({...cached,value:null}).kind,"alarm");
assert.equal(channelStatus(cached).kind,"normal");
""")


def test_typed_parameter_readback_maps_pair_and_discards_stale_values():
    run_ui("""
const key="modules/m/sensor_types",path=["modules","m","sensor_types","1"];
const Panel=eval(fs.readFileSync("viewer/static/settings.js","utf8")+";SettingsPanel");
const panel=Object.create(Panel.prototype);
panel.state={sampleAvailability:"live",parameter_readback:{connected:true,values:{[key]:[0,3]},fields:{}}};
assert.equal(panel.readback(path).value,3);
panel.state.parameter_readback.fields[key]={error:"设备读取失败"};
assert.equal(panel.readback(path).value,undefined);
assert.equal(panel.readback(path).error,"设备读取失败");
delete panel.state.parameter_readback.fields[key];
panel.state.sampleAvailability="stale";
assert.equal(panel.readback(path).value,undefined);
""")
