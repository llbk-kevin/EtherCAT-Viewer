<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useViewerStore } from '../../stores/viewer'
import TimePlot from '../TimePlot.vue'
import {deviceName,escLines,fragmentData,fragmentLabels,type FaultEvent} from './model'
import { alarms } from '../../lib/presentation'
import { receiptState } from '../../lib/output'
function describe(flags: string[] = []) { return flags.map(key=>alarms[key] || key).join('、') }
function wallTime(event: FaultEvent, ns?: number) {
  if (ns == null || event.occurred_ns == null) return '未知'
  return new Date(event.time_ms + (ns - event.occurred_ns) / 1e6).toLocaleString()
}
const props=defineProps<{event:FaultEvent;generation:string|number;epoch:number;visible:boolean;allBuses?:boolean}>(),store=useViewerStore()
const opened=ref(false),loading=ref(false),error=ref(''),detail=ref<FaultEvent|null>(null),revision=ref<number|null>(null),range=ref<[number,number]|null>(null)
const fragment=computed(()=>detail.value?fragmentData(detail.value):null)
const fragmentRange=computed<[number,number]>(()=>{const xs=fragment.value?.data[0]||[];return range.value||[xs[0]??0,Math.max((xs[0]??0)+.001,xs[xs.length-1]??0)]})
async function load(force=false) {
  if (!opened.value || loading.value || (!force && revision.value===props.event.revision)) return
  const epoch=props.epoch, generation=props.generation, requestedRevision=props.event.revision
  loading.value=true
  error.value=''
  try {
    const params=new URLSearchParams({generation:String(generation),scope:props.allBuses?'all':'bus'})
    const result=await store.get<{generation:string|number;event:FaultEvent}>(
      '/api/events/'+encodeURIComponent(props.event.event_id)+'?'+params)
    if (props.epoch!==epoch || props.generation!==generation) return
    if (result.generation!==generation || result.event.event_id!==props.event.event_id) {
      error.value='记录已更新，请刷新事件列表。'
      return
    }
    detail.value=result.event
    revision.value=requestedRevision
  } catch (failure) {
    if (props.epoch===epoch) error.value='事件详情加载失败，请重试。'+String(failure)
  } finally {
    loading.value=false
    if (props.visible && opened.value && !error.value && revision.value!==props.event.revision)
      queueMicrotask(()=>load())
  }
}
watch(()=>props.event.revision,()=>load());watch(()=>props.visible,visible=>{if(visible)load()})
function toggle(e:Event){opened.value=(e.target as HTMLDetailsElement).open;if(opened.value)load()}
function parameterLines(event:FaultEvent){const param=event.parameter;if(!param)return [];const path=String(param.path||''),parts=path.split('/'),device=(event.devices||[]).find((d:any)=>(d.module_id||d.id)===parts[1]),key=parts[0]==='modules'?parts[2]:parts[0]==='hardware'?parts[1]:parts[0]==='faults'?'policy':parts.at(-1);const labels:any={filter:'输入滤波',watchdog_ms:'硬件看门狗',sync:'同步模式',sensor_types:'探头类型',wire_modes:'接线制',counter_modes:'计数工作模式',policy:'失联策略',period_ms:'通信周期',receive_timeout_us:'收包超时'};const tables:any={sensor_types:['Pt100','Ni100','Pt1000','Pt500','Pt200','Ni1000','Ni1000 TK5000','Ni120'],wire_modes:['两线','三线'],counter_modes:{encoder:'增量编码器',counter:'加减计数'},sync:{current:'保留设备模式',freerun:'自由运行',sm:'帧同步',dc:'DC 分布式时钟'}};const format=(value:any):string=>value==null?'未知':Array.isArray(value)?value.map(format).join(' / '):typeof value==='object'?(({zero:'归零',hold:'保持',value:'指定电压',continue:'继续任务'} as any)[value.action]||JSON.stringify(value))+(value.action==='value'?' '+value.voltage+' V':''):tables[key!]?.[value]??String(value);const channel=parts[0]==='modules'&&/^\d+$/.test(parts[3]||'')?'通道 '+(Number(parts[3])+1):'';return [[device?deviceName(device):path,channel,labels[key!]||'参数 '+key,'期望：'+format(event.expected)].filter(Boolean).join(' · '),param.error?'读取失败：'+param.error+'；最后成功值：'+format(param.last_success_value)+(param.last_success_ns?'（单调时钟 '+(param.last_success_ns/1e9).toFixed(3)+' 秒）':'（尚无成功记录）'):'实际回读：'+format(param.value)]}
</script>
<template><details class="event" :class="'severity-'+event.severity" @toggle="toggle"><summary>{{allBuses ? (event.bus_name || event.bus_id || '服务')+' · ' : ''}}{{new Date(event.time_ms).toLocaleString()}} · {{({connection:'连接',runtime:'运行',alarm:'报警',control:'控制'} as Record<string,string>)[event.category]||event.category}} · {{event.message}} {{fragmentLabels[event.fragment_state]?' · '+fragmentLabels[event.fragment_state]:''}}</summary>
<p v-if="loading&&!detail">正在加载事件详情…</p><div v-if="error" role="alert">{{error}} <button @click="load(true)">重试加载</button></div><template v-if="detail&&!error"><p>{{detail.bus_name}} · {{detail.time}} · {{detail.wkc!=null?'WKC '+detail.wkc+' / '+detail.expected_wkc:''}}</p>
<div v-if="detail.channel_id">
  <strong>{{detail.channel_name || detail.channel_id}}</strong>
  <p>{{detail.restored ? '已恢复' : '报警'}} · {{describe(detail.restored?detail.previous_flags:detail.flags)}}</p>
  <p>发生于 {{wallTime(detail,detail.first_ns)}} <span v-if="detail.restored"> · 恢复于 {{wallTime(detail,detail.last_ns)}}</span>
    · {{detail.affected_samples}} 个异常周期 · {{detail.duration_ms}} ms</p>
</div>
<p v-if="detail.cycle_seq != null">周期序号 {{detail.cycle_seq}} · {{detail.connection_epoch}}</p>
<p v-if="detail.operation || detail.recovery_intent || detail.action">执行动作 · {{detail.action || detail.operation || detail.recovery_intent}}</p>
<p v-if="detail.import_stop">
  导入前核对 · {{detail.import_stop.bus_name || detail.bus_id}} · {{detail.import_stop.result}}
  · {{detail.import_stop.disconnected?'断开命令已完成':'断开待确认'}}
  <span v-if="detail.import_stop.error"> · {{detail.import_stop.error}}</span>
</p>
<p v-if="detail.safety_receipt">保护回执 · {{receiptState(detail.safety_receipt.state)}} {{detail.safety_receipt.interlock_error}}</p>
<p v-if="detail.fragment_reason">{{detail.fragment_reason}}</p>
<p v-if="detail.nic?.items">{{detail.nic.items.map((i:any)=>i.name+' '+(i.status==='Up'?'链路正常':'链路断开')+' '+i.speed).join('；')}}</p><p v-if="detail.devices">{{detail.devices.map((d:any)=>deviceName(d)+' '+(({'0x08':'运行 OP','0x04':'安全运行 SAFEOP','0x02':'预运行 PREOP','0x01':'初始化 INIT'} as Record<string,string>)[d.state]||d.state)).join(' → ')}}</p><p v-for="line in parameterLines(detail)" :key="line">{{line}}</p><details v-for="slave in detail.diagnostic?.slaves||[]" :key="slave.position"><summary>{{deviceName((detail.devices||[]).find((d:any)=>d.position===slave.position)||slave)}}</summary><p v-for="line in escLines(slave)" :key="line">{{line}}</p></details><p>{{detail.reason}}</p><p v-if="detail.related">原记录关联说明：{{detail.related}}</p>
<section v-if="fragment && (detail.before||detail.after||detail.fragment_state!=='none')"><p>{{fragment.caption}}</p><template v-if="fragment.data[0].length"><button @click="range=null">显示完整片段</button><div class="fault-fragment-grid"><div v-for="(title,i) in ['实际周期 / ms','周期偏差 / ms','收发耗时 / ms','WKC']" :key="title"><h4>{{title}}</h4><TimePlot :time="true" :data="[fragment.data[0],fragment.data[i+1]!]" :range="fragmentRange" :height="150" :visible="visible" @range="(from:number,to:number)=>range=[from,to]" @follow="range=null"/></div></div></template></section></template></details></template>
