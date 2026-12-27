<script setup lang="ts">
import { computed, onUnmounted, ref, shallowRef } from 'vue'
import TimePlot from '../components/TimePlot.vue'
import { diagnosticEntries, type HistoryEntry } from './archive'
import { parseHistory, readRecording, type ReplayData, type ReplayRow } from './records'
import { example } from './example'
import type { PlotData } from '../lib/plot'

document.title = '离线回放 · EtherCAT Viewer'
const data=shallowRef<ReplayData>(), archives=shallowRef<HistoryEntry[]>([])
const selected=ref(0), compare=ref(-1), cursor=ref(0), zoom=ref<[number,number]>()
const busy=ref(false), error=ref(''), name=ref(''), isExample=ref(false), page=ref(1), archiveIndex=ref(0)
const input=ref<HTMLInputElement>()
let chunks:AsyncGenerator<ReplayData>|undefined
const more=ref(false)
const current=computed(()=>data.value?.rows[cursor.value])
const primary=computed(()=>data.value?.channels[selected.value])
const secondary=computed(()=>data.value?.channels[compare.value])
const sameUnit=computed(()=>data.value?.channels.map((channel,i)=>({channel,i}))
  .filter(x=>x.i!==selected.value && x.channel.unit===primary.value?.unit))
const events=computed(()=>{
  const list:{index:number;row:ReplayRow;count:number}[]=[]
  let previous=''
  for (const [i,row] of (data.value?.rows??[]).entries()) {
    const key=row.issues.join(' · ')
    if (key && key===previous) list.at(-1)!.count++
    else if (key) list.push({index:i,row,count:1})
    previous=key
  }
  return list
})
const issuePage=ref(0)
const shownEvents=computed(()=>events.value.slice(issuePage.value*50,issuePage.value*50+50))
const full=computed<[number,number]>(()=>{
  const start=data.value?.rows[0]?.time??0
  return [start,Math.max(start+.02,data.value?.rows.at(-1)?.time??.02)]
})
const range=computed(()=>zoom.value||full.value)
const clocks=computed(()=>current.value?[current.value.time]:[])
const shownTime=(time:number)=>data.value?.wallTime?new Date(time*1000).toLocaleTimeString()+' .'+new Date(time*1000).getMilliseconds().toString().padStart(3,'0'):time.toFixed(4)+' s'
function setRange(a:number,b:number) {
  a=Math.max(full.value[0],a); b=Math.min(full.value[1],b)
  if(b>a) zoom.value=[a,b]
}
function line(index:number):PlotData {
  const time:number[]=[],values:(number|null)[]=[]
  let prev:ReplayRow|undefined
  for(const row of data.value?.rows||[]) {
    if(row.gap && prev && !data.value?.wallTime) { time.push((prev.time+row.time)/2); values.push(null) }
    time.push(row.time); values.push(row.values[index]??null)
    prev=row
  }
  return [time,values]
}
const plot=computed(()=>line(selected.value)), other=computed(()=>secondary.value?line(compare.value):undefined)
function locate(index:number) {
  cursor.value=index
  const t=current.value?.time
  if (t!=null) setRange(t-1,t+1)
}
function accept(result:ReplayData) {
  data.value=result;selected.value=0
  compare.value=result.channels.findIndex((item,i)=>i>0 && item.unit===result.channels[0]?.unit)
  cursor.value=issuePage.value=0;zoom.value=undefined
}
function reset(){
  void chunks?.return(undefined)
  chunks=undefined
  error.value=name.value=''
  archives.value=[];archiveIndex.value=0;page.value=1;more.value=isExample.value=false;data.value=undefined
}
function loadExample(){
  reset();name.value='双耦合器电压回环';isExample.value=true
  accept(example())
}
async function nextPage(){
  if (!chunks) return
  const result=await chunks.next()
  if(result.done) { more.value=false;return }
  if(data.value) page.value++
  accept(result.value)
  more.value=!!result.value.hasMore
}
async function task(action:()=>Promise<void>){
  if(busy.value) return
  busy.value=true;error.value=''
  try {await action()}
  catch(reason){error.value=reason instanceof Error ? reason.message : String(reason)}
  finally {busy.value=false}
}
async function loadArchive(){
  const entry=archives.value[archiveIndex.value]
  data.value=undefined
  if(entry) accept(parseHistory(await entry.load()))
}
async function openFiles(event:Event){
  const element=event.target as HTMLInputElement, files=Array.from(element.files||[])
  element.value=''
  if(!files.length) return
  reset()
  await task(async()=>{
    const csv=files.find(f=>/\.csv$/i.test(f.name)), zip=files.find(f=>/\.zip$/i.test(f.name)), json=files.find(f=>/\.json$/i.test(f.name))
    if (files.length!==Number(!!csv)+Number(!!zip)+Number(!!json) || zip && files.length!==1)
      throw Error('请选择一个诊断包、一份诊断 JSON，或一份 CSV 及其对应的 JSON。')
    if (zip) {
      name.value=zip.name
      archives.value=await diagnosticEntries(zip)
      return loadArchive()
    }
    if(json && json.size>48*1024*1024) throw Error('JSON 超过 48 MiB')
    const details=json ? JSON.parse((await json.text()).replace(/^\uFEFF/,'')) : undefined
    if(csv) {
      name.value=csv.name
      chunks=readRecording(csv,details)
      return nextPage()
    }
    if(!json || !details?.fields) throw Error('请同时选择录制 CSV 和对应的说明 JSON')
    name.value=json.name
    accept(parseHistory(details))
  })
}
function reading(index:number){
  const n=current.value?.values[index]
  return n==null?'—':n.toLocaleString('zh-CN',{maximumFractionDigits:6,useGrouping:false})+' '+data.value?.channels[index]?.unit
}
onUnmounted(reset)
</script>
<template>
  <header class="site-header">
    <div class="brand"><svg width="34" height="34" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="6" fill="#165eaa"/><path d="M5 17h5l3-8 5 14 3-6h6" stroke="white" stroke-width="2" fill="none"/></svg><strong>EtherCAT Viewer</strong></div>
    <span class="status-pill replay-badge">离线回放 · 只读</span>
  </header>
  <main class="replay">
    <section class="panel introduction">
      <div><h2>查看历史记录</h2>
        <p>文件只在此标签页中解析。此页不连接实机，不取得管理权，也不会发送控制命令。</p></div>
      <div class="group">
        <input type="file" ref="input" hidden multiple accept=".csv,.json,.zip" @change="openFiles">
        <button class="choose" :disabled="busy" @click="input?.click()">打开本地文件</button>
        <button :disabled="busy" @click="loadExample">载入回放样例</button>
        <button v-if="data" :disabled="busy" @click="reset">关闭记录</button>
      </div>
    </section>
    <p v-if="error" role="alert" class="field-error">{{error}}</p>
    <p v-if="busy" role="status">正在本机读取…</p>
    <div v-if="archives.length>1" class="panel">
      <label>诊断包中的总线<select v-model.number="archiveIndex" @change="task(loadArchive)" :disabled="busy">
        <option v-for="(entry,index) in archives" :value="index" :key="index">{{entry.label}}</option>
      </select></label>
    </div>
    <section v-if="!data && !busy" class="panel empty">
      <h3>选择录制或诊断包</h3>
      <p>载入一份 CSV，可同时选中同名 JSON 以核对录制编号、通道与单位。大文件会按段读取。</p>
      <p>也可以直接打开“通信与诊断”导出的 ZIP，或其中的诊断历史 JSON。</p>
    </section>
    <template v-if="data && current">
      <article class="panel">
        <div class="section-head"><h3>{{name}}</h3>
          <strong v-if="isExample" class="warning">教学样例 · 合成数据</strong>
          <span v-else>{{data.source}}</span>
        </div>
        <div class="group"><span>{{data.rows.length.toLocaleString()}} 个显示点 · 第 {{page}} 段</span>
          <button v-if="more" @click="task(nextPage)" :disabled="busy">下一段</button>
          <span class="muted">{{data.note}}</span>
        </div>
        <div class="selectors">
          <label>主曲线
            <select v-model.number="selected" @change="compare=-1">
              <option v-for="(item,i) in data.channels" :key="i" :value="i">{{item.label}} / {{item.unit}}</option>
            </select>
          </label>
          <label>同单位对照
            <select v-model.number="compare">
              <option :value="-1">不叠加</option>
              <option v-for="option in sameUnit" :key="option.i" :value="option.i">{{option.channel.label}} / {{option.channel.unit}}</option>
            </select>
          </label>
          <button @click="zoom=undefined">显示全段</button>
        </div>
        <div class="group figures">
          <span>{{primary?.label}}　<b>{{reading(selected)}}</b></span>
          <span v-if="secondary">{{secondary.label}}　<b>{{reading(compare)}}</b></span>
        </div>
        <TimePlot :key="selected+'/'+compare+'/'+page+'/'+data.wallTime" :data="plot" :compare="other" :range="range" :time="data.wallTime"
          :step="primary?.kind==='ao'" :unit="primary?.unit" :kind="primary?.kind" :height="285"
          :event-times="clocks" @range="setRange" @follow="zoom=undefined"/>
        <input class="cursor" type="range" min="0" :max="data.rows.length-1" aria-label="回放位置" v-model.number="cursor">
        <div class="group"><strong>{{shownTime(current.time)}}</strong><span>周期序号 {{current.seq??'—'}}</span>
          <span>WKC {{current.wkc}}</span><span v-if="current.receipt">普通目标 · {{current.receipt}}</span>
          <span v-if="current.safety">保护目标 · {{current.safety}}</span></div>
        <p class="warning" v-if="current.issues.length">{{current.issues.join(' · ')}}</p>
      </article>
      <article class="panel">
        <div class="section-head">
          <h3>异常与保护动作 · {{events.length}} 段</h3>
          <div v-if="events.length>50" class="group">
            <button :disabled="!issuePage" @click="issuePage--">上一页</button>
            <button :disabled="(issuePage+1)*50>=events.length" @click="issuePage++">下一页</button>
          </div>
        </div>
        <p v-if="!events.length">此段没有识别到异常。</p>
        <button v-for="event in shownEvents" :key="event.index" class="seek" @click="locate(event.index)">
          <b>{{shownTime(event.row.time)}}</b>　{{event.row.issues.join(' · ')}}　{{event.count}} 点
        </button>
      </article>
    </template>
  </main>
</template>
<style scoped>
.replay{max-width:1480px;overflow-wrap:anywhere}
.replay-badge {color:#18548c;background:#ebf4ff}
.introduction button.choose {background:#165eaa;color:white;border-color:#165eaa}
.introduction {display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
h2 {margin:0;font-size:21px}
.introduction p{margin:8px 0 0}
.empty {padding:48px 24px;text-align:center}
.empty p,.introduction p {color:#546781}
.selectors {display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;gap:12px;align-items:end;margin:22px 0}
.figures {justify-content:space-between;color:#165eaa;font-size:15px;margin-bottom:10px}
.figures span+span{color:#aa490c}
.cursor {width:100%;accent-color:#165eaa;padding:0!important}
.seek {display:block;text-align:left;width:100%;margin-top:6px}
@media(max-width:650px){.selectors{grid-template-columns:minmax(0,1fr)}}
</style>
