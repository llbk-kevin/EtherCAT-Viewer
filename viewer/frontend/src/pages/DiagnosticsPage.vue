<script setup lang="ts">
import {computed, onMounted, onUnmounted, ref, shallowRef, watch} from 'vue'
import {useViewerStore} from '../stores/viewer'
import CommunicationSettings from '../components/modules/CommunicationSettings.vue'
import HelpTip from '../components/HelpTip.vue'
import TimePlot from '../components/TimePlot.vue'
import EventDetail from '../components/diagnostics/EventDetail.vue'
import {deviceName,escLines,type FaultEvent} from '../components/diagnostics/model'
import { channelStatus as describeChannel } from '../lib/presentation'
const props=defineProps<{active:boolean}>()
const store=useViewerStore(),state=computed(()=>store.state as any),bus=computed(()=>store.selectedBusId)
const rows=shallowRef<(number|null)[][]>([]),events=shallowRef<FaultEvent[]>([]),generation=ref<string|number>(''),epoch=ref(0),filter=ref(''),error=ref(''),emptyMessage=ref(''),clearing=ref(false),dialog=ref<HTMLDialogElement|null>(null)
const selectedScope=ref<'bus'|'all'>('bus')
const page=ref(0),allCount=ref(0)
const scopeName=computed(()=>selectedScope.value==='all'?'所有总线':state.value.bus_name || bus.value || '本总线')
const exportUri=computed(()=>'/api/diagnostics/export?'+new URLSearchParams({bus_id:bus.value,scope:selectedScope.value}))
let loadedRange='', version=''
interface EventResponse { generation: string|number; events: FaultEvent[] | null; all_count?: number; version?:string; error?: string }
const now=ref(Date.now()/1000),width=ref(30),end=ref<number|null>(null),busy=ref(false),alive=ref(true),pageVisible=ref(!document.hidden);
const visible=computed(()=>props.active&&pageVisible.value);
function visibilityChanged(){pageVisible.value=!document.hidden}
let timer:ReturnType<typeof setInterval>|undefined
const plotRange=computed<[number,number]>(()=>{const e=end.value??now.value;return [e-width.value,e]})
const series=computed(()=>{const x=rows.value.map(r=>Number(r[0])/1000),values=[rows.value.map(r=>r[1]??null),rows.value.map(r=>r[1]==null||r[3]==null?null:r[1]-r[3]),rows.value.map(r=>r[2]??null),rows.value.map(r=>r[4]??null)];return values.map(v=>[x,v] as [number[],(number|null)[]])})
const matching = computed(() => events.value.filter(e=>!filter.value || e.category===filter.value).reverse())
// 列表可追溯已移除的总线。图上的标记只取被选总线。
const eventTimes = computed(() => events.value
  .filter(e=>e.bus_id===bus.value || (!e.bus_id && selectedScope.value==='bus'))
  .map(e=>e.time_ms/1000))
const pages = computed(() => Math.max(1, Math.ceil(matching.value.length / 100)))
const recentEvents = computed(() => matching.value.slice(page.value*100, (page.value+1)*100))
watch(filter,()=>{page.value=0})
watch(pages, total=>{page.value=Math.min(page.value,total-1)})
function channelStatus(value: any) {
  const result = describeChannel(value,store.sampleAvailability)
  return result.kind==='normal' && value.kind==='counter' ? '正常 · 计数数据有效' : result.label
}
const reports=computed(()=>{const channels=state.value?.channels||(store.config as any)?.topology?.channels||{},sample:any=store.lastSample,find=(values:any,source:any)=>Array.isArray(values)?values.find((v:any)=>(v.channel_id||v.id)===source.id):values?.[source.id];return [...(channels.ai||[]).map((source:any,i:number)=>({source,status:channelStatus(sample&&{value:sample.ai?.[i],valid:sample.valid?.[i],flags:sample.flags?.[i]})})),...(channels.typed||[]).map((source:any)=>{let value=find(sample?.typed,source),reported=find(state.value?.typed,source);if(value?.valid&&reported?.valid===false)value=reported;return {source,status:channelStatus(value)}})]})
const stats=computed(()=>state.value?.timing||{}),online=computed(()=>state.value?.connection==='OP')
const format=(value:unknown,suffix=' ms')=>typeof value==='number'&&Number.isFinite(value)?value.toFixed(2)+suffix:'—'
function setRange(from:number,to:number){width.value=Math.max(.05,Math.min(1800,to-from));end.value=to;refresh()}
function zoom(factor:number){const e=end.value??Date.now()/1000;end.value=e-width.value/2+width.value*factor/2;width.value=Math.max(.05,Math.min(1800,width.value*factor));refresh()}
function follow(){width.value=30;end.value=null;refresh()}
async function refresh(){
  if (!alive.value || !visible.value || busy.value || clearing.value) return
  now.value=Date.now()/1000
  busy.value=true
  const requestEpoch=epoch.value, requestBus=bus.value, scope=selectedScope.value
  const [start,finish]=plotRange.value
  const range = requestBus + '/' + start + '/' + finish
  const current = () => alive.value && visible.value && requestEpoch===epoch.value && requestBus===bus.value && scope===selectedScope.value
  try {
    const [history,result]=await Promise.all([
      loadedRange===range ? null : store.get<{rows:(number|null)[][]}>('/api/diagnostics/history?start='+start*1000+'&end='+finish*1000+'&limit=4000'),
      store.get<EventResponse>('/api/events?scope='+scope+(version?'&version='+encodeURIComponent(version):'')),
    ])
    if (!current()) return
    if (generation.value!==result.generation) {
      epoch.value++
      events.value=[]
      generation.value=result.generation
    }
    if (history && start===plotRange.value[0] && finish===plotRange.value[1]) {
      rows.value=history.rows
      loadedRange=range
    }
    if (result.events) {
      if (!history && result.version && result.version!==version) loadedRange=''
      events.value=result.events
    }
    allCount.value=result.all_count ?? events.value.length
    version=result.version ?? ''
    error.value=result.error||''
  } catch(e) {
    if (current()) error.value=String(e)
  } finally {
    busy.value=false
    if (alive.value && visible.value && (scope!==selectedScope.value || requestBus!==bus.value))
      queueMicrotask(refresh)
  }
}
function requestClear(){ if(store.canManage&&!clearing.value) dialog.value?.showModal() }
async function clear(){
  dialog.value?.close()
  if (!store.canManage || clearing.value) return
  clearing.value=true
  const pending=++epoch.value
  const scope=selectedScope.value
  try {
    const result=await store.requestSetting('clear_diagnostics',{scope})
    if (pending!==epoch.value) return
    epoch.value++
    events.value=[]
    generation.value=result.diagnostics.generation
    version=''
    emptyMessage.value=scopeName.value+' 的诊断日志已清空。随后发生的新事件会继续记录。'
    error.value=''
  } catch(e) {
    if (pending===epoch.value) error.value='清空失败，请重新读取确认。'+String(e)
  } finally { clearing.value=false; refresh() }
}
watch(selectedScope,()=>{
  epoch.value++
  dialog.value?.close()
  events.value=[]
  version=generation.value=emptyMessage.value=''
  page.value=allCount.value=0
  refresh()
})
watch(bus,()=>{
  epoch.value++
  dialog.value?.close()
  rows.value=[]
  events.value=[]
  loadedRange=version=generation.value=emptyMessage.value=''
  selectedScope.value='bus'
  page.value=0
  end.value=null
  width.value=30
  refresh()
})
watch(visible,value=>{if(!value)epoch.value++;else refresh()})
onMounted(()=>{document.addEventListener('visibilitychange',visibilityChanged);refresh();timer=setInterval(refresh,1000)})
onUnmounted(()=>{document.removeEventListener('visibilitychange',visibilityChanged);alive.value=false;epoch.value++;if(timer)clearInterval(timer)})
</script>
<template><section aria-label="通信与诊断"><div class="page-head">
  <p>最近 30 分钟逐周期历史 · 指标统计最近 10 秒</p>
  <a href="/static/ui/replay.html" target="_blank" rel="noopener">离线回放</a>
</div><CommunicationSettings />
<dl class="metrics"><div><dt>目标周期 <HelpTip text="软件计划的 PDO 交换间隔；Windows 实际调度间隔可能更长或更短。"/></dt><dd>{{state?.period_ms??10}} ms</dd></div><div><dt>实际周期间隔 <HelpTip text="相邻两次真实 PDO 交换开始时刻的差，包含 Windows 调度和本轮工作造成的影响。"/></dt><dd>{{online?format(stats.interval?.latest):'—'}}</dd></div><div><dt>收发耗时 <HelpTip text="主站发送 PDO 至接收返回所花时间；它不等于完整通信周期，也不等于 ADC 转换时间。"/></dt><dd>{{online?format(stats.roundtrip?.latest):'—'}}</dd></div><div><dt>实际更新率 <HelpTip text="按实际 PDO 交换间隔计算的数据更新率，独立于网页刷新及 TCP 逻辑补点率。"/></dt><dd>{{online?format(stats.update_hz,' Hz'):'—'}}</dd></div><div><dt>WKC 实际 / 预期 <HelpTip text="Working Counter 是从站处理本轮读写的计数回执。−1 表示没有收到有效帧，单凭它不能判断是线缆还是接收超时。"/></dt><dd>{{online?(state?.wkc??'—')+' / '+(state?.expected_wkc??'—'):'—'}}</dd></div><div><dt>通信异常 <HelpTip text="异常交换和运行故障计数。偶发异常先按已保存的容错策略处理，不等于已退出总线。"/></dt><dd>{{state?.errors??0}}</dd></div><div><dt>调度漏期 <HelpTip text="主站来不及按计划运行而跳过的调度时隙；区别于网络丢帧和网页推送遗漏。"/></dt><dd>{{state?.missed??0}}</dd></div></dl>
<p role="status">{{[state?.reason,state?.zero,state?.health==='TOLERATING'?'容错中：'+state.bad_count+' 次，'+format(state.bad_duration_ms):'',!online&&state?.last_error?'上次异常：'+state.last_error:''].filter(Boolean).join(' · ')}}</p><p>原始源遗漏 {{state?.source_drops??0}} · 工作进程网页遥测遗漏 {{state?.dropped??0}} · 本页推送遗漏 {{state?.viewer_drops??0}}</p>
<article class="panel"><div class="section-head"><h3>周期与抖动时间线</h3><div class="group"><button @click="zoom(.5)">放大</button><button @click="zoom(2)">缩小</button><button @click="follow">回到实时</button><span>{{width.toFixed(width<1?2:0)}} 秒 · {{end===null?'实时':'历史'}}</span></div></div><div class="diagnostic-plots"><div v-for="(title,i) in ['实际周期间隔 / ms','相对目标周期偏差 / ms','主站收发耗时 / ms','WKC 回执']" :key="title"><h4>{{title}}</h4><TimePlot :time="true" :data="series[i]!" :range="plotRange" :height="170" :visible="visible" :event-times="eventTimes" @range="setRange" @follow="follow"/></div></div><p>横轴为本机时间；滚轮缩放、拖拽框选。</p></article>
<article class="panel"><h3>最近 10 秒统计 <HelpTip text="P95 表示 95% 的有效样本不超过此值。最大值反映这段时间里最慢的一次。"/></h3><table><thead><tr><th>指标</th><th>最新</th><th>中位数</th><th>P95</th><th>最大</th><th>样本</th></tr></thead><tbody><tr v-for="[name,s] in [['实际周期间隔',stats.interval],['主站收发耗时',stats.roundtrip]]" :key="name"><td>{{name}}</td><td>{{format(s?.latest)}}</td><td>{{format(s?.median)}}</td><td>{{format(s?.p95)}}</td><td>{{format(s?.max)}}</td><td>{{s?.count??0}}</td></tr></tbody></table></article>
<article class="panel"><h3>通道报警</h3><p v-if="!reports.length && !state?.hardware_details?.length">等待通道状态。</p><div v-for="report in reports" :key="report.source.id"><strong>{{(store.config as any)?.channels?.[report.source.id]?.name || report.source.label || report.source.id}} · {{report.status}}</strong><p>{{report.source.label || report.source.id}}</p></div><div v-for="module in (state?.hardware_details||[]).filter((m:any)=>m.kind==='ao')" :key="module.id">{{module.name}} · 输出模块同步：{{!online?'离线':module.sync_error===true?'同步报警':module.sync_error===false?'最近同步检查正常（低频读取）':'等待同步状态'}} · 端子电压需实测</div></article>
<details class="panel"><summary>从站硬件错误计数</summary><p v-if="!online && state?.diagnostic?.slaves?.length">总线已离线，显示最后一次取得的诊断。</p><p v-if="!state?.diagnostic?.slaves?.length">暂无从站诊断回读。</p><details v-for="slave in state?.diagnostic?.slaves||[]" :key="slave.position"><summary>{{deviceName((state?.devices||[]).find((d:any)=>d.position===slave.position)||slave)}}</summary><p v-for="line in escLines(slave)" :key="line">{{line}}</p></details></details>
<article class="panel">
  <div class="section-head">
    <h3>事件与异常日志</h3>
    <div class="group">
      <label>分类
        <select v-model="filter" aria-label="事件分类">
          <option value="">全部事件</option><option value="connection">连接失败与恢复</option>
          <option value="runtime">运行与通信异常</option><option value="alarm">模块与通道报警</option>
          <option value="control">控制与配置</option>
        </select>
      </label>
      <label>查看、导出与清空范围
        <select v-model="selectedScope" aria-label="查看、导出与清空范围" :disabled="clearing">
          <option value="bus">本总线</option><option value="all">所有总线</option>
        </select>
      </label>
      <a class="button" :href="exportUri">导出诊断包</a>
      <button :disabled="!store.canManage||clearing" @click="requestClear">{{ selectedScope==='all'?'清空所有总线诊断':'清空诊断日志' }}</button>
    </div>
  </div>
  <p v-if="selectedScope==='all'">包含已移除总线的保留事件。上方时序图仅对应当前总线。清空所有总线会一并删除这些历史事件。</p>
  <div class="group">
    <span>当前分类 {{matching.length}} 条 · 第 {{page+1}} / {{pages}} 页</span>
    <button :disabled="page===0" @click="page--">上一页</button>
    <button :disabled="page+1>=pages" @click="page++">下一页</button>
  </div>
  <p v-if="!recentEvents.length">{{!events.length&&emptyMessage?emptyMessage:'当前分类暂无事件。'}}</p>
  <EventDetail v-for="event in recentEvents" :key="String(generation)+'/'+event.event_id" :event="event"
    :generation="generation" :epoch="epoch" :visible="visible" :all-buses="selectedScope==='all'"/>
  <p v-if="error" role="alert">{{error}}</p>
</article>
<dialog ref="dialog" aria-labelledby="clear-title">
  <h3 id="clear-title">清空 {{scopeName}} 的诊断日志？</h3>
  <p>最近的摘要中有 {{selectedScope==='all'?allCount:events.length}} 条。将同时删除该范围内所有分类的本地诊断日志、轮转文件中的记录及故障片段。</p>
  <p>保留 CSV、退出日志、配置、硬件计数和连续诊断曲线。</p>
  <div class="group"><button autofocus @click="dialog?.close()">取消</button>
    <button :disabled="!store.canManage" @click="clear">确认清空</button></div>
</dialog>
</section></template>
