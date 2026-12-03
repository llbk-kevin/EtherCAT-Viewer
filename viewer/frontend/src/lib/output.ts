import type { BusStatus, Sample, WireRecord } from '../types'

function cycle(receipt?: WireRecord | null): number {
  return Math.max(receipt?.attempt_cycle?.cycle_seq ?? -1, receipt?.last_ack_cycle?.cycle_seq ?? -1, receipt?.safety_cycle?.cycle_seq ?? -1)
}
export function latestOutput(status: BusStatus, sample?: Sample | null): WireRecord | null {
  const current = status.output_confirmation
  const sameScope = sample && ['bus_id', 'run_id', 'connection_epoch', 'session'].every(key => status[key] === sample[key])
  const captured = sameScope ? sample?.output_confirmation : null
  if (status.connection !== 'OP' || status.status_pending) return current ? { ...current, state: 'unknown' } : captured ? { ...captured, state: 'unknown' } : null
  if (current?.state === 'unknown' && cycle(current) < 0) return current
  if (!current) return captured || null
  if (!captured) return current
  return cycle(captured) > cycle(current) ? captured : current
}
export function acknowledgedVoltage(sample: Sample, index: number): number | null {
  const receipt = sample.output_confirmation
  if (!sample.ao_valid || receipt?.state !== 'acknowledged') return null
  const value = receipt.last_ack?.[index]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}
export function receiptState(state?: string) {
  return ({ acknowledged: '已获通信回执', unknown: '回执未知', requested: '等待回执', not_requested: '未请求' } as Record<string, string>)[state || ''] || '回执未知'
}
export function latestSafety(status: BusStatus, sample?: Sample | null): NonNullable<Sample['safety_receipt']> | null {
  const same = (value: WireRecord | null | undefined) => value && ['bus_id', 'run_id', 'connection_epoch', 'session'].every(key => value[key] === status[key] || key === 'session' && value[key] == null)
  const current = status.safety_receipt
  const captured = same(sample) ? sample?.safety_receipt : null
  if (!current) return captured || null
  if (!captured) return current
  // 关闭清零没有周期编号，身份来自包含它的当前状态；不能因此输给较旧的周期回执。
  const currentScope = !current.cycle || same(current.cycle)
  const capturedScope = !captured.cycle || same(captured.cycle)
  if (capturedScope && !currentScope) return captured
  if (currentScope && !capturedScope) return current
  const a = current.occurred_ns ?? current.return_ns ?? current.send_ns ?? 0
  const b = captured.occurred_ns ?? captured.return_ns ?? captured.send_ns ?? 0
  if (!a && current.state === 'unknown') return current
  if (b > a || b === a && (captured.cycle?.cycle_seq ?? -1) > (current.cycle?.cycle_seq ?? -1)) return captured
  return current
}
export function voltageText(value: unknown) { return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(3) + ' V' : '—' }
