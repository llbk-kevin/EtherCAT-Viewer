// @vitest-environment node
import { crc32, deflateRawSync } from 'node:zlib'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { diagnosticEntries } from '../../viewer/frontend/src/replay/archive'
import { parseHistory, readRecording } from '../../viewer/frontend/src/replay/records'

const filename = '诊断历史.json'
const history = (bus: string) => ({
  bus_id: bus, decimation: 'bucket_min_max',
  fields: ['time_ms', 'interval_ms', 'roundtrip_ms', 'period_ms', 'wkc', 'expected_wkc', 'bus_id', 'cycle_seq'],
  rows: [[1000, 1.25, 0.25, 1, 10, 10, bus, 41]],
})
const documentText = JSON.stringify(history('east'))

type Member = {
  name: string
  text: string
  method?: number
  flags?: number
  size?: number
  compressed?: number
  badCRC?: boolean
}

// 构造内存中的单卷 ZIP。允许独立修改声明长度和校验值，超限用例不分配对应的巨型文件。
function zip(members: Member[], commentLength = 0) {
  const files: Buffer[] = [], directory: Buffer[] = []
  let offset = 0
  for (const part of members) {
    const name = Buffer.from(part.name), raw = Buffer.from(part.text)
    const method = part.method ?? 0
    const payload = method === 8 ? deflateRawSync(raw) : raw
    const header = Buffer.alloc(30)
    header.writeUInt32LE(0x04034b50, 0)
    header.writeUInt16LE(20, 4)
    header.writeUInt16LE(0x800 | (part.flags ?? 0), 6)
    header.writeUInt16LE(method, 8)
    header.writeUInt32LE((crc32(raw) ^ Number(!!part.badCRC)) >>> 0, 14)
    header.writeUInt32LE(part.compressed ?? payload.length, 18)
    header.writeUInt32LE(part.size ?? raw.length, 22)
    header.writeUInt16LE(name.length, 26)
    const entry = Buffer.alloc(46)
    entry.writeUInt32LE(0x02014b50, 0)
    entry.writeUInt16LE(20, 4)
    header.copy(entry, 6, 4, 30)
    entry.writeUInt32LE(offset, 42)
    files.push(header, name, payload)
    directory.push(entry, name)
    offset += header.length + name.length + payload.length
  }
  const index = Buffer.concat(directory)
  const end = Buffer.alloc(22 + commentLength)
  end.writeUInt32LE(0x06054b50, 0)
  end.writeUInt16LE(members.length, 8)
  end.writeUInt16LE(members.length, 10)
  end.writeUInt32LE(index.length, 12)
  end.writeUInt32LE(offset, 16)
  end.writeUInt16LE(commentLength, 20)
  return Buffer.concat([...files, index, end])
}

const archive = (bytes: Uint8Array) => new Blob([Uint8Array.from(bytes)], { type: 'application/zip' })
async function open(bytes: Uint8Array) {
  const [entry] = await diagnosticEntries(archive(bytes))
  return entry.load()
}

const network = vi.fn()
beforeEach(() => {
  network.mockClear()
  for (const key of ['fetch', 'WebSocket', 'XMLHttpRequest']) vi.stubGlobal(key, network)
})
afterEach(() => {
  vi.unstubAllGlobals()
  expect(network).not.toHaveBeenCalled()
})

describe.each([{ format: 'stored', method: 0 }, { format: 'deflate-raw', method: 8 }])('诊断 ZIP · $format', ({ method }) => {
  const member = { name: filename, text: documentText, method }

  it('按实际 UTF-8 字节数解包根目录诊断历史', async () => {
    const text = JSON.stringify(history('东侧总线'))
    const doc = await open(zip([{ ...member, text }]))
    expect(doc).toEqual(history('东侧总线'))
    expect(parseHistory(doc).rows[0].seq).toBe(41)
  })

  it.each([-1, 1])('拒绝声明与实际解压长度差 %i 字节的历史', async delta => {
    await expect(open(zip([{ ...member, size: Buffer.byteLength(member.text) + delta }]))).rejects.toThrow()
  })

  it('长度相同但 CRC 不符时拒绝读取', async () => {
    await expect(open(zip([{ ...member, badCRC: true }]))).rejects.toThrow(/CRC/)
  })

  it.each(['size', 'compressed'])('拒绝超过 48 MiB 的 %s 声明', async key => {
    await expect(open(zip([{ ...member, [key]: 48 * 1024 * 1024 + 1 }]))).rejects.toThrow(/大小|限制/)
  })
})

describe('诊断 ZIP 目录与内容校验', () => {
  const member = { name: filename, text: documentText }

  it('分开加载不同总线的历史，不读取无关事件和状态文件', async () => {
    const unrelated = [
      { name: 'events.jsonl', text: '事件内容不属于历史 JSON' },
      { name: 'east/诊断状态.json', text: '损坏的状态', badCRC: true },
      { name: 'east/备份/' + filename, text: '嵌套目录中的同名文件' },
    ]
    // 满长度 ZIP 注释使目录尾部扫描不会碰巧包含前面的事件内容。
    const file = archive(zip([
      ...unrelated,
      { ...member, name: 'east/' + filename },
      { name: 'west/' + filename, text: JSON.stringify(history('west')), method: 8 },
    ], 65535))
    const firstHistory = unrelated.reduce((n, part) => n + 30 + Buffer.byteLength(part.name) + Buffer.byteLength(part.text), 0)
    const slice = vi.spyOn(file, 'slice')
    const entries = await diagnosticEntries(file)
    expect(entries.map(entry => entry.label).sort()).toEqual(['east/' + filename, 'west/' + filename])
    for (const bus of ['west', 'east']) {
      const entry = entries.find(item => item.label === bus + '/' + filename)!
      expect(await entry.load()).toEqual(history(bus))
    }
    expect(slice.mock.calls.every(([start]) => (start ?? 0) >= firstHistory)).toBe(true)
  })

  it('其他总线的损坏条目不影响所选总线', async () => {
    const entries = await diagnosticEntries(archive(zip([
      { ...member, name: 'west/' + filename, badCRC: true },
      { ...member, name: 'east/' + filename },
    ])))
    await expect(entries.find(e => e.label.startsWith('east/'))!.load()).resolves.toEqual(history('east'))
    await expect(entries.find(e => e.label.startsWith('west/'))!.load()).rejects.toThrow(/CRC/)
  })

  it('拒绝子目录总线与历史内容不一致的文件', async () => {
    await expect(open(zip([{ ...member, name: 'west/' + filename }]))).rejects.toThrow()
  })

  it.each([filename, 'east/' + filename])('拒绝目录中重复的历史条目 %s', async name => {
    const bytes = zip([{ ...member, name }, { ...member, name, method: 8 }])
    await expect(diagnosticEntries(archive(bytes))).rejects.toThrow()
  })

  it('拒绝普通 ZIP、非 ZIP 和截断的目录尾', async () => {
    await expect(diagnosticEntries(archive(zip([{ name: 'history.json', text: documentText }])))).rejects.toThrow()
    await expect(diagnosticEntries(new Blob([documentText]))).rejects.toThrow()
    await expect(diagnosticEntries(archive(zip([member]).subarray(0, -1)))).rejects.toThrow()
  })

  it.each([
    ['加密', { flags: 1 }],
    ['不支持的压缩方式', { method: 12 }],
    ['内容截断', { compressed: 50000 }],
    ['JSON 损坏', { text: '{"fields":' }],
  ] as const)('拒绝%s的历史条目', async (_, changes) => {
    await expect(open(zip([{ ...member, ...changes }]))).rejects.toThrow()
  })

  it('同名 JSON 缺少诊断历史字段时无法作为回放加载', async () => {
    const doc = await open(zip([{ ...member, text: '{"rows":[[]]}' }]))
    expect(() => parseHistory(doc)).toThrow()
  })

  it.each(['本地文件头', '中央目录'])('拒绝%s损坏的压缩包', async where => {
    const bytes = zip([member])
    const central = bytes.readUInt32LE(bytes.length - 6)
    bytes[where === '中央目录' ? central : 0] = 0
    await expect(open(bytes)).rejects.toThrow()
  })

  it.each(['条目数量', '目录长度'])('拒绝%s超限，避免按伪造声明分配内存', async field => {
    const bytes = zip([member])
    if (field === '条目数量') bytes.writeUInt16LE(4097, bytes.length - 12)
    else bytes.writeUInt32LE(2 * 1024 * 1024 + 1, bytes.length - 10)
    await expect(diagnosticEntries(archive(bytes))).rejects.toThrow(/目录.*限制/)
  })
})

function fullSegment() {
  const rows = Array.from({ length: 100000 }, (_, i) => [i + 1, (i + 1) * 1e6, 0.5, '[]'].join(','))
  return 'seq,monotonic_ns,ai_v1,typed_channels_json\r\n' + rows.join('\r\n') + '\r\n'
}

it('CSV 恰好填满一段时不提示还有下一段', async () => {
  const stream = readRecording(new File([fullSegment()], '整段.csv'))
  const first = await stream.next()
  if (first.done) throw Error('缺少第一段')
  expect(first.value.rows).toHaveLength(100000)
  expect(first.value.hasMore).toBeFalsy()
  expect((await stream.next()).done).toBe(true)
})

it('CSV 分段保留交界处的缺口和时间，新出现的类型化通道不回写上一段', async () => {
  const typed = JSON.stringify([{ id: 'm:CNT1', kind: 'counter', unit: 'count', value: 42, valid: true }]).replaceAll('"', '""')
  const file = new File([fullSegment(), '100002,100002000000,1,"' + typed + '"'], '回环.csv')
  const stream = readRecording(file)
  const first = await stream.next()
  const second = await stream.next()
  if (first.done || second.done) throw Error('缺少交界处的样本段')
  expect(first.value.hasMore).toBe(true)
  expect(second.value.hasMore).toBeFalsy()
  expect(first.value.rows).toHaveLength(100000)
  expect(first.value.channels.map(c => c.id)).toEqual(['ai_v1'])
  expect(first.value.rows.at(-1)).toMatchObject({ seq: 100000, values: [0.5] })
  expect(second.value.rows.map(r => r.seq)).toEqual([100000, 100002])
  expect(second.value.rows[0].values).toEqual([0.5, null])
  expect(second.value.rows[1]).toMatchObject({ gap: true, values: [1, 42] })
  expect(second.value.rows[1].time).toBeCloseTo(100.001, 8)
  expect((await stream.next()).done).toBe(true)
})
