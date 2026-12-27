import { channelStatus, unitDisplay } from '../lib/presentation'
import { receiptState } from '../lib/output'

type Info = Record<string,any>
export interface ReplayChannel { id:string; label:string; unit:string; kind:string }
export interface ReplayRow {
  time:number; seq:number|null; values:(number|null)[]; issues:string[]
  gap?:boolean; receipt?:string; safety?:string; wkc?:string
}
export interface ReplayData {
  channels:ReplayChannel[]; rows:ReplayRow[]; source:string; note:string; wallTime:boolean; hasMore?:boolean
}
const maxChannels=1024
const cap=4_000_000
const num=(v:unknown):number|null=>v===null || v===undefined || v==='' || typeof v==='boolean' ||
  typeof v==='string' && !v.trim() || !Number.isFinite(Number(v)) ? null : Number(v)
const yes=(v:string|undefined)=>v==='True'||v==='true'||v==='1'

// 同一解码器接受整段文本与跨块读取的 CSV。双引号内的逗号、换行和 "" 均为字段内容。
class CsvReader {
  private quote=false
  private closing=false
  private field=''
  private row:string[]=[];
  *push(text:string,last=false) {
    for (const c of text) {
      if (this.quote) {
        if (c === '"') { this.quote=false; this.closing=true }
        else this.field+=c
      } else if (c==='"' && this.closing) {
        this.quote=true; this.closing=false; this.field+=c
      } else if (c==='"' && !this.field) this.quote=true
      else if (c===',' || c==='\n') {
        this.row.push(this.field); this.field=''; this.closing=false
        if (c==='\n') {
          if (this.row.length!==1 || this.row[0]) yield this.row
          this.row=[]
        }
      } else if (c!=='\r') {
        if (this.closing || c==='"') throw Error('CSV 引号位置无效')
        this.field+=c
      }
      if (this.row.length>16384 || this.field.length>4_194_304) throw Error('CSV 列数或单个字段过大')
    }
    if (last) {
      if (this.quote) throw Error('CSV 最后一行不完整')
      if (this.field || this.row.length) yield [...this.row,this.field]
    }
  }
}

function jsonCell(value:string|undefined,field:string) {
  if (!value) return null
  try { return JSON.parse(value) } catch { throw Error(field+' 中的 JSON 无效') }
}

class Recording {
  readonly channels:ReplayChannel[]=[]
  readonly columns:number[]=[]
  readonly labels = new Map<string,Info>()
  readonly index = new Map<string,number>()
  rows:ReplayRow[]=[]
  private origin?:number
  private identity?:string
  private prevSlot:number|null=null
  private prevMissed:number|null=null
  private prevEpoch?:string
  private bus=''
  private ident=''
  private readonly voltage:{kind:string; column:string; n:string; id:string}[]=[]
  private readonly typed=new Map<string,number>()
  constructor(header:string[], private info?:Info) {
    header.forEach((name,i)=>{
      if (!name || this.index.has(name)) throw Error('CSV 表头缺失或重复')
      this.index.set(name,i)
    })
    if (!this.index.has('monotonic_ns') || !this.index.has('seq')) throw Error('缺少采样时间或周期序号')
    if (info && (!info.recording_id || !Array.isArray(info.channels))) throw Error('配套 JSON 缺少录制身份或通道说明')
    for (const c of info?.channels || []) {
      if (!c || typeof c.id!=='string') throw Error('配套 JSON 的通道标识无效')
      const key = c.column && c.column!=='typed_channels_json' ? c.column : c.id
      if (this.labels.has(key)) throw Error('配套 JSON 中通道重复')
      this.labels.set(key,c)
    }
    for (const column of header) {
      const match=/^(ai|ao)_v([1-9][0-9]*)$/.exec(column)
      if (!match) continue
      const kind=match[1]!, n=match[2]!, supplied=this.labels.get(column)
      const label = supplied ? [...new Set([supplied.source,supplied.name===supplied.id && supplied.source?'':supplied.name||supplied.id].filter(Boolean))].join(' · ')
        : kind.toUpperCase()+n+' · 来源未知'
      const id=supplied?.id || column
      this.voltage.push({kind,column,n,id})
      this.channels.push({kind,id,label,unit:'V'})
    }
    if (!this.channels.length && !this.index.has('typed_channels_json')) throw Error('缺少电压或类型化通道列')
  }
  add(fields:string[]) {
    if (fields.length!==this.index.size) throw Error('CSV 行宽与表头不符，请检查末尾是否完整')
    const get=(key:string) => fields[this.index.get(key) ?? -1]
    const id=get('recording_id')||'', bus=get('bus_id')||'', epoch=get('connection_epoch')||''
    const scope=JSON.stringify([id,bus,get('run_id')])
    if (this.identity && scope!==this.identity) throw Error('CSV 混合了多个总线、运行或录制编号')
    this.identity=scope; this.bus=bus; this.ident=id
    if (this.info && (id!==this.info.recording_id || bus!==this.info.bus_id ||
        this.info.connection_epoch!=null && String(this.info.connection_epoch)!==epoch ||
        this.info.run_id!=null && String(this.info.run_id)!==get('run_id')))
      throw Error('配套 JSON 与 CSV 不属于同一次录制')
    const stamp=num(get('monotonic_ns')), seq=num(get('cycle_seq') || get('seq'))
    if (stamp==null || seq==null || stamp<0 || !Number.isSafeInteger(seq)) throw Error('记录缺少有效时间或序号')
    this.origin ??= stamp
    const time=(stamp-this.origin)/1e9
    const previous=this.rows.at(-1)
    if (previous && time<previous.time) throw Error('录制时间发生回退，请核对文件')
    const issues:string[]=[], values:(number|null)[]=[]
    const scheduled=num(get('scheduled_seq')),missed=num(get('missed_slots'))
    if (previous && (seq!==previous.seq!+1 || epoch!==this.prevEpoch)) issues.push('源周期中断')
    if (previous && previous.seq!=null && epoch===this.prevEpoch && ((scheduled!=null && this.prevSlot!=null &&
        scheduled-this.prevSlot > seq-previous.seq)
      || (missed!=null && this.prevMissed!=null && missed>this.prevMissed))) issues.push('调度漏期')
    const gap=!!issues.length
    this.prevEpoch=epoch; this.prevSlot=scheduled; this.prevMissed=missed
    const actual=num(get('wkc')), expected=num(get('expected_wkc'))
    const ok=(!this.index.has('wkc') || actual!=null && actual===expected)
      && (!get('cycle_outcome') || get('cycle_outcome')==='ok')
    const wkc=(actual??'—')+' / '+(expected??'—')
    if (!ok) issues.push(actual==null || actual!==expected ? 'WKC '+wkc : '采集帧无效')
    const output=jsonCell(get('output_confirmation_json'),'输出回执')
    const ordinary=jsonCell(get('ordinary_output_confirmation_json'),'普通目标回执')
    const safety=jsonCell(get('safety_receipt_json'),'保护回执')
    if (output && output.state!=='acknowledged' && output.state!=='confirmed') issues.push('输出回执未知')
    if (safety && (safety.cycle?.cycle_seq == null || safety.cycle.cycle_seq===seq))
      issues.push('保护动作 · '+receiptState(safety.state))
    for (const {column,n,kind} of this.voltage) {
      let value=num(get(column))
      if (kind==='ai') {
        const valid=!this.index.has('valid'+n) || yes(get('valid'+n))
        const flags=jsonCell(get('flags'+n),column)
        const status=channelStatus({value,valid,flags:flags??{}})
        if (!ok || status.kind!=='normal') {
          if (ok) issues.push('AI'+n+' · '+status.label)
          value=null
        }
      } else {
        if (output?.state==='acknowledged' && Array.isArray(output.last_ack)) value=num(output.last_ack[Number(n)-1])
        if (!ok || (this.index.has('ao_valid') && !yes(get('ao_valid'))) ||
            (output && !['acknowledged','confirmed'].includes(output.state))) value=null
      }
      values.push(value)
    }
    const typed=jsonCell(get('typed_channels_json'),'类型化通道') ?? []
    if (!Array.isArray(typed)) throw Error('类型化通道数据无效')
    const seen = new Set<string>()
    for (const row of typed) {
      const ident=row?.id||row?.channel_id
      if (!ident || typeof ident!=='string' || seen.has(ident)) throw Error('类型化通道身份无效或重复')
      seen.add(ident)
      let index=this.typed.get(ident)
      if (index===undefined) {
        index=this.channels.length
        this.typed.set(ident,index)
        const entry=this.labels.get(ident)
        this.channels.push({id:ident,kind:row.kind||'typed',label:(entry?.name!==ident && entry?.name)||row.label||ident,
          unit:unitDisplay(row.unit||entry?.unit)})
        for(const other of this.rows) other.values.push(null)
      }
      const state=channelStatus(row)
      values[index]=ok && row.valid===true && state.kind==='normal'?num(row.value):null
      if (ok && values[index]===null) issues.push(this.channels[index]!.label+' · '+state.label)
    }
    if (this.channels.length>maxChannels || this.channels.length*this.rows.length>cap) throw Error('该段通道或样本过多，请拆分录制')
    for (let i=this.voltage.length;i<this.channels.length;i++) if(values[i]===undefined) values[i]=null
    this.rows.push({time,seq,values,issues,gap,wkc,receipt:ordinary||output?receiptState((ordinary||output).state):undefined,
      safety:safety?receiptState(safety.state):undefined})
  }
  result():ReplayData {
    if (!this.rows.length || !this.channels.length) throw Error('本段没有可回放的样本')
    const note=this.info ? ('配置修订 '+(this.info.revision??'未知')+' · '+
      (this.info.state==='complete' && this.info.tail==='complete'?'已完成':'记录未完成或末尾存在缺口，请核对原文件'))
      :'未提供对应的通道说明，原始映射和末尾完整性未知'
    return {channels:[...this.channels],rows:this.rows,wallTime:false,source:[this.info?.bus_name||this.bus,this.ident].filter(Boolean).join(' · ')||'历史录制',note}
  }
}

export function parseRecording(csv:string, metadata?:Info):ReplayData {
  const records=new CsvReader().push(csv.replace(/^\uFEFF/,''),true)
  const recording=new Recording(records.next().value || [],metadata)
  for (const fields of records) recording.add(fields)
  return recording.result()
}

export async function* readRecording(file:File,metadata?:Info):AsyncGenerator<ReplayData> {
  const reader=new CsvReader(),decoder=new TextDecoder('utf-8',{fatal:true})
  let record:Recording|undefined
  const size=512*1024
  for(let i=0;i<file.size;i+=size) {
    const last=i+size>=file.size
    const text=decoder.decode(await file.slice(i,i+size).arrayBuffer(),{stream:!last})
    for (const row of reader.push(text,last)) {
      if (!record) record=new Recording(row,metadata)
      else {
        if(record.rows.length>=Math.min(100000,Math.floor(2_000_000/Math.max(1,record.channels.length)))) {
          yield {...record.result(),hasMore:true}
          const prev=record.rows.at(-1)!
          record.rows=[{...prev,values:prev.values.slice()}]
        }
        record.add(row)
      }
    }
  }
  if (!record) throw Error('录制文件为空')
  yield record.result()
}

export function parseHistory(doc: Info):ReplayData {
  if (!Array.isArray(doc.fields) || !Array.isArray(doc.rows) || !doc.rows.length || doc.rows.length>120000)
    throw Error('诊断文件缺少历史数据或超出显示上限')
  const names=['time_ms','interval_ms','period_ms','roundtrip_ms','wkc','expected_wkc']
  if (names.some(k=>!doc.fields.includes(k))) throw Error('诊断历史字段不全')
  const rows:ReplayRow[]=[]
  let bus=doc.bus_id
  for (const fields of doc.rows) {
    if (!Array.isArray(fields) || fields.length!==doc.fields.length) throw Error('诊断历史行宽错误')
    const get=(name:string)=>num(fields[doc.fields.indexOf(name)])
    const owner=fields[doc.fields.indexOf('bus_id')]
    if (owner!=null && bus!=null && bus!==owner) throw Error('诊断数据来自不同总线，请分别载入')
    bus??=owner
    const stamp=get('time_ms')
    if (stamp===null || (rows.length && stamp/1000<rows.at(-1)!.time)) throw Error('诊断时间无效或发生回退')
    const interval=get('interval_ms'), target=get('period_ms'), roundtrip=get('roundtrip_ms')
    const actual=get('wkc'), expected=get('expected_wkc'), seq=get('cycle_seq')
    const wkc=(actual??'—')+' / '+(expected??'—'), issues:string[]=[]
    const gap=seq===null && interval===null && actual===null && roundtrip===null
    if (gap) issues.push('源数据中断')
    else if (actual===null || actual!==expected) issues.push('WKC '+wkc)
    if (interval!=null && target!=null && interval>target*1.5) issues.push('通信周期延长')
    rows.push({time:stamp/1000,seq,issues,wkc,gap,values:[interval, interval==null||target==null?null:interval-target,roundtrip,actual]})
  }
  const channels = ['实际周期','周期偏差','收发耗时','WKC'].map((label,i)=>({id:label,label,kind:'diagnostic',unit:i===3?'次':'ms'}))
  return {channels,rows,source:bus||'诊断历史',wallTime:true,note:'诊断包为显示用抽稀结果。序号间距不用于推断丢包。'}
}
