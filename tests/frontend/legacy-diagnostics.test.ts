import { flushPromises, mount } from '@vue/test-utils'
import { expect, it, vi } from 'vitest'
import EventDetail from '../../viewer/frontend/src/components/diagnostics/EventDetail.vue'
import { escLines, fragmentData, type FaultEvent, type PointRow } from '../../viewer/frontend/src/components/diagnostics/model'
import { channelAxisValues, channelPlotRange, downsample } from '../../viewer/frontend/src/lib/plot'
import type { Sample } from '../../viewer/frontend/src/types'

const get = vi.hoisted(() => vi.fn())
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => ({ get }) }))

function event(partial: Partial<FaultEvent> = {}): FaultEvent {
  return { event_id: 'evt', revision: 1, time_ms: 1000, category: 'alarm', severity: 'warning',
    message: '设备参数异常', fragment_state: 'none', ...partial }
}
function point(seq: number, time: number, interval = 1): PointRow {
  return [time, interval, 0.3, 1, 10, 10, 4, 'run', 'bus', 'epoch', seq]
}

it('温度轴以读数为中心，编码器轴保留完整位宽与整数刻度', () => {
  expect(channelPlotRange('counter', 2147483646, 2147483647)).toEqual([2147483645, 2147483648])
  expect(channelPlotRange('counter', -3, -3)).toEqual([-4, -2])
  expect(channelPlotRange('temperature', 23.5, 23.5)).toEqual([23, 24])
  expect(channelAxisValues('counter', [-1, -.5, 0, 1])).toEqual(['-1', '', '0', '1'])
  expect(channelAxisValues('temperature', [0, 1], false)).toEqual(['', ''])
})

it('图表保留精确整数读数，并在无效温度或计数样本处断线', () => {
  const values = [2147483647, null, -2147483648]
  const rows: Sample[] = values.map((value, index) => ({ seq: index + 1, time_ns: index * 1e9,
    session: 1, ai: [], ao: [], typed: [{ value }] }))
  expect(downsample(rows, 0, 0, 2, 100, row => row.typed?.[0].value)[1]).toEqual(values)
})

it('事件详情保留模块身份、双通道参数和旧日志的未知路径', async () => {
  const device = { module_id: 'uuid', label: '总线 A／耦合器 2／EL3202' }
  const variants = [
    event({ devices: [device], expected: 0, parameter: { path: 'modules/uuid/sensor_types/1', value: 2 } }),
    event({ devices: [device], parameter: { path: 'modules/uuid/counter_modes/0', error: 'TimeoutError', last_success_value: 'encoder' } }),
    event({ devices: [], parameter: { path: 'modules/old-identity/custom_parameter', value: 12 } }),
  ]
  const render = async (detail: FaultEvent) => {
    get.mockResolvedValue({ generation: 1, event: detail })
    const wrapper = mount(EventDetail, { props: { event: event(), generation: 1, epoch: 1, visible: true }, global: { stubs: { TimePlot: true } } })
    const details = wrapper.get<HTMLDetailsElement>('details')
    details.element.open = true
    await details.trigger('toggle')
    await flushPromises()
    const text = wrapper.text()
    wrapper.unmount()
    return text
  }
  const probe = await render(variants[0])
  expect(probe).toContain('耦合器 2／EL3202 · 通道 2 · 探头类型 · 期望：Pt100')
  expect(probe).toContain('实际回读：Pt1000')
  expect(probe).not.toContain('失联策略')
  const encoder = await render(variants[1])
  expect(encoder).toContain('计数工作模式')
  expect(encoder).toContain('最后成功值：增量编码器')
  const old = await render(variants[2])
  expect(old).toContain('modules/old-identity/custom_parameter')
  expect(old).toContain('参数 custom_parameter')
})

it('区分抽稀、源周期缺失、已有断点和调度漏期', () => {
  const coverage = { expected_cycles: 1001, received_cycles: 1001, missing_ranges: [] as number[][],
    known_missing_cycles: 0, anchor_present: true }
  const fault = event({ fragment_state: 'complete', coverage, before: { rows: [point(1, 0), point(250, 249)] },
    after: { rows: [point(1001, 1000)] } })
  let fragment = fragmentData(fault)
  expect(fragment.data[1]).toEqual([1, 1, 1])
  expect(fragment.caption).toContain('应有 1001 周期 · 实收 1001 周期')
  expect(fragment.caption).toContain('3 个显示样本')

  fault.fragment_state = 'missing'
  Object.assign(coverage, { missing_ranges: [[3, 6]], received_cycles: 997, known_missing_cycles: 4 })
  fragment = fragmentData(fault)
  expect(fragment.data[1]).toEqual([1, null, 1, 1])
  expect(fragment.caption).toContain('缺失 4 周期（序号 3–6）')
  fault.before!.rows.push([200, null, null, null, null, null, 4, 'run', 'bus', 'epoch', null])
  expect(fragmentData(fault).data[1]).toEqual([1, null, 1, 1])

  fault.before = { rows: [point(1, 0)] }
  fault.after = { rows: [point(2, 5, 5)] }
  coverage.missing_ranges = []
  expect(fragmentData(fault).data[1]).toEqual([1, null, 5])
  for (const [state, label] of [['incomplete', '未完成'], ['expired', '已过期'], ['collecting', '采集中']]) {
    expect(fragmentData(event({ fragment_state: state, coverage: { expected_cycles: null, received_cycles: 0 } })).caption).toContain(label)
  }
  const sameTime = fragmentData(event({ before: { rows: [point(1, 0), point(2, 0)] }, after: { rows: [point(2, 0)] } }))
  expect(sameTime.data[0]).toHaveLength(2)

  const scheduled = fragmentData(event({ fragment_state: 'missing', before: { rows: [point(1, 0), point(2, 2)] },
    coverage: { expected_cycles: 2, received_cycles: 2, missing_ranges: [], schedule_status: 'missing', expected_scheduled_slots: 3,
      missed_scheduled_slots: 1, schedule_gaps: [{ previous_cycle_seq: 1, next_cycle_seq: 2, missed_slots: 1 }] } }))
  expect(scheduled.data[1]).toEqual([1, null, 1])
  expect(scheduled.caption).toContain('应有 2 周期 · 实收 2 周期')
  expect(scheduled.caption).toContain('应有计划时隙 3 · 调度漏期 1 个时隙')
  expect(scheduled.caption).not.toContain('已确认缺失')
})

it('ESC 计数区分未知、未实现、饱和、疑似复位和历史原始计数', () => {
  const row = (name: string, register: number, value: number | null, extras = {}) =>
    ({ name, register, value, port: null, availability: 'supported', ...extras })
  const text = escLines({ fields: { errors: { time_ns: 1000 }, lost_link: { status: 'error', last_success_ns: 1000 }, watchdog: { time_ns: 2000 } },
    process_data_watchdog_status: 'active_or_disabled', counter_changes: { errors: [
      row('invalid_frame', 768, 1, { port: 0, delta: 1, previous: 0 }),
      row('rx_error', 769, null, { port: 0, availability: 'unknown' }),
      row('forwarded_rx_error', 776, 255, { port: 0, saturated: true, minimum_delta: 2 }),
      row('processing_unit_error', 780, 4, { previous: 250, reset_suspected: true }),
      row('pdi0_error', 781, null, { availability: 'unsupported' }),
    ], watchdog: [row('process_data_watchdog', 1090, 0), row('pdi0_watchdog', 1091, 0)] } }).join('\n')
  for (const expected of ['无效帧 1', '接收错误 支持状态未知', '转发错误 255（已饱和', '至少增加 2', '读数下降，可能已复位',
    'PDI 接口错误 未实现', '链路中断计数 · 读取失败', '过程数据看门狗超时', 'PDI 看门狗超时', '运行中或已禁用']) {
    expect(text).toContain(expected)
  }
  const old = escLines({ errors: Array(14).fill(0), lost_link: [0, 0, 0, 0], watchdog: [0, 255, 3, 2] }).join('\n')
  expect(old).toContain('过程数据看门狗超时 3')
  expect(old).toContain('看门狗状态 · 已超时')
  expect(old).toContain('历史原始回读')
})
