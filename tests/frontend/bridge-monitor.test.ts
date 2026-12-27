import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import BridgePage from '../../viewer/frontend/src/pages/BridgePage.vue'
import type { WireRecord } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))
enableAutoUnmount(afterEach)

function config() {
  const common = {
    bus_id: 'a', enabled: true, host: '127.0.0.1', allow: ['127.0.0.1/32'], auto_reauthorize: true,
    ao_range: 'original', send_ms: 50, backlog_ms: 2000, saved_range: 2, saved_divider: 65000,
    start_on_boot: false, authorize_on_boot: false,
  }
  // 两张卡的数字 ID 与数组下标相反。
  return { version: 1, fingerprint: 'fp', cards: [
    { ...common, id: '1', name: '原版卡', profile: 'legacy', port: 6000, sampling: 'hold', source_gap_policy: 'pause',
      ai: ['ai-a', ...Array(7).fill(null)], ao: ['ao-a', null], ao_writable: [true, false], typed: [] as string[] },
    { ...common, id: '0', name: '扩展卡', profile: 'extended', port: 7000, sampling: 'native',
      ai: ['ai-b'], ao: ['ao-a'], ao_writable: [false], typed: ['temperature'] },
  ] }
}
function createStore() {
  const channels = {
    ai: [{ id: 'ai-a', label: '耦合器 1 / EL3104 / AI1' }, { id: 'ai-b', label: '耦合器 2 / EL3104 / AI1' }],
    ao: [{ id: 'ao-a', label: '耦合器 1 / EL4134 / AO1' }],
    typed: [
      { id: 'temperature', kind: 'temperature', unit: '°C', label: 'EL3202 / RTD1' },
      { id: 'counter', kind: 'counter', unit: 'count', label: 'EL5152 / ENC1' },
    ],
  }
  const saved = config()
  return reactive({
    selectedBusId: 'a', buses: [{ id: 'a', name: '测试总线' }], canManage: true, pending: 0,
    sampleAvailability: 'live', lastSample: { ai: [0.123, 0.499], valid: [true, true] },
    config: { bridge: saved, topology: { fingerprint: 'fp', channels } },
    state: {
      bus_id: 'a', ready: true, connection: 'OP', fingerprint: 'fp', channels, period_ms: 10,
      bridge: { config: saved, cards: [] as WireRecord[], native_hz: 98.6, unconfirmed_cards: [] as string[] },
    },
    get: vi.fn().mockResolvedValue({ addresses: ['127.0.0.1'] }),
    command: vi.fn(async (action: string, args: WireRecord) => action === 'bridge_save' ? { config: args.config } : {}),
    loadConfig: vi.fn().mockResolvedValue(undefined),
  })
}
let store: ReturnType<typeof createStore>
beforeEach(() => {
  sessionStorage.removeItem('viewer-bridge-card:a')
  store = createStore()
  mocks.store = store
})
function screen() {
  const page = mount(BridgePage, { global: { stubs: { ParameterField: true, HelpTip: true } } })
  const button = (label: string) => page.findAll('button').find(b => b.text() === label)!
  const tab = (name: string) => page.findAll('[role="tab"]').find(t => t.text().startsWith(name))!
  const field = (label: string) => page.findAll('label').find(l => l.text().startsWith(label))!
  return { page, button, tab, field }
}

describe('同一总线的原版与扩展虚拟卡', () => {
  it('扩展卡 AI 和 AO 均可改为 0，必须选定类型化输入，保存时保留原版卡', async () => {
    const { page, button, field, tab } = screen()
    await tab('扩展卡').trigger('click')
    await field('AI 数量').get('input').setValue('0')
    await field('AO 数量').get('input').setValue('0')
    const temperature = page.get('input[value="temperature"]')
    await temperature.setValue(false)
    await button('保存卡配置').trigger('click')
    expect(store.command).not.toHaveBeenCalled()
    expect(page.text()).toMatch(/至少.*AI.*温度.*计数/)
    await temperature.setValue(true)
    await page.get('input[value="counter"]').setValue(true)
    expect(tab('扩展卡').text()).toMatch(/0 AI.*0 AO.*1 计数.*1 温度/)
    expect(page.text()).toContain('只读订阅 E112')
    await button('保存卡配置').trigger('click')
    await flushPromises()
    const expected = config()
    Object.assign(expected.cards[1], { ai: [], ao: [], ao_writable: [], typed: ['temperature', 'counter'] })
    expect(store.command).toHaveBeenCalledExactlyOnceWith('bridge_save', { base_config: config(), config: expected })
    expect(page.text()).toContain('卡配置已保存')
    expect(button('无需 AO 写入授权').attributes('disabled')).toBeDefined()
  })

  it('按纯数字字符串 ID 切换，选择的协议和逐卡监听请求均不按数组下标取值', async () => {
    const { tab, button, field } = screen()
    for (const [name, id, profile] of [['扩展卡', '0', 'extended'], ['原版卡', '1', 'legacy']]) {
      await tab(name).trigger('click')
      expect(tab(name).attributes('aria-selected')).toBe('true')
      expect(field('名称').get<HTMLInputElement>('input').element.value).toBe(name)
      expect(field('协议类型').get<HTMLSelectElement>('select').element.value).toBe(profile)
      await button('开始监听本卡').trigger('click')
      expect(store.command).toHaveBeenLastCalledWith('bridge_start', { card: id })
    }
    expect(store.command).toHaveBeenCalledTimes(2)
  })

  it('原版切换双极性后明确区分 DAC 零码和人工清零，扩展卡不沿用警示', async () => {
    const { page, tab, field } = screen()
    const warning = /DAC 码值 0.*−10 V.*人工清零.*物理 0 V/
    expect(page.text()).not.toMatch(warning)
    await field('原版 AO 量程').get('select').setValue('bipolar')
    expect(page.text()).toMatch(warning)
    await tab('扩展卡').trigger('click')
    expect(page.text()).not.toMatch(warning)
    await tab('原版卡').trigger('click')
    expect(page.text()).toMatch(warning)
    expect(store.command).not.toHaveBeenCalled()
  })
})

describe('运行中的桥接卡', () => {
  it('仅观察手选的 AI，区分指令、回执与回读，失效和过期时不显示旧测量值', async () => {
    store.state.bridge.cards = [{
      id: '1', listening: true, controller: '主客户端', connections: 2, physical_ao: [0.5, null],
      sessions: [
        { peer: '观察者', controller: false },
        { peer: '主客户端', controller: true, output_controller: true, last_output: [{ channel: 1, physical_v: 0.75 }] },
      ],
    }]
    const { page, button } = screen()
    const row = page.get('.read-row')
    expect(row.text()).toContain('指令 0.750 V')
    expect(row.text()).toContain('获回执目标 0.500 V')
    expect(row.text()).toContain('AI 回读 —')
    const input = row.get('select[aria-label="AO1 对照输入"]')
    expect(input.text()).toContain('耦合器 2 / EL3104 / AI1')
    await input.setValue('ai-b')
    expect(row.text()).toContain('AI 回读 0.499 V')
    store.lastSample.valid[1] = false
    await nextTick()
    expect(row.text()).toContain('AI 回读 —')
    expect(row.text()).toContain('获回执目标 0.500 V')
    await input.setValue('ai-a')
    expect(row.text()).toContain('AI 回读 0.123 V')
    store.sampleAvailability = 'stale'
    await nextTick()
    expect(row.text()).toContain('AI 回读 —')
    expect(row.text()).toContain('获回执目标 —')
    expect(button('保存卡配置').attributes('disabled')).toBeDefined()
    expect(store.command).not.toHaveBeenCalled()
  })

  it('已映射 AO 但只有读权限的卡仍可采集和观察，不能授权 TCP 控制', async () => {
    store.state.bridge.cards = [{ id: '0', listening: true, connections: 0, physical_ao: [0] }]
    const { page, tab, button } = screen()
    await tab('扩展卡').trigger('click')
    expect(page.text()).toContain('仅采集 · 无可写 AO')
    expect(page.get('.read-row').text()).toContain('AO1 · 只读')
    const authorize = button('无需 AO 写入授权')
    expect(authorize.attributes('disabled')).toBeDefined()
    await authorize.trigger('click')
    expect(store.command).not.toHaveBeenCalled()
    expect(button('停止本卡并释放输出').attributes('disabled')).toBeUndefined()
  })

  it('登记结果待核对时禁止发布和授权，保留全部停止入口，后台确认后才能恢复', async () => {
    store.state.bridge.cards = [{ id: '1', listening: true, connections: 0 }]
    store.state.bridge.unconfirmed_cards = ['0']
    const { page, tab, button } = screen()
    expect(page.get('[role="alert"]').text()).toMatch(/待核对占用.*扩展卡.*停止全部虚拟卡/)
    expect(button('允许 TCP 控制本卡输出').attributes('disabled')).toBeDefined()
    await button('允许 TCP 控制本卡输出').trigger('click')
    // 即使没有可见的监听卡，仍需能核对尚未确认的登记。
    store.state.bridge.cards = []
    await tab('扩展卡').trigger('click')
    for (const label of ['开始监听本卡', '监听所有启用卡']) {
      expect(button(label).attributes('disabled')).toBeDefined()
      await button(label).trigger('click')
    }
    expect(store.command).not.toHaveBeenCalled()
    await button('停止全部虚拟卡').trigger('click')
    await flushPromises()
    expect(store.command).toHaveBeenCalledExactlyOnceWith('bridge_stop', {})
    expect(button('开始监听本卡').attributes('disabled')).toBeDefined()
    store.state.bridge.unconfirmed_cards = []
    await nextTick()
    expect(page.text()).not.toContain('待核对占用')
    expect(button('开始监听本卡').attributes('disabled')).toBeUndefined()
    expect(button('监听所有启用卡').attributes('disabled')).toBeUndefined()
  })

  it('按客户端分别展示电压与类型化请求、缺口和积压，不把保持补点算作有效 PDO 源', async () => {
    store.state.bridge.cards = [{
      id: '0', listening: true, connections: 2, controller: '甲', sessions: [
        { peer: '甲', controller: true, source_paused: true, rate_hz: 2000, typed_rate_hz: 25,
          sources: 98, held: 1902, typed_samples: 24, source_gaps: 2, typed_gaps: 1,
          gap_reasons: { scheduled: 2, invalid: 1 }, queued_bytes: 512, latency_ms: 3.25 },
        { peer: '乙', controller: false, typed_rate_hz: 10, typed_samples: 9, typed_gaps: 3,
          gap_reasons: { connection: 3 }, queued_bytes: 0 },
      ],
    }]
    const { page, tab } = screen()
    await tab('扩展卡').trigger('click')
    const details = page.get('details')
    await details.get('summary').trigger('click')
    expect(details.text()).toContain('有效 PDO 源 98.6 Hz')
    const clients = details.findAll('.client')
    expect(clients).toHaveLength(2)
    const first = clients.find(row => row.text().includes('甲'))!.text()
    expect(first).toMatch(/采集.*甲.*已暂停/)
    expect(first).toMatch(/电压请求 2000.0 Hz.*温度与计数请求 25.0 Hz/)
    expect(first).toMatch(/电压源 98.*保持补点 1902.*类型化样本 24/)
    expect(first).toMatch(/电压缺口 2.*类型化缺口 1.*积压 512 B/)
    expect(first).toContain('漏期 2')
    expect(first).toContain('无效值 1')
    const second = clients.find(row => row.text().includes('乙'))!.text()
    expect(second).toMatch(/只读.*乙/)
    expect(second).toMatch(/电压请求 —.*温度与计数请求 10.0 Hz/)
    expect(second).toMatch(/电压缺口 0.*类型化缺口 3.*积压 0 B/)
    expect(second).toContain('连接换代 3')
    expect(second).not.toMatch(/已暂停|漏期|无效值/)
    expect(store.command).not.toHaveBeenCalled()
  })
})
