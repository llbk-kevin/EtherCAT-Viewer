import { parseRecording } from './records'

// Fixed educational trace, isolated from live telemetry and hardware paths.
export function example() {
  const rows=['seq,monotonic_ns,wkc,expected_wkc,ao_v2,ai_v1,ao_v7,ai_v8,valid1,valid8,ao_valid,bus_id,recording_id,scheduled_seq,missed_slots']
  for (let i=0;i<=1200;i++) {
    if (i>=810 && i<=818) continue
    const ok=i!==374
    const goal=(n:number)=>Math.sin(Math.PI*n/130)*.5
    const ramp=(n:number)=>(n%200<100?1:-1)*.8
    rows.push([i,i*10_000_000,ok?10:-1,10,goal(i),goal(i-2)*.984,ramp(i),ramp(i-1)*.992,ok,ok,ok,
      '回放样例','example',i+(i>=560?1:0),i>=560?1:0].join(','))
  }
  return parseRecording(rows.join('\n'),{recording_id:'example',bus_id:'回放样例',state:'complete',tail:'complete',revision:1,
    channels:[
      {column:'ao_v2',name:'耦合器 1 / EL4134 / AO2',id:'out-1'},
      {column:'ai_v1',name:'耦合器 1 / EL3104 / AI1',id:'in-1'},
      {column:'ao_v7',name:'耦合器 2 / EL4134 / AO3',id:'out-2'},
      {column:'ai_v8',name:'耦合器 2 / EL3104 / AI4',id:'in-2'},
    ]})
}
