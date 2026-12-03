import { mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import ModulePicture from '../../viewer/frontend/src/components/modules/ModulePicture.vue'
import { parameterObservation, readbackNotice, type Readback } from '../../viewer/frontend/src/components/modules/parameters'
import { channelDisplayName, channelOrigin, channelStatus, pulsePeriod, typedMeasurements, typedReading,
  unitDisplay, type Availability } from '../../viewer/frontend/src/lib/presentation'
import TopologyPage from '../../viewer/frontend/src/pages/TopologyPage.vue'
import type { WireRecord } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} as WireRecord }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/navigation', () => ({ useNavigationStore: () => ({ selectModule: vi.fn() }) }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))

it('产品图加载失败和未知型号使用等尺寸图片占位', async () => {
  const wrapper = mount(ModulePicture, { props: { model: 'EL4134', image: '/static/images/modules/el4134.png' } })
  expect(wrapper.get('img.module-picture').attributes()).toMatchObject({
    src: '/static/images/modules/el4134.png', alt: 'EL4134 产品图',
  })
  await wrapper.get('img').trigger('error')
  expect(wrapper.get('.module-picture').text()).toBe('暂无产品图')
  await wrapper.setProps({ model: 'EL3104', image: '/static/images/modules/el3104.png' })
  expect(wrapper.get('img.module-picture').attributes('src')).toBe('/static/images/modules/el3104.png')
  await wrapper.setProps({ model: '未知型号', image: undefined })
  expect(wrapper.get('.module-picture').text()).toBe('暂无产品图')
  wrapper.unmount()
})

it('拓扑工作状态保留十六进制 AL 值、错误标志及未知区分', () => {
  const states = [null, undefined, '0x12', 8, '0x04', 'bad']
  mocks.store = {
    state: { connection: 'OP', devices: states.map((state, index) => ({ id: 's' + index, position: index + 1, state, name: 'EL3104' })) },
    selectedBusId: 'a', buses: [], transport: 'offline', sampleAvailability: 'live', canManage: false, moduleCatalog: {},
  }
  const wrapper = mount(TopologyPage, { global: { stubs: { ParameterField: true, ElButton: true } } })
  expect(wrapper.findAll('#devices tr').map(row => row.findAll('td')[2].text())).toEqual([
    '状态未回读', '状态未回读', '预运行 PREOP · 错误标志', '运行 OP', '安全运行 SAFEOP', '状态无法解析',
  ])
  wrapper.unmount()
})

it('通道保留物理来源并显示用户命名和计数单位', () => {
  const source = { id: 'module:CNT1', kind: 'counter', channel: 1, label: '耦合器 2 / EL5152 槽位 1 / CNT1' }
  expect(channelDisplayName(source)).toBe('计数 1')
  expect(channelDisplayName(source, { [source.id]: { name: '卷轴' } })).toBe('卷轴')
  const origin = '测试总线 / 耦合器 2 / EL5152 槽位 1 / CNT1'
  expect(channelOrigin(source, '测试总线')).toBe(origin)
  expect(channelOrigin({ ...source, label: '测试总线／' + source.label }, '测试总线')).toBe(origin)
  expect(unitDisplay('count')).toBe('计数')
})

it('显示有效零计数、脉冲时基、实际电平及温度分辨率', () => {
  const encoder = { id: 'cnt', kind: 'counter', unit: 'count', valid: true, value: 0, period_ns: 1250, flags: { input_b: false } }
  expect(typedReading(encoder, encoder)).toBe('0 计数')
  expect([1250, 100, 2_500_000, 1_500_000_000].map(pulsePeriod)).toEqual(['1.25 μs', '100 ns', '2.5 ms', '1.5 s'])
  expect(typedMeasurements(encoder)).toContain('脉冲周期 1.25 μs · B 低')
  expect(typedMeasurements(encoder)).not.toContain('A 低')
  const temperature = { id: 'rtd', kind: 'temperature', unit: '°C', value: -12.25, valid: true }
  expect(typedReading(temperature, temperature)).toBe('-12.3 °C')
  expect(typedReading({ ...temperature, resolution: 0.01 }, temperature)).toBe('-12.25 °C')
})

it('过期、离线、等待及断线报警隐藏读数和脉冲详情', () => {
  const cached = { id: 'cnt', kind: 'counter', unit: 'count', valid: true, value: 100, period_ns: 25_000, flags: { input_a: true } }
  for (const availability of ['stale', 'offline', 'waiting'] as Availability[]) {
    expect(channelStatus(cached, availability).kind).toBe(availability)
    expect(typedReading(cached, cached, availability)).toBe('—')
    expect(typedMeasurements(cached, availability)).toBe('')
  }
  const alarm = { ...cached, valid: false, flags: { open_circuit: true } }
  expect(channelStatus(alarm)).toMatchObject({ kind: 'alarm', label: expect.stringContaining('探头断线') })
  expect(typedReading(alarm, cached)).toBe('—')
  expect(typedMeasurements(alarm)).toBe('')
  expect(channelStatus(undefined).kind).toBe('waiting')
  expect(channelStatus({ ...cached, value: null }).kind).toBe('alarm')
  expect(channelStatus(cached).kind).toBe('normal')
})

it('类型化设备的双路参数按通道显示，失败和过期值不可用于差异比较', () => {
  const key = 'modules/m/sensor_types'
  const path = ['modules', 'm', 'sensor_types', '1']
  const readback: Readback = { connected: true, values: { [key]: [0, 3] } }
  expect(parameterObservation(readback, path, 'live', 0).value).toBe(3)
  readback.fields = { [key]: { error: '设备读取失败' } }
  expect(parameterObservation(readback, path, 'live', 0)).toMatchObject({ error: '设备读取失败' })
  expect(parameterObservation(readback, path, 'live', 0).value).toBeUndefined()
  readback.fields = {}
  expect(parameterObservation(readback, path, 'stale', 0).value).toBeUndefined()
})

it('需维护、延后、报错和离线时区分历史成功值，组合回读取最旧时间', () => {
  const key = 'modules/rtd/sensor_types'
  const path = ['modules', 'rtd', 'sensor_types', 1]
  const initial = { last_success_ns: 3e9, last_success_value: [1, 2], value: [1, 2], status: 'ok' }
  const readback: Readback = { connected: true, fields: { [key]: initial }, values: { [key]: [1, 2] } }
  const observe = () => parameterObservation(readback, path, 'live', 0)
  expect(observe().value).toBe(2)
  readback.fields![key] = { ...initial, polling: { status: 'needs_maintenance', value: null }, freshness: 'expired' }
  const maintenance = observe()
  expect(maintenance).toMatchObject({ lastValue: 2, lastNs: 3e9 })
  expect(maintenance.value).toBeUndefined()
  expect(readbackNotice(maintenance, String)).toMatch(/人工零输出维护.*上次成功值 2.*3\.000 s/)
  readback.fields![key].polling = { status: 'deferred', last_success_value: [3, 4], last_success_ns: 4e9 }
  expect(observe().lastValue).toBe(4)
  readback.fields![key] = { ...initial, status: 'error', error: 'TimeoutError' }
  expect(readbackNotice(observe(), String)).toMatch(/TimeoutError.*上次成功值 2/)
  readback.connected = false
  expect(observe().status).toBe('offline')
  expect(observe().value).toBeUndefined()

  const sync = parameterObservation({ connected: true, values: { 'hardware/sync': 'sm' }, fields: {
    'ai/sync': { status: 'ok', last_success_ns: 2e9 }, 'ao/sync': { polling: { status: 'needs_maintenance', last_success_ns: 5e9 } },
  } }, ['hardware', 'sync'], 'live', 2)
  expect(sync).toMatchObject({ lastValue: 'sm', lastNs: 2e9 })
  expect(sync.value).toBeUndefined()
})
