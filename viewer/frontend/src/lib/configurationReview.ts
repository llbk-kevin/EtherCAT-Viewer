import type { WireRecord } from '../types'

const equal = (a: unknown,b: unknown) => JSON.stringify(a) === JSON.stringify(b)
const describe:Record<string,string>={bus:'总线',web:'网页',tcp:'TCP',zero:'归零',hold:'保持',continue:'继续任务',value:'指定电压'}
const on = (value:unknown) => value===true ? '开' : value===false ? '关' : '未设置'
const keyed = (items: WireRecord[] | undefined): Map<string, WireRecord> =>
  new Map((Array.isArray(items)?items:[]).map(row=>[row.id,row]))

export function configurationChanges(before: WireRecord | null, after: WireRecord) {
  const results:string[] = []
  const old = keyed(before?.buses), next = keyed(after.buses)
  for (const [id,bus] of old) if (!next.has(id)) results.push('移除总线 '+(bus.name||id)+' 及其虚拟卡')
  for (const [id,bus] of next) {
    const current = old.get(id)
    const add = (line:string) => results.push((bus.name||id)+' · '+line)
    if (!current) add('新增总线')
    if (current?.hardware?.interface!==bus.hardware?.interface) add('网卡变更，请重新核对专用接口')
    if (current?.topology?.fingerprint!==bus.topology?.fingerprint) add('设备拓扑变化，连接前请核对从站')
    if (current?.startup?.auto_connect!==bus.startup?.auto_connect) add('启动时连接 '+on(bus.startup?.auto_connect))
    const labels = new Map<string,string>()
    for (const config of [current,bus]) for (const group of Object.values(config?.topology?.channels || {})) {
      if (Array.isArray(group)) for (const ch of group) labels.set(ch.id,ch.label || ch.id)
    }
    const name = (id:string) => labels.get(id) || id
    const previousCards=keyed(current?.bridge?.cards), cards=keyed(bus.bridge?.cards)
    for (const [cid,card] of previousCards) if (!cards.has(cid)) add('移除虚拟卡 '+card.name)
    for (const [cid,card] of cards) {
      const last=previousCards.get(cid)
      if (!equal(last,card)) add(card.name+' · '+card.host+':'+card.port+' · 启动监听 '+on(card.start_on_boot)+' · 启动授权 '+on(card.authorize_on_boot))
      for (const [index,channel] of (Array.isArray(card.ao)?card.ao:[]).entries()) {
        if (!channel) continue
        if (card.ao_writable?.[index] === true && (last?.ao?.[index]!==channel || last?.ao_writable?.[index]!==true || card.enabled&&!last?.enabled))
          add('新增写权限 '+card.name+' / AO'+(index+1)+' → '+name(channel))
      }
      if (card.ao?.length && !Array.isArray(card.ao_writable)) add(card.name+' 缺少明确的 AO 可写权限，请核对')
    }
    for (const channel of new Set([...Object.keys(current?.channels||{}), ...Object.keys(bus.channels||{})])) {
      const a=current?.channels?.[channel], b=bus.channels?.[channel]
      if (!equal(a?.calibration,b?.calibration)) add(name(channel)+' · 电气校准 '+on(b?.calibration?.enabled)+
        (b?.calibration?.enabled?' · 增益 '+b.calibration.gain+' · 偏移 '+b.calibration.offset+' V':''))
      if (!equal(a?.engineering,b?.engineering)) add(name(channel)+' · 物理量映射 '+on(b?.engineering?.enabled)+' '+(b?.engineering?.unit||''))
    }
    for (const source of ['bus','web','tcp']) {
      const prior=current?.faults?.policies?.[source]||{}, rules=bus.faults?.policies?.[source]||{}
      for (const channel of new Set([...Object.keys(prior),...Object.keys(rules)])) {
        const rule = rules[channel]
        if (!equal(prior[channel],rule)) add(name(channel)+' · '+describe[source]+'失联 → '+
          (rule ? (describe[rule.action] || rule.action)+(rule.action==='value'?' '+rule.voltage+' V':'') : '恢复默认'))
      }
    }
  }
  if (!equal(before?.startup,after.startup)) results.push('Windows 登录启动 '+on(after.startup?.login)+
    ' · 打开网页 '+on(after.startup?.open_browser)+' · 控制台最小化 '+on(after.startup?.minimized))
  return results
}
