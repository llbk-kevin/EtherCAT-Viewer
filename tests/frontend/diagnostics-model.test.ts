import {describe,expect,it} from 'vitest'
import {escLines,fragmentData,type FaultEvent} from '../../viewer/frontend/src/components/diagnostics/model'
const row=(seq:number,value=1): (string|number|null)[] => [1000+seq,value,0.2,1,8,null,'run','bus',1,0,seq]
function event(extra:Partial<FaultEvent>):FaultEvent{return {event_id:'e',revision:1,time_ms:1000,category:'runtime',severity:'error',message:'故障',fragment_state:'missing',...extra}}
describe('故障片段真实性',()=>{
 it('按周期身份去重，并在已确认缺失处断线',()=>{const r=fragmentData(event({before:{rows:[row(1),row(2)]},after:{rows:[row(2),row(4)]},coverage:{received_cycles:3,known_missing_cycles:1,missing_ranges:[[3,3]],expected_cycles:4}}));expect(r.data[0]).toHaveLength(4);expect(r.data[1]).toEqual([1,1,null,1]);expect(r.caption).toContain('已确认缺失 1 周期')})
 it('空片段和未取得锚点明确标示',()=>{const r=fragmentData(event({coverage:{anchor_present:false,received_cycles:0,expected_cycles:null}}));expect(r.data[0]).toEqual([]);expect(r.caption).toContain('未取得故障锚点周期');expect(r.caption).toContain('应有周期数未知')})
 it('调度跳过即使序号连续仍断线',()=>{const r=fragmentData(event({before:{rows:[row(1),row(2)]},coverage:{received_cycles:2,schedule_gaps:[{previous_cycle_seq:1,next_cycle_seq:2}]}}));expect(r.data[1]).toEqual([1,null,1])})
})
describe('ESC 计数',()=>{it('区分饱和、复位和预算延后',()=>{const lines=escLines({fields:{errors:{status:'ok'},lost_link:{status:'deferred'},watchdog:{status:'pending'}},counter_changes:{errors:[{name:'rx_error',port:1,value:255,saturated:true,minimum_delta:2},{name:'lost_link',port:2,value:2,reset_suspected:true}]}}).join(' ');expect(lines).toContain('端口 1');expect(lines).toContain('已饱和');expect(lines).toContain('可能已复位');expect(lines).toContain('周期预算不足')})})
