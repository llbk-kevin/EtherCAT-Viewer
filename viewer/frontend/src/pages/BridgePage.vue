<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useViewerStore } from '../stores/viewer'
import { useNotifications } from '../stores/notifications'
import { ApiError } from '../lib/api'
import HelpTip from '../components/HelpTip.vue'
import ParameterField from '../components/ParameterField.vue'
import BridgeMonitor from '../components/BridgeMonitor.vue'

type Card = { id:string; bus_id:string; name:string; enabled:boolean; profile:'legacy'|'extended'; host:string; port:number; allow:string[]; ai:(string|null)[]; ao:(string|null)[]; ao_writable:boolean[]; typed:string[]; auto_reauthorize:boolean; ao_range:string; sampling:string; source_gap_policy?:string; send_ms:number; backlog_ms:number; saved_range:number; saved_divider:number; start_on_boot:boolean; authorize_on_boot:boolean }
type BridgeConfig = { version:number; fingerprint:string|null; cards:Card[] }
type Source = { id:string; name?:string; label?:string; kind?:string; unit?:string; [key:string]:unknown }
type Workspace = { remote:BridgeConfig; base:BridgeConfig; draft:BridgeConfig; quantities:Record<string,string>; conflict:boolean; message:string; selected:string|null }
const store=useViewerStore(), notices=useNotifications()
const clone=<T,>(value:T):T=>value === undefined ? value : JSON.parse(JSON.stringify(value)) as T
const same=(a:unknown,b:unknown)=>JSON.stringify(a)===JSON.stringify(b)
const workspaces=reactive<Record<string,Workspace>>({})
const state=computed(()=>store.state as any)
const bus=computed(()=>store.selectedBusId || '')
const ws=computed(()=>workspaces[bus.value])
const channels=computed(()=>((state.value?.fingerprint?state.value.channels:(store.config as any)?.topology?.channels) || {ai:[],ao:[],typed:[]}) as Record<string,Source[]>)
const active=computed<any[]>(()=>state.value?.bridge?.cards||[])
const selected=computed(()=>ws.value?.draft.cards.find(c=>c.id===ws.value.selected))
const runtime=computed(()=>active.value.find(c=>c.id===selected.value?.id))
const saved=computed(()=>ws.value?.remote.cards.find(c=>c.id===selected.value?.id))
const dirty=computed(()=>!!ws.value&&(Object.keys(ws.value.quantities).length>0||!same(ws.value.draft,ws.value.base)))
const writable=computed(()=>!!saved.value?.ao.some((id,i)=>id&&saved.value?.ao_writable[i]))
const permitted=computed(()=>store.canManage&&!store.pending)
const unconfirmed=computed<string[]>(()=>state.value?.bridge?.unconfirmed_cards || [])
const impossible=computed(()=>selected.value?.profile==='legacy' && selected.value?.sampling==='native')
const invalidInputs=computed(()=>ws.value?.draft.cards.find(card=>!card.ai.length&&!card.typed.length))
const pendingStop=computed(()=>!!state.value?.bridge?.stop_pending || unconfirmed.value.length>0)
const mayPublish=computed(()=>permitted.value && state.value?.ready && !pendingStop.value && !dirty.value && !state.value?.config_error)
const locked=computed(()=>!permitted.value||!!runtime.value)
const addresses=ref<string[]>(['127.0.0.1']), busy=ref(false), editor=ref<HTMLElement|null>(null)
const page=reactive<Record<string,number>>({})
const remote=computed(()=>((state.value?.bridge?.config || (store.config as any)?.bridge) as BridgeConfig|undefined))
function merge(next:BridgeConfig){
  if(!next?.cards || !bus.value)return
  const old=ws.value
  if(!old){let selectedId:string|null=null;try{selectedId=sessionStorage.getItem('viewer-bridge-card:'+bus.value)}catch{};workspaces[bus.value]={remote:clone(next),base:clone(next),draft:clone(next),quantities:{},conflict:false,message:'',selected:next.cards.some(c=>c.id===selectedId)?selectedId:next.cards[0]?.id||null};return}
  if(same(next,old.remote))return
  let conflict=false
  for(const key of ['version','fingerprint'] as const){if(same(old.draft[key],old.base[key])) (old.draft as any)[key]=clone(next[key]);else if(!same(next[key],old.base[key])&&!same(next[key],old.draft[key]))conflict=true}
  for(const card of next.cards){
    const base=old.base.cards.find(c=>c.id===card.id),local=old.draft.cards.find(c=>c.id===card.id)
    if(!base&&!local){old.draft.cards.push(clone(card));old.base.cards.push(clone(card));continue}
    if(!base||!local) {if(base&&!local&&!same(card,base))conflict=true;continue}
    for(const key of Object.keys(card) as (keyof Card)[]){
      if(old.quantities[card.id+'/'+key]!==undefined&&!same(card[key],base[key])){conflict=true;continue}
      if(same(local[key],base[key])){(local as any)[key]=clone(card[key]);(base as any)[key]=clone(card[key])}else if(!same(card[key],base[key])&&!same(card[key],local[key]))conflict=true
    }
  }
  for(const base of [...old.base.cards]) if(!next.cards.some(c=>c.id===base.id)){
    const local=old.draft.cards.find(c=>c.id===base.id)
    if(local&&same(base,local)&&!Object.keys(old.quantities).some(k=>k.startsWith(base.id+'/'))){old.draft.cards=old.draft.cards.filter(c=>c.id!==base.id);old.base.cards=old.base.cards.filter(c=>c.id!==base.id)}else if(local)conflict=true
  }
  old.remote=clone(next);old.base.fingerprint=next.fingerprint;old.conflict=conflict
}
watch([bus,remote],()=>{if(remote.value)merge(remote.value)},{immediate:true,deep:true})
watch(()=>[ws.value?.draft,ws.value?.quantities],()=>{if(ws.value)ws.value.message=''}, {deep:true,flush:'sync'})
watch(()=>ws.value?.selected,id=>{try{if(id)sessionStorage.setItem('viewer-bridge-card:'+bus.value,id)}catch{}})
async function loadAddresses(){try{const r=await store.get<{addresses:string[]}>('/api/bridge/network');addresses.value=r.addresses||addresses.value}catch{/* 保留本机地址，切换总线时重试 */}}
onMounted(loadAddresses)
watch(bus,()=>loadAddresses())
function label(s:Source){const origin=String(s.label||[s.station_index?'耦合器 '+s.station_index:'',s.module,s.id.split(':').at(-1)].filter(Boolean).join(' / '));const busName=((store.buses||[]) as any[]).find(b=>b.id===bus.value)?.name||bus.value;const prefix=(store.config as any)?.channels?.[s.id]?.name;return (prefix?prefix+' · ':'')+(origin.startsWith(busName)?origin:busName+' / '+origin)+(s.unit?' / '+(s.unit==='count'?'计数':s.unit):'')}
function nextPort(profile:string){const all=((store.document as any)?.buses||[]).flatMap((b:any)=>b.bridge?.cards||[]).concat(ws.value?.draft.cards||[]);const used=new Set(all.map((c:Card)=>c.port));let port=profile==='legacy'?6000:7000;while(used.has(port)&&port<65535)port++;return port}
function uid(){return crypto.randomUUID().replaceAll('-','').slice(0,12)}
function add(){if(!ws.value)return;const c:Card={id:uid(),bus_id:bus.value,name:'虚拟卡 '+(ws.value.draft.cards.length+1),enabled:true,profile:'legacy',host:'127.0.0.1',port:nextPort('legacy'),allow:['127.0.0.1/32'],ai:Array(8).fill(null),ao:Array(2).fill(null),ao_writable:[false,false],typed:[],auto_reauthorize:true,ao_range:'original',sampling:'hold',source_gap_policy:'pause',send_ms:50,backlog_ms:2000,saved_range:2,saved_divider:65000,start_on_boot:false,authorize_on_boot:false};ws.value.draft.cards.push(c);ws.value.selected=c.id}
function invalidQuantity(cardId?:string){return Object.keys(ws.value?.quantities||{}).some(k=>!cardId||k.startsWith(cardId+'/'))}
function duplicate(){const c=selected.value;if(!c||invalidQuantity(c.id)){notices.show('请先修正通道数量',true);return}const copy=clone(c);copy.id=uid();copy.name+=' 副本';copy.port=nextPort(copy.profile);copy.ao_writable=copy.ao.map(()=>false);copy.start_on_boot=false;copy.authorize_on_boot=false;ws.value!.draft.cards.push(copy);ws.value!.selected=copy.id}
function remove(){const c=selected.value;if(!c||!ws.value)return;const n=ws.value.draft.cards.indexOf(c);ws.value.draft.cards.splice(n,1);for(const k of Object.keys(ws.value.quantities))if(k.startsWith(c.id+'/'))delete ws.value.quantities[k];ws.value.selected=ws.value.draft.cards[Math.min(n,ws.value.draft.cards.length-1)]?.id||null;notices.show('将删除 '+c.name+' 及其映射；保存前可放弃草稿')}
function setProfile(c:Card,value:string){if(value==='legacy'){const lost=c.ai.slice(8).filter(Boolean).length+c.ao.slice(2).filter(Boolean).length;if(c.typed.length||lost)notices.show('改为原版将移除 '+c.typed.length+' 个类型化映射及 '+lost+' 个超出范围的映射');c.typed=[];c.ai=Array.from({length:8},(_,i)=>c.ai[i]??null);c.ao=Array.from({length:2},(_,i)=>c.ao[i]??null);c.ao_writable=Array.from({length:2},(_,i)=>c.ao_writable[i]??false)}for(const k of Object.keys(ws.value!.quantities))if(k.startsWith(c.id+'/'))delete ws.value!.quantities[k];c.profile=value as Card['profile']}
function quantityInput(c:Card,kind:'ai'|'ao',event:Event){ws.value!.quantities[c.id+'/'+kind]=(event.target as HTMLInputElement).value}
function quantityApply(c:Card,kind:'ai'|'ao'){const key=c.id+'/'+kind,raw=ws.value!.quantities[key],n=Number(raw);if(raw===''||!Number.isInteger(n)||n<0||n>65535)return;const lost=c[kind].slice(n).filter(Boolean).length;c[kind]=Array.from({length:n},(_,i)=>c[kind][i]??null);if(kind==='ao')c.ao_writable=Array.from({length:n},(_,i)=>c.ao_writable[i]??false);delete ws.value!.quantities[key];if(lost)notices.show('缩减通道将移除 '+lost+' 个映射；保存前请核对')}
function selectCard(id:string){ws.value!.selected=id}
function tabKeys(event:KeyboardEvent){const cards=ws.value?.draft.cards||[],index=cards.findIndex(c=>c.id===ws.value?.selected);let next=index;if(event.key==='ArrowRight')next=(index+1)%cards.length;else if(event.key==='ArrowLeft')next=(index+cards.length-1)%cards.length;else if(event.key==='Home')next=0;else if(event.key==='End')next=cards.length-1;else return;if(!cards.length)return;event.preventDefault();selectCard(cards[next]!.id);requestAnimationFrame(()=>document.getElementById('bridge-tab-'+cards[next]!.id)?.focus())}
function discard(){if(!ws.value)return;ws.value.draft=clone(ws.value.remote);ws.value.base=clone(ws.value.remote);ws.value.quantities={};ws.value.conflict=false;ws.value.message='';if(!ws.value.draft.cards.some(c=>c.id===ws.value!.selected))ws.value.selected=ws.value.draft.cards[0]?.id||null}
async function save(){const target=ws.value;if(!target)return;if(invalidInputs.value){target.message=invalidInputs.value.name+' 至少要有一个 AI 或一个温度、计数通道';return}target.message='';if(invalidQuantity()||target.conflict)return;const invalid=[...(editor.value?.querySelectorAll<HTMLInputElement|HTMLSelectElement>('input,select')||[])].find(input=>!input.checkValidity());if(invalid){invalid.reportValidity();return;}busy.value=true;try{const result:any=await store.command('bridge_save',{config:clone(target.draft),base_config:clone(target.base)});if(result.config){target.remote=clone(result.config);target.base=clone(result.config);target.draft=clone(result.config);target.conflict=false;target.message='卡配置已保存';try{await store.loadConfig()}catch(e){target.message='卡配置已保存，但重新读取配置失败：'+String(e)}}}catch(e){const uncertain=e instanceof ApiError&&['pending','unknown','expired_or_unknown','partial','superseded'].includes(e.outcome||'');const rejected=e instanceof ApiError&&e.status>=400&&e.status<500&&!uncertain;target.message=rejected?'卡配置保存被拒绝：'+e.message+'；草稿已保留，请修改后重试。':'卡配置保存结果未确认：'+String(e)+'；请核对后台值后重试。'}finally{busy.value=false}}
async function action(name:string,card?:string){try{const result:any=await store.command(name,card?{card}:{});if(name==='bridge_stop'){const receipts=result.card_stop?[result.card_stop]:result.card_stops||[];if(!receipts.length)notices.show('监听已停止。');else{const confirmed=new Set<string>(),unaffected=new Set<string>();for(const receipt of receipts){for(const id of receipt.zero_confirmed||[])confirmed.add(id);for(const item of receipt.unaffected||[])unaffected.add(item.channel_id)}notices.show('监听已停止：'+confirmed.size+' 路零目标获通信回执，'+unaffected.size+' 路由其他控制方保持。端子电压需实测。')}}}catch(e){notices.show(String(e),true)}}
function range(c:Card,kind:'ai'|'ao'){const index=Math.min(page[c.id+'/'+kind]||0,Math.max(0,Math.ceil(c[kind].length/32)-1));return c[kind].slice(index*32,index*32+32).map((value,j)=>({value,index:index*32+j}))}
function summary(c:Card){const types=channels.value.typed||[];return (c.profile==='legacy'?'原版':'扩展 v1')+' · '+c.ai.length+' AI / '+c.ao.length+' AO'+(c.profile==='extended'?' · 已映射 '+c.typed.filter(id=>types.find(s=>s.id===id&&s.kind==='counter')).length+' 计数 / '+c.typed.filter(id=>types.find(s=>s.id===id&&s.kind==='temperature')).length+' 温度':'')}
</script>
<template>
<section aria-label="中瑞桥接" v-if="ws">
  <div class="panel bridge-toolbar"><div class="group"><button :disabled="!permitted || !dirty || ws.conflict || busy" @click="save">保存卡配置</button><button :disabled="!permitted" @click="discard">放弃卡草稿</button><span role="status">{{ ws.conflict?'后台同时修改了卡配置，草稿保留；请放弃草稿后重新核对。':busy?'保存中':ws.message || (dirty?'卡配置有未保存修改':ws.draft.fingerprint && state?.fingerprint && ws.draft.fingerprint!==state.fingerprint?'拓扑已改变，请核对映射':'') }}</span></div>
  <div class="group"><button :disabled="!permitted || !state?.fingerprint || state?.bridge?.active || state.connection!=='OP' || store.config?.topology?.fingerprint!==state.fingerprint" @click="ws.draft.fingerprint=state.fingerprint">按当前拓扑核对</button><button :disabled="!mayPublish || !ws.draft.cards.some(c=>c.enabled&&!active.some(a=>a.id===c.id))" @click="action('bridge_start')">监听所有启用卡</button><button :disabled="!permitted || !(state?.bridge?.active || pendingStop || active.length)" @click="action('bridge_stop')">停止全部虚拟卡</button></div></div>
  <p v-if="pendingStop" role="alert" class="warning">待核对占用 · {{unconfirmed.map(id=>ws?.draft.cards.find(c=>c.id===id)?.name||id).join('、')}}。请执行“停止全部虚拟卡”后再发布。</p>
  <p v-if="invalidInputs" role="alert" class="warning">{{invalidInputs.name}} 需要至少一路 AI 或已映射的温度、计数通道。</p>
  <nav class="card-tabs" role="tablist" aria-label="虚拟卡" @keydown="tabKeys"><button v-for="card in ws.draft.cards" :key="card.id" role="tab" :id="'bridge-tab-'+card.id" :tabindex="card.id===ws.selected?0:-1" :aria-selected="card.id===ws.selected" @click="selectCard(card.id)"><img :src="'/static/images/modules/e1682.png'" alt="中瑞 E1682 产品图" width="80"><strong>{{ card.name }}</strong><span>{{ summary(card) }}</span></button><button :disabled="!permitted" aria-label="添加原版虚拟卡" @click="add">＋</button></nav>
  <article v-if="selected" ref="editor" class="panel virtual-card"><fieldset :disabled="locked"><div class="form-grid">
    <label>名称 <input v-model="selected.name" required></label><label>启用本卡 <select v-model="selected.enabled"><option :value="true">启用</option><option :value="false">停用</option></select></label>
    <label>协议类型 <select :value="selected.profile" @change="setProfile(selected,($event.target as HTMLSelectElement).value)"><option value="legacy">原版 8 AI＋2 AO</option><option value="extended">扩展 v1 · 可变通道</option></select></label>
    <label>监听地址 <select v-model="selected.host"><option v-if="!addresses.includes(selected.host)" :value="selected.host">已失效：{{ selected.host }}</option><option v-for="a in addresses" :key="a">{{ a }}</option></select></label>
    <label>TCP 端口 <input v-model.number="selected.port" type="number" min="1024" max="65535" required></label>
    <label>允许 IPv4 / 网段 <HelpTip text="多个地址用逗号分隔；默认仅允许本机。"/><input :value="selected.allow.join(', ')" @change="selected.allow=($event.target as HTMLInputElement).value.split(',').map(s=>s.trim()).filter(Boolean)"></label>
    <label>客户端自动重新接管 <select v-model="selected.auto_reauthorize"><option :value="true">允许 · 先归零</option><option :value="false">等待再次授权</option></select></label>
    <label v-if="selected.profile==='legacy'">原版 AO 量程 <HelpTip text="原版码值 0 在双极性映射下是 −10 V；人工清零始终请求物理 0 V。扩展输出直接使用物理电压。"/><select v-model="selected.ao_range"><option value="original">中瑞 0–3.3 V</option><option value="bipolar">映射 −10 至 +10 V</option></select></label>
    <label>采样策略 <HelpTip text="保持补点不会增加实际测量细节。"/><select v-model="selected.sampling"><option value="hold">兼容保持 · 补点</option><option value="native" :disabled="selected.profile==='legacy'">真实采样 · 不补点</option></select></label>
    <label v-if="selected.profile==='legacy'">源数据缺口 <HelpTip text="原版报文没有完整的时间缺口字段。暂停模式兼容旧客户端，但不能将恢复前后解释为连续采样；严格模式只停止本卡，并按 TCP 失联策略处理输出。"/><select :value="selected.source_gap_policy||'pause'" @change="selected.source_gap_policy=($event.target as HTMLSelectElement).value"><option value="pause">暂停，恢复后继续</option><option value="strict">结束采集并断开控制连接</option></select></label>
    <label>发送批量 / ms <input v-model.number="selected.send_ms" type="number" min="5" max="1000" required></label><label>积压上限 / ms <input v-model.number="selected.backlog_ms" type="number" min="100" max="10000" required></label>
    <label v-for="kind in (['ai','ao'] as const)" v-show="selected.profile==='extended'" :key="kind">{{kind.toUpperCase()}} 数量 <HelpTip text="纯温度或计数卡可以将 AI、AO 都设为 0，然后勾选读入通道。每个数据块上限为 1 MiB。"/><input type="number" min="0" max="65535" step="1" :value="ws.quantities[selected.id+'/'+kind] ?? selected[kind].length" @input="quantityInput(selected,kind,$event)" @change="quantityApply(selected,kind)"><span v-if="ws.quantities[selected.id+'/'+kind]!==undefined" role="status">请确认有效的整数数量。</span></label>
  </div><p>所属总线：{{ bus }} · {{selected.profile==='legacy'?'原版协议仅映射电压输入与输出；温度、计数请使用扩展卡。':'温度与计数映射为只读，不提供输出权限。'}}</p>
  <p v-if="selected.profile==='legacy'" class="muted" :class="{warning:impossible}">
    原版请求的最低采样率约 1,984 Hz，高于当前目标 {{(1000/(state.period_ms||10)).toFixed(1)}} Hz。请选择兼容保持，或使用扩展卡按真实速率订阅。
  </p>
  <p v-if="selected.profile==='legacy' && selected.ao_range==='bipolar'" class="warning" role="status">
    双极性映射下，DAC 码值 0 指令为 −10 V。人工清零始终请求物理 0 V。
  </p>
  <p v-if="selected.profile==='extended' && !selected.ai.length" class="muted">温度与计数走只读订阅 E112，返回 E1F2。未接传感器时请以有效位为准。</p>
  <div class="bridge-mappings"><div v-for="kind in (['ai','ao'] as const)" :key="kind"><h4>{{kind.toUpperCase()}} 通道映射</h4><select v-if="selected[kind].length>32" :value="page[selected.id+'/'+kind]||0" aria-label="映射页" @change="page[selected.id+'/'+kind]=Number(($event.target as HTMLSelectElement).value)"><option v-for="n in Math.ceil(selected[kind].length/32)" :key="n" :value="n-1">第 {{n}} 页</option></select><div v-for="item in range(selected,kind)" :key="item.index" class="map-row"><label>{{kind.toUpperCase()}}{{kind==='ai'?item.index:item.index+1}} <select v-model="selected[kind][item.index]"><option :value="null">{{kind==='ai'?'未接入 · 固定零':'未映射'}}</option><option v-if="item.value && !(channels[kind]||[]).some(s=>s.id===item.value)" :value="item.value">已失效：{{item.value}}</option><option v-for="source in channels[kind]||[]" :key="source.id" :value="source.id">{{label(source)}}</option></select></label><label v-if="kind==='ao'">权限 <select v-model="selected.ao_writable[item.index]"><option :value="false">只读</option><option :value="true">唯一写入者</option></select></label></div></div></div>
  <div v-if="selected.profile==='extended'"><h4>温度与计数 · 只读映射</h4><label v-for="source in channels.typed||[]" :key="source.id"><input v-model="selected.typed" type="checkbox" :value="source.id">{{label(source)}}</label><p v-if="!(channels.typed||[]).length">当前总线尚无已确认的温度或计数通道。</p></div>
  <div class="group"><button type="button" @click="duplicate">复制为只读卡</button><button type="button" @click="remove">删除本卡</button></div></fieldset>
  <div v-if="saved" role="group" aria-label="本卡下次启动选项"><ParameterField v-for="[key,title] in ([['start_on_boot','启动时监听本卡'],['authorize_on_boot','启动时允许 TCP 写入']] as const)" :key="key" :definition="{path:['bridge','cards',selected.id,key],label:title,kind:'switch',instant:true,help:'拨动即保存，下次冷启动生效。连接后先确认零值，不恢复旧输出。'}" /></div><p v-else>保存本卡后可设置逐卡冷启动选项。</p></article><p v-else>还没有虚拟卡。添加一张卡后配置通道和监听地址。</p>
  <article v-if="selected" class="panel"><h3>本卡运行状态</h3><div class="group"><button :disabled="!mayPublish||!!runtime||!selected.enabled" @click="action('bridge_start',selected.id)">开始监听本卡</button><button :disabled="!permitted||!state?.ready||pendingStop||state?.authorization_available===false||!runtime||runtime.listening===false||!writable||!!runtime.controller||runtime.authorized" @click="action('bridge_authorize',selected.id)">{{writable?'允许 TCP 控制本卡输出':'无需 AO 写入授权'}}</button><button :disabled="!permitted||!runtime" @click="action('bridge_stop',selected.id)">停止本卡并释放输出</button></div>
    <BridgeMonitor :key="bus+'/'+selected.id" :card="runtime && saved ? saved : selected" :runtime="runtime" :writable="writable"/>
  </article>
</section><p v-else>正在读取桥接配置…</p>
</template>
