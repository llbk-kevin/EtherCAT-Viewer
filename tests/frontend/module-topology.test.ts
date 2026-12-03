import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { nextTick, reactive } from 'vue'
import TopologyPage from '../../viewer/frontend/src/pages/TopologyPage.vue'
import { catalogField, createChannelEditor } from '../../viewer/frontend/src/components/modules/channelEditor'
import { parameterObservation, readbackNotice } from '../../viewer/frontend/src/components/modules/parameters'
import { describeDevice, groupDevices, moduleReports, topologyConfirmable } from '../../viewer/frontend/src/components/modules/topology'
import type { Channels, Sample } from '../../viewer/frontend/src/types'

const tests = vi.hoisted(() => ({ store: {}, selectModule: vi.fn() }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => tests.store }))
vi.mock('../../viewer/frontend/src/stores/navigation', () => ({ useNavigationStore: () => ({ selectModule: tests.selectModule }) }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))

describe('模块和站组身份', () => {
  it('以站组 ID 分组，未知型号和阻断问题仍清楚呈现', () => {
    const left = { module_id: 'mod-1', station_id: 'left', station_index: 1, name: 'EK1100' }
    const right = { module_id: 'mod-2', station_id: 'right', station_index: 1, name: 'EK1100' }
    const unknown = { module_id: 'mod-3', station_id: 'right', station_index: 1, name: '未识别', supported: false }
    expect(groupDevices([left, right, unknown]).map(group => group.devices.map(row => row.module_id)))
      .toEqual([['mod-1'], ['mod-2', 'mod-3']])
    expect(describeDevice(unknown, [], 'OP', 'live', {})).toBe('尚未支持')
    expect(topologyConfirmable({}, [{ blocking: false, message: '可核对' }])).toBe(true)
    expect(topologyConfirmable({}, [{ message: '身份歧义' }])).toBe(false)
    expect(topologyConfirmable({ can_confirm: false }, [])).toBe(false)
  })

  it('保持模块参数数值类型、稳定模块 ID 和设备局部下标', () => {
    const descriptor = { key: 'sensor_types', kind: 'select', label: '探头类型', fallback: 0,
      options: [[0, 'Pt100'], [2, 'Pt1000']] }
    const field = catalogField(descriptor, ['modules', 'opaque-hardware-id'], '1')
    expect(field?.path).toEqual(['modules', 'opaque-hardware-id', 'sensor_types', '1'])
    expect(field?.options).toEqual([[0, 'Pt100'], [2, 'Pt1000']])
    expect(catalogField({ key: 'undocumented', kind: 'arbitrary', label: '未知' }, ['modules', 'm'])).toBeNull()
    const first = createChannelEditor(), second = createChannelEditor()
    first.points.x2 = 5
    first.tab = 'engineering'
    expect(second.points.x2).toBe(1)
    expect(second.tab).toBe('calibration')
  })
})

describe('模块数据有效性', () => {
  it('状态已报告断线时，不以先前有效温度填充，并在拓扑区分报警与离线', () => {
    const source = { id: 'rtd:RTD1', module_id: 'rtd', channel: 1, kind: 'temperature', label: 'RTD1' }
    const channels: Channels = { ai: [], ao: [], typed: [source] }
    const sample: Sample = { seq: 10, time_ns: 10, ai: [], ao: [],
      typed: [{ channel_id: source.id, value: 20.5, kind: 'temperature', valid: true }] }
    const reported = { [source.id]: { value: null, valid: false, flags: { open_circuit: true } } }
    const device = { module_id: 'rtd', state: 8 }
    const reports = moduleReports(channels, sample, reported, 'live').get('rtd') ?? []
    expect(reports[0].status.label).toContain('探头断线')
    expect(describeDevice(device, reports, 'OP', 'live', {})).toContain('通道报警')
    expect(describeDevice(device, reports, 'OP', 'offline', {})).toContain('离线')
  })

  it('延后回读按对应通道显示前次有效值，不把其他通道值当作当前值', () => {
    const readback = {
      connected: true, fields: { 'modules/opaque/sensor_types': {
        polling: { status: 'needs_maintenance', last_success_value: [0, 2], last_success_ns: 1_000_000_000 },
      } },
    }
    const observation = parameterObservation(readback, ['modules', 'opaque', 'sensor_types', '1'], 'live', 0)
    expect(observation.value).toBeUndefined()
    expect(readbackNotice(observation, String)).toContain('上次成功值 2')
    expect(readbackNotice(observation, String)).toContain('等待人工零输出维护')
  })
})

describe('离线拓扑页面', () => {
  it('网卡离线且设备列表为空时显示八个存档模块，实时设备出现后优先显示它', async () => {
    const modules = ['EK1100', 'EL3104', 'EL4134', 'EK1100', 'EL3104', 'EL4134', 'EL5152', 'EL3202']
      .map((model, index) => ({
        id: 'persistent-' + index, model, position: index + 1,
        station_id: index < 3 ? 'first' : 'second', station_index: index < 3 ? 1 : 2,
      }))
    const state = {
      devices: [] as { module_id: string; name: string; position: number }[],
      topology: { devices: [], modules: [] }, connection: 'DISCONNECTED',
    }
    const store = reactive({
      state, transport: 'offline', selectedBusId: 'bus-1', canManage: false, pending: 0, sampleAvailability: 'offline',
      config: { revision: 1, hardware: {}, channels: {}, topology: { devices: [], modules, channels: { ai: [], ao: [], typed: [] } } },
      buses: [{ id: 'bus-1', name: '测试总线' }],
      moduleCatalog: {
        EL3202: { model: 'EL3202', image: '/static/images/modules/el3202.png', description: '2 路热电阻温度输入',
          kind: 'temperature', unit: '°C', channelCount: 2, features: [], moduleFields: [], channelFields: [] },
      },
    })
    tests.store = store
    const view = mount(TopologyPage, { global: { stubs: { ParameterField: true, ElButton: true } } })
    expect(view.get('#bus-summary').text()).toBe('8 个从站 · 2 组耦合器')
    expect(view.findAll('#devices tr')).toHaveLength(8)
    expect(view.findAll('#devices tr').at(-1)?.text()).toContain('EL3202')
    expect(view.get('[data-module="persistent-7"] img').attributes('src')).toBe('/static/images/modules/el3202.png')
    await view.get('[data-module="persistent-7"]').trigger('click')
    expect(tests.selectModule).toHaveBeenCalledWith('bus-1', 'persistent-7')
    store.state.devices = [{ module_id: 'live-1', name: 'EK1100', position: 1 }]
    await nextTick()
    expect(view.findAll('#devices tr')).toHaveLength(1)
    expect(view.find('[data-module="live-1"]').exists()).toBe(true)
    expect(view.find('[data-module="persistent-7"]').exists()).toBe(false)
    view.unmount()
  })
})
