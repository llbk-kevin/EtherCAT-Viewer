import { describe, expect, it } from 'vitest'
import { acknowledgedVoltage, latestOutput, latestSafety } from '../../viewer/frontend/src/lib/output'
import type { BusStatus, Sample, OutputConfirmation } from '../../viewer/frontend/src/types'

const scope = { bus_id: 'a', run_id: 'run', connection_epoch: 'epoch', session: 1 }
function sample(receipt: OutputConfirmation): Sample {
  return { ...scope, seq: 10, time_ns: 1e9, ai: [], ao: [.5], ao_valid: true, output_confirmation: receipt }
}
describe('普通回执与当前保护确认必须分开', () => {
  it('普通PDO已回执但保护目标未知时，当前输出和曲线都留缺口', () => {
    const row = sample({ state: 'unknown', requested: [0], last_ack: [.5], attempt_cycle: { cycle_seq: 10 }, safety_state: 'unknown' })
    expect(acknowledgedVoltage(row, 0)).toBeNull()
    expect(latestOutput({ ...scope, connection: 'OP' }, row)?.state).toBe('unknown')
  })
  it('同周期安全目标已回执时，不能显示普通交换中的旧电压', () => {
    const row = sample({ state: 'acknowledged', requested: [0], last_ack: [0], attempt_cycle: { cycle_seq: 10 }, safety_state: 'acknowledged' })
    expect(row.ao[0]).toBe(.5)
    expect(acknowledgedVoltage(row, 0)).toBe(0)
  })
  it('显式未知及断开状态不会被上次样本的回执恢复成当前确认', () => {
    const row = sample({ state: 'acknowledged', last_ack: [.5], attempt_cycle: { cycle_seq: 9 } })
    expect(latestOutput({ ...scope, connection: 'OP', output_confirmation: { state: 'unknown', last_ack: [.5] } }, row)?.state).toBe('unknown')
    expect(latestOutput({ ...scope, connection: 'DISCONNECTED' }, row)?.state).toBe('unknown')
    expect(latestOutput({ ...scope, connection_epoch: 'next', connection: 'OP' }, row)).toBeNull()
    expect(latestOutput({ ...scope, connection: 'OP', status_pending: true }, row)?.state).toBe('unknown')
  })
  it('同一连接使用较新周期回执，保留历史回执与请求值', () => {
    const status: BusStatus = { ...scope, connection: 'OP', output_confirmation: { state: 'acknowledged', requested: [.5], last_ack: [.5], attempt_cycle: { cycle_seq: 9 } } }
    const row = sample({ state: 'unknown', requested: [0], last_ack: [.5], attempt_cycle: { cycle_seq: 10 }, safety_state: 'unknown' })
    expect(latestOutput(status, row)).toMatchObject({ state: 'unknown', requested: [0], last_ack: [.5] })
  })
  it('终止态的当前输出未知，不能把历史成功保护误配为未请求', () => {
    const receipt = { state: 'acknowledged', requested: [0], cycle: { ...scope, cycle_seq: 10 }, occurred_ns: 1100 }
    const row = sample({ state: 'unknown', safety_requested: null, safety_state: 'not_requested' })
    row.safety_receipt = receipt
    const status: BusStatus = { ...scope, connection: 'FAULT', output_confirmation: row.output_confirmation }
    expect(latestOutput(status, row)?.state).toBe('unknown')
    expect(latestSafety(status, row)).toEqual(receipt)
    expect(latestSafety({ ...status, safety_receipt: receipt }, null)).toEqual(receipt)
    const closing = { state: 'unknown', requested: [0], occurred_ns: 1200 }
    expect(latestSafety({ ...status, safety_receipt: closing }, row)).toEqual(closing)
    expect(latestSafety({ ...status, safety_receipt: { ...closing, occurred_ns: 1000 } }, row)).toEqual(receipt)
  })
})
