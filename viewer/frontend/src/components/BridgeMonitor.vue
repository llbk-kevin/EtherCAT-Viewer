<script setup lang="ts">
import { computed, ref } from 'vue'
import { useViewerStore } from '../stores/viewer'
import type { WireRecord } from '../types'
import { voltageText } from '../lib/output'
import { channelOrigin } from '../lib/presentation'

interface Client {
  peer: string; controller:boolean; output_controller?:boolean; last_command?:string; source_paused?:boolean
  rate_hz?:number; typed_rate_hz?:number; sources?:number; typed_samples?:number; held?:number
  source_gaps?:number; typed_gaps?:number; clipped?:number; queued_bytes?:number; latency_ms?:number
  gap_reasons?: Record<string,number>
  last_output?: {channel:number; physical_v:number; software_v?:number; code?:number}[]
  wave_info?: {channel:number; frequency_hz:number; rate_hz:number; table_points:number; warning:boolean}[]
}
const props = defineProps<{card:WireRecord; runtime?:WireRecord; writable:boolean}>()
const store = useViewerStore()
const feedback = ref<Record<number,string>>({})
const inputs = computed(()=>store.state.channels?.ai || store.config?.topology?.channels?.ai || [])
const sessions = computed<Client[]>(()=>props.runtime?.sessions || [])
const controller = computed(()=>sessions.value.find(row=>row.controller))
const outputs = computed(()=>(props.card.ao as (string|null)[]).flatMap((id,i)=>{
  if (!id) return []
  const requested=controller.value?.last_output?.find(o=>o.channel===i+1)
  const wave=controller.value?.wave_info?.find(o=>o.channel===i+1)
  const ai=inputs.value.findIndex(input=>input.id===feedback.value[i])
  const valid=store.sampleAvailability==='live' && ai>=0 && store.lastSample?.valid?.[ai]
  return [{id,index:i,requested,wave,actual:valid?store.lastSample?.ai[ai]:null,
    ack:store.sampleAvailability==='live'?props.runtime?.physical_ao?.[i]:null}]
}))
const reasons:Record<string,string>={invalid:'无效值',sequence:'缺样本',scheduled:'漏期',stale:'过期',
  tolerating:'容错',recovering:'恢复观察',connection:'连接换代',out_of_order:'乱序'}
const rate=(n?:number)=>Number.isFinite(n)?n!.toFixed(1)+' Hz':'—'
</script>
<template>
  <p v-if="runtime">{{runtime.address}} · {{runtime.controller?(writable?'控制端 ':'采集端 ')+runtime.controller:!writable?'仅采集 · 无可写 AO':runtime.authorized?'已授权，等待客户端':'输出未授权'}} · {{runtime.connections}} 个连接</p>
  <p v-else>本卡尚未监听</p>
  <p v-if="runtime?.error" class="field-error" role="status">{{runtime.error}}</p>
  <div v-if="runtime && outputs.length" class="output-review">
    <strong>{{card.profile==='extended'?'扩展直接电压':card.ao_range==='bipolar'?'双极性 ±10 V':'中瑞 0–3.3 V'}} · AO 指令与回读</strong>
    <p class="muted">手动选取实际接线对应的 AI。仅作观察，通信回执不代表端子电压。</p>
    <div class="read-row" v-for="row in outputs" :key="row.index">
      <b>AO{{row.index+1}} · {{card.ao_writable?.[row.index]?'可写':'只读'}}</b>
      <span v-if="row.wave">波形 {{rate(row.wave.frequency_hz)}} · {{row.wave.table_points}} 点 {{row.wave.warning?' · 台阶明显':''}}</span>
      <span v-else>指令 {{row.requested?.code!=null?'DAC '+row.requested.code+' · '+voltageText(row.requested.software_v)+' → ':''}}{{voltageText(row.requested?.physical_v)}}</span>
      <span>获回执目标 {{voltageText(row.ack)}}</span>
      <label>对照输入
        <select v-model="feedback[row.index]" :aria-label="'AO'+(row.index+1)+' 对照输入'">
          <option value="">未指定</option>
          <option v-for="source in inputs" :key="source.id" :value="source.id">{{channelOrigin(source)}}</option>
        </select>
      </label>
      <strong>AI 回读 {{voltageText(row.actual)}}</strong>
    </div>
  </div>
  <details>
    <summary>采样与发送详情</summary>
    <p>有效 PDO 源 {{rate(store.state.bridge?.native_hz)}}。补点重复上一个有效样本，无新增测量细节。</p>
    <p v-if="!sessions.length" class="muted">等待 TCP 客户端。连接后将分别显示请求频率、接收、补点与积压。</p>
    <div v-for="s in sessions" :key="s.peer" class="client">
      <strong>{{s.controller?(s.output_controller?'控制':'采集'):'只读'}} · {{s.peer}} {{s.source_paused?' · 已暂停':''}}</strong>
      <p>最近指令 {{s.last_command||'—'}}　电压请求 {{rate(s.rate_hz)}}　温度与计数请求 {{rate(s.typed_rate_hz)}}</p>
      <p>电压源 {{s.sources??0}}　保持补点 {{s.held??0}}　量程裁剪 {{s.clipped??0}}　类型化样本 {{s.typed_samples??0}}</p>
      <p>电压缺口 {{s.source_gaps??0}}　类型化缺口 {{s.typed_gaps??0}}　积压 {{s.queued_bytes??0}} B　延迟 {{s.latency_ms?.toFixed(1)??'—'}} ms</p>
      <span v-for="(n,k) in s.gap_reasons" :key="k">{{reasons[k]||k}} {{n}}　</span>
    </div>
  </details>
</template>
<style scoped>
.read-row {display:grid;grid-template-columns:1fr 1.5fr 1.1fr 2fr 1fr;align-items:center;gap:10px}
.read-row label {display:flex;align-items:center;gap:8px;min-width:0;white-space:nowrap}
.read-row select {min-width:0;margin:0}
.read-row,.client {border-top:1px solid #e3e9ef;padding:10px 0;font-size:13px}
.output-review {margin:16px 0}
@media (max-width:1050px){.read-row{grid-template-columns:1fr 1fr}}
@media (max-width:620px){.read-row{grid-template-columns:minmax(0,1fr)}}
</style>
