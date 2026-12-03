export type PointRow = (number|string|null)[]
export type FaultEvent = {event_id:string;revision:number;time_ms:number;time?:string;category:string;severity:string;message:string;fragment_state:string;before?:{rows:PointRow[]};after?:{rows:PointRow[]};coverage?:any;[key:string]:any}
export const fragmentLabels:Record<string,string>={complete:'片段完整',missing:'片段有缺失',incomplete:'片段未完成',expired:'片段已过期',collecting:'故障后片段采集中'}
export function fragmentData(event:FaultEvent){
 const source=[...(event.before?.rows||[]),...(event.after?.rows||[])].sort((a,b)=>Number(a[0])-Number(b[0])),seen=new Set<string>(),rows:PointRow[]=[]
 for(const row of source){const key=JSON.stringify(row[10]!=null?['cycle',...row.slice(6,11)]:['point',...row]);if(!seen.has(key)){seen.add(key);rows.push(row)}}
 const coverage=event.coverage,ranges:number[][]=coverage?.missing_ranges||[],schedule:any[]=coverage?.schedule_gaps||[],data:[number[],(number|null)[],(number|null)[],(number|null)[],(number|null)[]]=[[],[],[],[],[]]
 const entire=coverage?.received_cycles===rows.filter(r=>r[10]!=null).length;let previous:PointRow|null=null,gapIndex=0,scheduleIndex=0,displayed=0
 function gap(x:number){data[0].push(x/1000);for(let i=1;i<5;i++)(data[i] as (number|null)[]).push(null)}
 for(const row of rows){if(row[10]==null&&row.slice(1,6).every(v=>v==null)){gap(Number(row[0]));previous=null;continue}
  if(previous){const different=previous.slice(6,10).some((v,i)=>v!==row[i+6]),left=Number(previous[10]),right=Number(row[10]),sequenced=previous[10]!=null&&row[10]!=null
   while(sequenced&&gapIndex<ranges.length&&ranges[gapIndex]![1]!<=left)gapIndex++
   const reported=sequenced&&gapIndex<ranges.length&&ranges[gapIndex]![0]!<right&&ranges[gapIndex]![1]!>left
   while(sequenced&&scheduleIndex<schedule.length&&schedule[scheduleIndex].next_cycle_seq<=left)scheduleIndex++
   const skipped=sequenced&&scheduleIndex<schedule.length&&schedule[scheduleIndex].previous_cycle_seq<right&&schedule[scheduleIndex].next_cycle_seq>left
   const slot=row.length>=21&&previous.length>=21&&row[19]!=null&&previous[19]!=null&&Number(row[19])>Number(previous[19]),period=Math.max(Number(previous[3]||0),Number(row[3]||0))
   if(different||reported||skipped||slot||sequenced&&entire&&right>left+1||period>0&&Number(row[1])>period*1.5)gap((Number(previous[0])+Number(row[0]))/2)
  }
  data[0].push(Number(row[0])/1000);data[1].push(row[1]==null?null:Number(row[1]));data[2].push(row[1]==null||row[3]==null?null:Number(row[1])-Number(row[3]));data[3].push(row[2]==null?null:Number(row[2]));data[4].push(row[4]==null?null:Number(row[4]));previous=row;displayed++
 }
 const parts=[fragmentLabels[event.fragment_state]||'历史片段'];if(coverage){parts.push(coverage.expected_cycles==null?'应有周期数未知':'应有 '+coverage.expected_cycles+' 周期',coverage.received_cycles==null?'实收周期数未知':'实收 '+coverage.received_cycles+' 周期');if(coverage.known_missing_cycles>0){const list=ranges.slice(0,3).map(([a,b])=>a===b?String(a):a+'–'+b);parts.push('已确认缺失 '+coverage.known_missing_cycles+' 周期'+(list.length?'（序号 '+list.join('、')+(ranges.length>list.length?' 等':'')+'）':''))}if(coverage.schedule_status){parts.push('应有计划时隙 '+(coverage.expected_scheduled_slots??'未知'));parts.push(coverage.missed_scheduled_slots!=null?'调度漏期 '+coverage.missed_scheduled_slots+' 个时隙':'调度漏期总数未知'+(coverage.known_missed_scheduled_slots>0?'，已证实 '+coverage.known_missed_scheduled_slots+' 个时隙':''))}if(coverage.anchor_present===false)parts.push('未取得故障锚点周期');if(coverage.left_covered===false||coverage.right_covered===false)parts.push('窗口边界尚未覆盖完整')}else parts.push('历史记录未保存原始周期覆盖数')
 parts.push(displayed+' 个显示样本');if(rows.length)parts.push(new Date(Number(rows[0]![0])).toLocaleTimeString()+' 至 '+new Date(Number(rows[rows.length-1]![0])).toLocaleTimeString());return {data,caption:parts.join(' · ')}
}
const escLabels:Record<string,string>={invalid_frame:'无效帧',rx_error:'接收错误',forwarded_rx_error:'转发错误',lost_link:'链路中断',processing_unit_error:'EtherCAT 处理单元错误',pdi0_error:'PDI 接口错误',process_data_watchdog:'过程数据看门狗超时',pdi0_watchdog:'PDI 看门狗超时'}
export function escLines(slave:any):string[]{const lines:string[]=[],metadata=slave.fields!=null,labels:Record<string,string>={errors:'端口及处理单元错误',lost_link:'链路中断计数',watchdog:'看门狗'}
 for(const [block,label] of Object.entries(labels)){const field=slave.fields?.[block],counters=slave.counter_changes?.[block]||[]
  if(metadata&&counters.length&&typeof counters[0].name==='string'&&(!field?.status||field.status==='ok')){lines.push(label+(field?.time_ns!=null?' · 主机单调时间 '+(field.time_ns/1e9).toFixed(3)+' s':''));for(const c of counters){let change=c.saturated?'已饱和，后续增量未知'+(c.minimum_delta>0?'，至少增加 '+c.minimum_delta:''):c.reset_suspected?'读数下降，可能已复位，增量未知':c.delta!=null?(c.delta?'增加 '+c.delta:'无变化'):'首次读数';lines.push((c.port==null?'从站':'端口 '+c.port)+' · '+(escLabels[c.name]||c.name)+' '+(c.value==null?({unsupported:'未实现',unconfigured:'未配置',unknown:'支持状态未知'} as Record<string,string>)[c.availability]||'读数未知':c.value+'（'+change+(c.previous!=null?'，上次 '+c.previous:'')+'）'))}}
  else if(metadata){const why=({deferred:'周期预算不足',pending:'等待本轮读取',unavailable:'从站状态未知',error:'读取失败'} as Record<string,string>)[field?.status]||'尚无有效回读';lines.push(label+' · '+why+(field?.last_success_ns!=null?'，上次成功于主机单调时间 '+(field.last_success_ns/1e9).toFixed(3)+' s':''))}
  else{const raw=slave[block];if(!raw){lines.push(label+' · 读数未知');continue}const reading=(index:number)=>{const value=raw[index],change=slave.counter_changes?.[block]?.[index];return value==null?'未知':value===255?'255（达到饱和值，后续增量未知）':change?.reset?value+'（读数下降，可能已复位）':String(value)};if(block==='errors'){for(let port=0;port<4;port++)lines.push('端口 '+port+' · 无效帧 '+reading(2*port)+'，接收错误 '+reading(2*port+1)+'，转发错误 '+reading(8+port));lines.push('EtherCAT 处理单元错误 '+reading(12)+'，PDI 接口错误 '+reading(13))}else if(block==='lost_link')lines.push(label+' · '+raw.map((_:unknown,i:number)=>'端口 '+i+'：'+reading(i)).join('，'));else lines.push('过程数据看门狗超时 '+reading(2)+'，PDI 看门狗超时 '+reading(3))}
 }
 const wd=slave.process_data_watchdog_status??(slave.watchdog?.length?((slave.watchdog[0]&1)?'active_or_disabled':'expired'):null);lines.push('过程数据看门狗状态 · '+(({expired:'已超时',active_or_disabled:'运行中或已禁用'} as Record<string,string>)[wd]||'未知'));if(!metadata)lines.push('历史原始回读，记录未核实端口与寄存器的支持状态。');return lines
}
export function deviceName(d:any){return d?.label||[d?.position?'从站 '+d.position:'',d?.name].filter(Boolean).join(' · ')||'未知模块'}
