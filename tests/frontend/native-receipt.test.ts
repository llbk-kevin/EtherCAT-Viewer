import { expect, it } from 'vitest'
import { acknowledgedVoltage, receiptState } from '../../viewer/frontend/src/lib/output'
import { parseRecording } from '../../viewer/frontend/src/replay/records'
import type { Sample } from '../../viewer/frontend/src/types'
import source from './receipt-sequence.csv?raw'

// pytest 每次从 test_engine.exe --wire-fixture 重新编码并核对这份 CSV。
it('原生四帧样本的普通电压和保护回执在离线回放中保持独立', () => {
  const { rows } = parseRecording(source)
  expect(rows.map(r => r.seq)).toEqual([1, 2, 1015, 1017])
  expect(rows.map(r => r.values)).toEqual([[0], [0], [null], [null]])
  expect(rows.map(r => r.wkc)).toEqual(['3 / 3', '3 / 3', '-1 / 3', '1 / 3'])
  expect(rows.map(r => r.safety)).toEqual([receiptState('acknowledged'), undefined, undefined, receiptState('acknowledged')])
  expect(rows[3]!.receipt).toBe(receiptState('unknown'))
  expect(rows[2]!.gap).toBe(true)
  expect(rows[3]!.gap).toBe(true)
})

it('实时曲线与原生 CSV 对无效目标使用相同的空值', () => {
  const { rows } = parseRecording(source)
  const flags = [true, true, false, false]
  const last = [0, 0, 1, -0.5]
  for (const [i, row] of rows.entries()) {
    const sample = { ao_valid: flags[i], output_confirmation: {
      state: flags[i] ? 'acknowledged' : 'unknown', last_ack: [last[i]],
    } } as Sample
    expect(acknowledgedVoltage(sample, 0)).toBe(row.values[0])
  }
})
