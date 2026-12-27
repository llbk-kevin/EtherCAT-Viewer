import { afterEach, describe, expect, it, vi } from 'vitest'
import { parseHistory, parseRecording, readRecording } from '../../viewer/frontend/src/replay/records'

// 与 recording.csv_rows 一致，None 为空单元格，JSON 中的 null 仍是文本。
const recordingId = '7b35f6ae12c34b5dbf08fcd8cb535691'
const scope = { bus_id: 'east', run_id: 'run', connection_epoch: 'epoch' }
const ack = JSON.stringify({ state: 'acknowledged', requested: [-0.5] })
type CsvRow = Record<string, string | number | null>

function sample(seq: number, changes: CsvRow = {}): CsvRow {
  const ns = 100_000_000 + seq * 1_000_000
  return {
    seq, monotonic_ns: ns, mode: 'LIVE', wkc: 10, expected_wkc: 10,
    raw1: 4096, ai_v1: 1.25, valid1: 'True', flags1: '{"error":false,"overrange":false}',
    ao_v1: -0.5, ao_valid: 'True', target_period_ms: 1, interval_ms: 1, roundtrip_ms: 0.125,
    host_send_ns: ns, host_return_ns: ns + 125_000, ai_engineering1: 125, ao_engineering1: -50,
    bus_id: scope.bus_id, typed_channels_json: '[]', run_id: scope.run_id, connection_epoch: scope.connection_epoch,
    cycle_seq: seq, output_confirmation_json: ack, planned_ns: ns, finished_ns: ns + 150_000,
    published_ns: ns + 200_000, consumed_ns: ns + 500_000, scheduled_seq: seq, missed_slots: 0,
    cycle_outcome: 'ok', ordinary_output_confirmation_json: ack, safety_receipt_json: 'null',
    recording_id: recordingId, ...changes,
  }
}

function csv(...rows: CsvRow[]) {
  const columns = Object.keys(rows[0])
  const cell = (value: CsvRow[string]) => {
    const text = String(value ?? '')
    return /[",\r\n]/.test(text) ? '"' + text.replaceAll('"', '""') + '"' : text
  }
  return '\uFEFF' + [columns.join(','), ...rows.map(row => columns.map(key => cell(row[key])).join(','))].join('\r\n') + '\r\n'
}

const metadata = {
  ...scope, format_version: 1, recording_id: recordingId, state: 'complete', tail: 'complete',
  samples: 1, dropped_samples: 0, channels: [
    { column: 'ao_v1', id: 'out:AO1', kind: 'ao', name: '激励', unit: 'V' },
    { column: 'ai_v1', id: 'in:AI1', kind: 'ai', name: '回环输入', unit: 'V' },
  ],
}

function series(data: ReturnType<typeof parseRecording>, id: string) {
  const index = data.channels.findIndex(channel => channel.id === id)
  expect(index).toBeGreaterThanOrEqual(0)
  return data.rows.map(row => row.values[index])
}

describe('录制 CSV 离线回放', () => {
  it('识别 BOM、CRLF 和 JSON 引号，按配套说明的列名映射电压，不用工程量替换电压', () => {
    const data = parseRecording(csv(sample(40)), metadata)
    expect(series(data, 'in:AI1')).toEqual([1.25])
    expect(series(data, 'out:AO1')).toEqual([-0.5])
    expect(data.channels.find(c => c.id === 'in:AI1')).toMatchObject({ label: expect.stringContaining('回环输入'), unit: 'V' })
  })

  it('旧录制没有录制 ID 和配套映射时仅按列标识电压，空值与真实零值分开', () => {
    const first = sample(1, { ai_v1: null, valid1: 'False', ai_engineering1: null, ao_v1: 0 })
    const second = sample(2, { ai_v1: 0, ao_v1: null, ao_valid: 'False', ao_engineering1: null })
    for (const row of [first, second]) delete row.recording_id
    const data = parseRecording(csv(first, second))
    expect(series(data, 'ai_v1')).toEqual([null, 0])
    expect(series(data, 'ao_v1')).toEqual([0, null])
    expect(data.channels.find(c => c.id === 'ai_v1')?.label).toContain('未知')
    expect(data.rows[1].time - data.rows[0].time).toBeCloseTo(0.001, 8)
  })

  it('从逐行 JSON 恢复计数和温度，通道换序不串值，未接探头不补零', () => {
    const counter = { id: 'a:CNT1', channel_id: 'a:CNT1', label: '轴 A, "编码器"', kind: 'counter', unit: 'count', valid: true }
    const temp = { id: 'b:RTD1', channel_id: 'b:RTD1', label: '温度', kind: 'temperature', unit: '°C' }
    const data = parseRecording(csv(
      sample(1, { typed_channels_json: JSON.stringify([{ ...counter, value: 2147483647 }, { ...temp, valid: false, value: null }]) }),
      sample(2, { typed_channels_json: JSON.stringify([{ ...temp, valid: true, value: 21.75 }, { ...counter, value: -2147483648 }]) }),
    ))
    expect(data.channels.find(c => c.id === counter.id)).toMatchObject({
      kind: 'counter', unit: '计数', label: expect.stringContaining(counter.label),
    })
    expect(data.channels.find(c => c.id === temp.id)).toMatchObject({ kind: 'temperature', unit: '°C' })
    expect(series(data, counter.id)).toEqual([2147483647, -2147483648])
    expect(series(data, temp.id)).toEqual([null, 21.75])
  })

  it('分别标出源序号缺口和异常回帧，不把请求或保护回执填入未确认的 AO', () => {
    const fault = sample(44, {
      wkc: null, cycle_outcome: 'no_frame', valid1: 'False', raw1: null, ai_v1: null, flags1: 'null',
      ao_valid: 'False', ao_v1: null, ai_engineering1: null, ao_engineering1: null,
      output_confirmation_json: '{"state":"unknown"}', ordinary_output_confirmation_json: '{"state":"unknown","requested":[0.5]}',
      safety_receipt_json: '{"state":"acknowledged","requested":[0]}',
    })
    const data = parseRecording(csv(sample(41), sample(43), fault))
    expect(data.rows.map(row => row.seq)).toEqual([41, 43, 44])
    expect(data.rows[1].gap).toBe(true)
    expect(data.rows[1].issues.join(' ')).not.toContain('调度漏期')
    expect(data.rows[2].issues.join(' ')).toMatch(/WKC/i)
    expect(series(data, 'ao_v1')).toEqual([-0.5, -0.5, null])
  })

  it('实际周期序号连续、计划序号跳过时保留调度漏期', () => {
    const data = parseRecording(csv(sample(1), sample(2, { scheduled_seq: 3, missed_slots: 1, monotonic_ns: 103_000_000, interval_ms: 2 })))
    expect(data.rows[1].gap).toBe(true)
    expect(data.rows[1].issues.join(' ')).toContain('调度漏期')
  })

  it('分块读取含中文、引号和换行的本地录制，末行无需换行符', async () => {
    const text = csv(sample(1, { mode: '采集'.repeat(90000) + ', "第一批"\r\n继续' }), sample(2)).trimEnd()
    const chunks = []
    for await (const chunk of readRecording(new File([text], '回环 1.csv'))) chunks.push(chunk)
    expect(chunks).toEqual([parseRecording(text)])
  })

  it.each([
    ['录制 ID 混合', { recording_id: 'different' }],
    ['总线混合', { bus_id: 'west' }],
    ['单调时钟倒退', { monotonic_ns: 99_000_000, host_send_ns: 99_000_000 }],
    ['类型化 JSON 截断', { typed_channels_json: '[{"value":' }],
    ['输出回执 JSON 截断', { output_confirmation_json: '{"state":' }],
    ['普通目标回执 JSON 截断', { ordinary_output_confirmation_json: '{"state":' }],
    ['保护回执 JSON 截断', { safety_receipt_json: '{' }],
  ] as const)('拒绝%s', (_, change) => {
    expect(() => parseRecording(csv(sample(1), sample(2, change)))).toThrow()
  })

  it.each(['recording_id', 'bus_id', 'run_id', 'connection_epoch'])('拒绝 %s 不匹配的配套说明', field => {
    expect(() => parseRecording(csv(sample(1)), { ...metadata, [field]: 'different' })).toThrow()
  })

  it('缺时间列时不推算采样时刻', () => {
    const row = sample(1)
    delete row.monotonic_ns
    delete row.host_send_ns
    expect(() => parseRecording(csv(row))).toThrow()
  })
})

// diagnostics.History.query 的 bucket_min_max 抽稀可能跳过序号，实际断线由 _chart_rows 插入空行。
function history() {
  const fields = [
    'time_ms', 'interval_ms', 'roundtrip_ms', 'period_ms', 'wkc', 'expected_wkc', 'session', 'run_id', 'bus_id',
    'connection_epoch', 'cycle_seq', 'host_send_ns', 'host_return_ns', 'planned_ns', 'published_ns', 'consumed_ns',
    'finished_ns', 'occurred_ns', 'scheduled_seq', 'missed_slots', 'timeline_ns',
  ]
  const identity = [1, scope.run_id, scope.bus_id, scope.connection_epoch]
  const rows = [
    [1000, 1.25, 0.125, 1, 10, 10, ...identity, 40, 1000000, 1125000, null, null, null, null, null, 40, 0, 1000000],
    [1001, null, null, null, null, null, ...identity, ...Array<null>(11).fill(null)],
    [1002, 0.75, 0.5, 1, 8, 10, ...identity, 42, 3000000, 3500000, null, null, null, null, null, 42, 0, 3000000],
  ]
  return { fields, rows, bus_id: scope.bus_id, decimation: 'bucket_min_max', start_ms: 999, end_ms: 1003 }
}

describe('诊断历史离线回放', () => {
  it('保留断点、异常 WKC、实际周期、有符号抖动和收发耗时', () => {
    const data = parseHistory(history())
    expect(data.rows.map(row => row.seq)).toEqual([40, null, 42])
    const columns = data.channels.map((_, index) => data.rows.map(row => row.values[index]))
    expect(columns).toEqual(expect.arrayContaining([[10, null, 8], [1.25, null, 0.75], [0.25, null, -0.25], [0.125, null, 0.5]]))
    expect(data.rows[1].gap).toBe(true)
    expect(data.rows[2].issues.join(' ')).toMatch(/WKC/i)
  })

  it('抽稀后仅序号不连续不能证明丢样', () => {
    const doc = history()
    doc.rows.splice(1, 1)
    doc.rows[1][doc.fields.indexOf('wkc')] = 10
    const data = parseHistory(doc)
    expect(data.rows.map(row => row.seq)).toEqual([40, 42])
    expect(data.rows[1].gap).toBeFalsy()
    expect(data.rows[1].issues).toEqual([])
  })

  it('拒绝行内的跨总线数据', () => {
    const doc = history()
    doc.rows[2][doc.fields.indexOf('bus_id')] = 'west'
    expect(() => parseHistory(doc)).toThrow()
  })

  it('拒绝时间倒退', () => {
    const doc = history()
    doc.rows.reverse()
    expect(() => parseHistory(doc)).toThrow()
  })

  it('拒绝缺少时间字段的历史文档', () => {
    const doc = history()
    doc.fields.shift()
    for (const row of doc.rows) row.shift()
    expect(() => parseHistory(doc)).toThrow()
  })
})

afterEach(() => { vi.unstubAllGlobals() })

it('两个解析器只读本地输入，不连接服务、不写入浏览器存储', () => {
  const effect = vi.fn()
  for (const key of ['fetch', 'WebSocket', 'XMLHttpRequest']) vi.stubGlobal(key, effect)
  for (const key of ['localStorage', 'sessionStorage']) vi.stubGlobal(key, { setItem: effect, removeItem: effect, clear: effect })
  const doc = history()
  const original = structuredClone({ doc, metadata })
  parseRecording(csv(sample(1)), metadata)
  parseHistory(doc)
  expect({ doc, metadata }).toEqual(original)
  expect(effect).not.toHaveBeenCalled()
})
