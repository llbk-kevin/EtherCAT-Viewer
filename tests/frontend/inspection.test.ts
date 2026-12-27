import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import { defineComponent, markRaw, nextTick, reactive } from 'vue'
import InspectionSheet from '../../viewer/frontend/src/components/InspectionSheet.vue'
import ControlPage from '../../viewer/frontend/src/pages/ControlPage.vue'
import { inspection, safeCsv } from '../../viewer/frontend/src/lib/inspection'
import { SampleBuffer } from '../../viewer/frontend/src/lib/samples'
import type { BusConfig, BusStatus, Sample } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))
enableAutoUnmount(afterEach)

function voltage(kind: 'ai' | 'ao', station: number) {
  const model = kind === 'ai' ? 'EL3104' : 'EL4134'
  const module_id = model + '-' + station
  return {
    id: module_id + ':1', module_id, kind, channel: 1, unit: 'V',
    label: '耦合器 ' + station + ' / ' + model + ' / ' + kind.toUpperCase() + '1',
  }
}
const ai1 = voltage('ai', 1), ai2 = voltage('ai', 2)
const ao1 = voltage('ao', 1), ao2 = voltage('ao', 2)
const rtd = { id: 'rtd:1', module_id: 'rtd', kind: 'temperature', unit: '°C', channel: 1, label: 'EL3202 / RTD1' }
const privateValues = ['adapter-test-only', '192.0.2.10', '192.0.2.99:8100']

function fixture(id = 'a') {
  const channels = { ai: [ai1, ai2], ao: [ao1, ao2], typed: [rtd] }
  const config: BusConfig = {
    id, revision: 8, name: '总线 ' + id, topology: { confirmed: true, fingerprint: 'fp', channels },
    hardware: { interface: privateValues[0] }, modules: {}, startup: { auto_connect: true },
    channels: {
      [ao1.id]: { name: '推力', calibration: { enabled: true }, engineering: { enabled: true, unit: 'N' } },
      [ao2.id]: { name: '推力' },
    },
    faults: { policies: { tcp: { [ao1.id]: { action: 'value', voltage: -0.25 } } } },
    bridge: { cards: [
      { id: '1', name: '执行卡', port: 6000, enabled: true, host: privateValues[1], profile: 'legacy',
        ai: [ai1.id, ...Array(7).fill(null)], ao: [ao1.id, null], ao_writable: [true, false],
        ao_range: 'bipolar', start_on_boot: true, authorize_on_boot: true },
      { id: '0', name: '观察卡', port: 7000, enabled: true, profile: 'extended',
        ai: [ai1.id], ao: [ao1.id], ao_writable: [false] },
      { id: 't', name: '测温卡', port: 7001, enabled: true, profile: 'extended', ai: [], ao: [], typed: [rtd.id] },
    ] },
  }
  const state: BusStatus = {
    bus_id: id, run_id: 'run', session: 1, connection_epoch: 1, connection: 'OP', fingerprint: 'fp',
    channels, output_owners: ['1', 'web'], bridge: { cards: [{ id: '1', sessions: [{ peer: privateValues[2] }] }] },
  }
  return { config, state }
}
function records(config: BusConfig, state: BusStatus) {
  const { columns, rows } = inspection(config, state)
  return rows.map(row => Object.fromEntries(columns.map((column, i) => [column, row[i]])))
}

describe('按保存的稳定通道 ID 核对映射与实际归属', () => {
  it('同型号同名 AO 的实时顺序改变，重复映射仍分别列出写权限和同一个实际控制方', () => {
    const { config, state } = fixture()
    state.channels = { ...config.topology.channels, ao: [ao2, ao1] }
    state.output_owners = ['web', '1']
    const rows = records(config, state)
    const shared = rows.filter(row => row['稳定通道 ID'] === ao1.id)
    expect(shared).toHaveLength(2)
    expect(shared).toContainEqual(expect.objectContaining({
      设备路径: ao1.label, 当前控制方: 'TCP · 执行卡', 虚拟卡: '执行卡', 虚拟通道: 'AO1',
      映射权限: '可写', 电气校准: '已开启', 单位: 'V / N', 输出量程: expect.stringContaining('码 0 为 −10 V'),
      失联动作: expect.stringContaining('TCP 指定 -0.25 V'), 下次启动: expect.stringContaining('启动后允许写入'),
    }))
    expect(shared).toContainEqual(expect.objectContaining({
      设备路径: ao1.label, 当前控制方: 'TCP · 执行卡', 虚拟卡: '观察卡', 映射权限: '只读',
    }))
    expect(rows.find(row => row['稳定通道 ID'] === ao2.id)).toMatchObject({
      设备路径: ao2.label, 当前控制方: '网页', 虚拟卡: '未分配', 映射权限: '未映射',
    })
    expect(rows.filter(row => row['稳定通道 ID'] === ai1.id).map(row => row['虚拟通道'])).toEqual(['AI0', 'AI0'])
  })

  it('纯 RTD 卡只列温度订阅，不虚构 AI、控制方或输出量程', () => {
    const { config, state } = fixture()
    const rows = records(config, state).filter(row => row['虚拟卡'] === '测温卡')
    expect(rows).toHaveLength(1)
    expect(rows[0]).toMatchObject({
      '稳定通道 ID': rtd.id, 单位: '°C', 虚拟通道: '只读 ID ' + rtd.id, 映射权限: '只读',
      当前控制方: '—', 输出量程: '—', 失联动作: '—',
    })
  })

  it('已失效映射与未接入槽位保留原位置，未分配物理端子不显示虚拟槽号', () => {
    const { config, state } = fixture()
    config.bridge.cards[0].ao[1] = 'old:AO2'
    const rows = records(config, state)
    expect(rows.find(row => row['稳定通道 ID'] === 'old:AO2')).toMatchObject({
      设备路径: '映射已失效', 虚拟通道: 'AO2', 映射权限: '无',
    })
    expect(rows.find(row => row['虚拟通道'] === 'AI1')).toMatchObject({ 设备路径: '未接入 · 固定零', 映射权限: '无' })
    const unassigned = rows.filter(row => row['虚拟卡'] === '未分配')
    expect(unassigned.map(row => row['虚拟通道'])).toEqual(['—', '—'])
  })

  it.each([
    { scenario: '总线未连接', patch: { connection: 'DISCONNECTED' } },
    { scenario: '会话丢失且状态待刷新', patch: { status_pending: true } },
    { scenario: '另一条总线使用相同通道 ID', patch: { bus_id: 'b' } },
    { scenario: '设备拓扑指纹已变化', patch: { fingerprint: 'new-fingerprint' } },
    { scenario: '缺少控制方', patch: { output_owners: [] } },
  ])('$scenario 时控制方为未知，保留配置中的写权限', ({ patch }) => {
    const { config, state } = fixture()
    const row = records(config, { ...state, ...patch }).find(r => r['虚拟卡'] === '执行卡' && r['虚拟通道'] === 'AO1')
    expect(row).toMatchObject({ 当前控制方: '未知', 映射权限: '可写' })
  })
})

it('清单 CSV 使用 UTF-8 BOM 和 CRLF，保留引号、逗号、换行并转义疑似表格公式', () => {
  const csv = safeCsv([['推力,"一"\n二', '一号=输入'], ['=1+1', ' +2', '\t-3', '\uFEFF@A1']])
  expect(csv).toBe('\uFEFF"推力,""一""\n二","一号=输入"\r\n' +
    '"\'=1+1","\' +2","\'\t-3","\'\uFEFF@A1"\r\n')
})

function createStore() {
  const { state, config } = fixture()
  return reactive({
    selectedBusId: 'a', buses: [{ id: 'a', name: '总线 a' }, { id: 'b', name: '总线 b' }],
    config, state, transport: 'online', sampleAvailability: 'live',
    samples: markRaw(new SampleBuffer(16)), sampleVersion: 0, lastSample: null as Sample | null,
    canManage: true, pending: 0, canOutput: () => true, command: vi.fn(), requestSetting: vi.fn(),
  })
}
let store: ReturnType<typeof createStore>
beforeEach(() => {
  store = createStore()
  mocks.store = store
})
afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks() })

describe('现场清单的筛选和导出', () => {
  async function sheet() {
    const page = mount(InspectionSheet)
    const details = page.get<HTMLDetailsElement>('details')
    async function toggle(open: boolean) {
      details.element.open = open
      await details.trigger('toggle')
    }
    await toggle(true)
    const addresses = () => page.get<HTMLInputElement>('input[type="checkbox"]')
    const filter = () => page.get<HTMLInputElement>('input[type="search"]')
    const download = () => page.findAll('button').find(b => b.text().includes('导出'))!
    return { page, addresses, filter, download, toggle }
  }

  it('默认表格和 CSV 不含网卡、监听地址和客户端，主动选择后才导出筛选结果中的地址', async () => {
    const { page, addresses, filter, download } = await sheet()
    // 只捕获内存 Blob，阻断锚点的真实下载。
    const files: Blob[] = []
    vi.spyOn(URL, 'createObjectURL').mockImplementation(blob => {
      files.push(blob as Blob)
      return 'blob:inspection-' + files.length
    })
    vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {})
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    expect(addresses().element.checked).toBe(false)
    await download().trigger('click')
    const defaultCsv = await files[0].text()
    expect(defaultCsv).toContain('测温卡')
    for (const text of [...privateValues, '网卡标识', '监听地址', '客户端地址']) {
      expect(page.get('table').text()).not.toContain(text)
      expect(defaultCsv).not.toContain(text)
    }
    await addresses().setValue(true)
    await filter().setValue('执行卡')
    await download().trigger('click')
    expect(click).toHaveBeenCalledTimes(2)
    const filteredCsv = await files[1].text()
    for (const text of [...privateValues, '网卡标识', '监听地址', '客户端地址']) {
      expect(page.get('table').text()).toContain(text)
      expect(filteredCsv).toContain(text)
    }
    expect(filteredCsv).not.toContain('测温卡')
    expect(filteredCsv).toContain('执行卡')
    await filter().setValue('不存在的卡')
    expect(download().attributes('disabled')).toBeDefined()
    vi.runAllTimers()
    expect(store.command).not.toHaveBeenCalled()
    expect(store.requestSetting).not.toHaveBeenCalled()
  })

  it('关闭再展开或切换总线后恢复隐私默认值，不带入另一条总线的筛选', async () => {
    const { page, filter, addresses, toggle } = await sheet()
    await addresses().setValue(true)
    await toggle(false)
    await toggle(true)
    expect(addresses().element.checked).toBe(false)
    await addresses().setValue(true)
    await filter().setValue('测温卡')
    Object.assign(store, fixture('b'), { selectedBusId: 'b' })
    await nextTick()
    expect(addresses().element.checked).toBe(false)
    expect(filter().element.value).toBe('')
    expect(page.get('tbody').text()).toContain('总线 b')
    expect(page.get('tbody').text()).not.toContain('总线 a')
    expect(page.get('tbody').text()).not.toContain(privateValues[2])
  })

  it.each(['offline', 'stale'])('状态变为 %s 后保留保存的地址，清除旧会话归属与客户端地址', async availability => {
    const { page, addresses } = await sheet()
    await addresses().setValue(true)
    expect(page.get('table').text()).toContain('TCP · 执行卡')
    expect(page.get('table').text()).toContain(privateValues[2])
    if (availability === 'offline') store.transport = 'offline'
    store.sampleAvailability = availability
    await nextTick()
    const text = page.get('table').text()
    expect(text).toContain(privateValues[1])
    expect(text).not.toContain(privateValues[2])
    expect(text).not.toContain('TCP · 执行卡')
    expect(text).toContain('未知')
  })
})

describe('控制页手动对照', () => {
  function sample(ack = 0.5, measured = 0.499): Sample {
    const { bus_id, run_id, session, connection_epoch } = store.state
    return {
      bus_id, run_id, session, connection_epoch, seq: 1, time_ns: 1e9,
      ai: [measured, 0.001], valid: [true, true], ao: [0, 2], ao_valid: true,
      output_confirmation: { state: 'acknowledged', requested: [0, 2], last_ack: [0, ack] },
    }
  }
  function receive(...rows: Sample[]) {
    store.samples.append(store.state, rows, 1)
    store.lastSample = store.samples.latest ?? null
    store.sampleVersion = store.samples.version
    store.sampleAvailability = store.lastSample ? 'live' : 'waiting'
  }
  async function control() {
    receive(sample())
    const page = mount(ControlPage, { global: { stubs: {
      RecordingControls: true, TimePlot: true, HelpTip: true,
      ElButton: defineComponent({ template: '<button><slot /></button>' }),
    } } })
    const feedback = page.get('.feedback')
    await feedback.get('summary').trigger('click')
    const output = feedback.get<HTMLSelectElement>('select[aria-label="对照输出"]')
    const input = feedback.get<HTMLSelectElement>('select[aria-label="对照采集"]')
    async function choose() {
      await output.setValue(ao2.id)
      await input.setValue(ai1.id)
    }
    const plot = () => feedback.findComponent({ name: 'TimePlot' })
    return { page, feedback, output, input, choose, plot }
  }
  afterEach(() => {
    expect(store.command).not.toHaveBeenCalled()
    expect(store.requestSetting).not.toHaveBeenCalled()
  })

  it('区分同型号端子，按手选跨站路径叠加获回执目标和实测值，筛选或移除均不写输出', async () => {
    const { page, feedback, output, input, choose, plot } = await control()
    expect(output.get('option[value="' + ao2.id + '"]').text()).toBe(ao2.label)
    expect(input.get('option[value="' + ai1.id + '"]').text()).toBe(ai1.label)
    expect(plot().exists()).toBe(false)
    await page.get('select[aria-label="查看模块"]').setValue(ao1.module_id)
    await choose()
    expect(feedback.text()).toContain('AO 目标 · 0.500 V')
    expect(feedback.text()).toContain('AI 回读 · 0.499 V')
    expect(plot().props('data')[1]).toEqual([0.5])
    expect(plot().props('compare')[1]).toEqual([0.499])
    await feedback.get('button').trigger('click')
    expect(plot().exists()).toBe(false)
    expect(output.element.value).toBe('')
    expect(input.element.value).toBe('')
  })

  it('无效回读和未知回执留空，离线时不会把缓存的旧数值当作当前值', async () => {
    const { feedback, choose, plot } = await control()
    await choose()
    receive({ ...sample(), seq: 2, time_ns: 1.01e9, valid: [false, true],
      output_confirmation: { state: 'unknown', last_ack: [0, 0.5] } })
    await nextTick()
    expect(plot().props('data')[1]).toEqual([0.5, null])
    expect(plot().props('compare')[1]).toEqual([0.499, null])
    expect(feedback.text()).toContain('AO 目标 · —')
    expect(feedback.text()).toContain('AI 回读 · —')
    receive({ ...sample(), seq: 3, time_ns: 1.02e9 })
    store.state.connection = 'DISCONNECTED'
    store.sampleAvailability = 'offline'
    await nextTick()
    expect(feedback.text()).toContain('AO 目标 · —')
    expect(feedback.text()).toContain('AI 回读 · —')
  })

  it('换代先清空旧曲线，迟到样本不能进入新代次，原接线按新样本显示', async () => {
    const { feedback, choose, plot } = await control()
    await choose()
    const late = { ...sample(), seq: 2, time_ns: 1.01e9 }
    store.state.connection_epoch = 2
    receive(late)
    await nextTick()
    expect(plot().props('data')[1]).toEqual([])
    expect(plot().props('compare')[1]).toEqual([])
    expect(feedback.text()).toContain('AI 回读 · —')
    receive(sample(-1, -0.997), late)
    await nextTick()
    expect(plot().props('data')[1]).toEqual([-1])
    expect(plot().props('compare')[1]).toEqual([-0.997])
  })

  it('总线或拓扑变化后，即使通道 ID 相同也不会自动套用旧接线', async () => {
    const { output, input, choose, plot } = await control()
    await choose()
    Object.assign(store, fixture('b'), { selectedBusId: 'b' })
    receive(sample(0.25, 0.249))
    await nextTick()
    expect(plot().exists()).toBe(false)
    expect(output.element.value).toBe('')
    expect(input.element.value).toBe('')
    await choose()
    expect(plot().props('compare')[1]).toEqual([0.249])
    store.state.fingerprint = 'fp-b2'
    await nextTick()
    expect(plot().exists()).toBe(false)
    expect(output.element.value).toBe('')
    expect(input.element.value).toBe('')
  })
})
