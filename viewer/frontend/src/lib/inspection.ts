import type { BusConfig, BusStatus, Channel, WireRecord } from '../types'
import { channelOrigin, unitDisplay } from './presentation'

export const headings = ['总线','设备路径','稳定通道 ID','通道名','单位','电气校准','失联动作','当前控制方',
  '虚拟卡','TCP 端口','虚拟通道','映射权限','输出量程','下次启动']
export const sensitive = ['网卡标识','监听地址','客户端地址']
function fault(rule:WireRecord|undefined,source:string) {
  if(!rule) return source==='web'?'继续原任务':'归零'
  if(rule.action==='value') return '指定 '+rule.voltage+' V'
  return ({hold:'保持',zero:'归零',continue:'继续原任务'} as Record<string,string>)[rule.action]||'未知'
}
export function inspection(config:BusConfig, status:BusStatus, includeAddresses=false) {
  const groups=config.topology.channels
  const available=[...groups.ai,...groups.ao,...groups.typed]
  const sources=new Map(available.map(c=>[c.id,c]))
  const fresh=status.connection==='OP' && !status.status_pending &&
    (!status.bus_id || status.bus_id===config.id) && (!status.fingerprint || status.fingerprint===config.topology.fingerprint)
  const outputIndex=new Map((status.channels?.ao || []).map((c,i)=>[c.id,i]))
  const used=new Set<string>(), rows:string[][]=[]
  const cards=config.bridge.cards
  const cardNames=new Map(cards.map(c=>[c.id,c.name]))
  function add(channel?: Channel, card?:WireRecord, type?:string,index=0,id?:string|null) {
    const profile=channel ? config.channels[channel.id] : null
    const position=channel?outputIndex.get(channel.id):undefined
    const controller=position==null?undefined:status.output_owners?.[position]
    const write=type==='ao' && card?.ao_writable?.[index] && channel
    const virtual=!card?'—':type==='ai'?'AI'+index:type==='ao'?'AO'+(index+1):type==='typed'?'只读 ID '+id:'—'
    const origin=channel?channelOrigin(channel):id?'映射已失效':type==='ai'?'未接入 · 固定零':'未映射'
    const output=type==='ao' || channel?.kind==='ao'
    const policies=channel && output ? ['bus','web','tcp'].map((s,i)=>
      ['总线','网页','TCP'][i]+' '+fault(config.faults.policies?.[s]?.[channel.id],s)).join(' / ') : '—'
    const owner=output && channel ? !fresh||!controller?'未知':
      controller==='web'?'网页':controller==='locked'?'锁定':'TCP · '+(cardNames.get(controller)||controller) : '—'
    const waiting=!config.startup.auto_connect?'网卡需手动连接':!config.topology.confirmed?'待核对拓扑':'自动连接'
    const listening=card ? (!card.enabled?'停用':!card.start_on_boot?'手动监听':!config.startup.auto_connect?'等待网卡':
      card.authorize_on_boot && write?'启动后允许写入':'仅监听'):''
    const scaled=output && card?.profile==='legacy' ? card?.ao_range==='bipolar'?'±10 V · 码 0 为 −10 V':'0–3.3 V' : '±10 V'
    const row=[config.name, origin,id||'—',profile?.name||'—',
      [channel?.unit?unitDisplay(channel.unit):'—',profile?.engineering?.enabled?profile.engineering.unit:''].filter(Boolean).join(' / '),
      channel&&['ai','ao'].includes(type||'')?(profile?.calibration?.enabled?'已开启':'已关闭'):'—',policies,owner,
      card?.name||'未分配',card?String(card.port):'—',virtual,
      !channel?'无':!card?'未映射':write?(card.enabled?'可写':'已停用'):'只读',
      output?scaled:'—',[waiting,listening].filter(Boolean).join(' / ')]
    if(includeAddresses) {
      const live = fresh && card && status.bridge?.cards?.find((c:WireRecord)=>c.id===card.id)
      row.push(config.hardware.interface||'—',card?.host||'—',live?.sessions?.map((s:WireRecord)=>s.peer).join(' / ')||'—')
    }
    rows.push(row)
  }
  for(const card of cards) for(const type of ['ai','ao','typed']) {
    const mapping=card[type] as (string|null)[] | undefined
    mapping?.forEach((id,index)=>{
      if(id) used.add(id)
      add(id?sources.get(id):undefined,card,type,index,id)
    })
  }
  for (const channel of available) if(!used.has(channel.id))
    add(channel,undefined,channel.kind|| (groups.ao.includes(channel)?'ao':groups.ai.includes(channel)?'ai':'typed'),0,channel.id)
  return {columns:includeAddresses?[...headings,...sensitive]:headings,rows}
}

export function safeCsv(rows: string[][]) {
  const cell=(value:string)=>{
    const text=String(value)
    const escaped=/^[\s\uFEFF]*[=+\-@]/.test(text)?"'"+text:text
    return '"'+escaped.replaceAll('"','""')+'"'
  }
  return '\uFEFF'+rows.map(row=>row.map(cell).join(',')).join('\r\n')+'\r\n'
}
