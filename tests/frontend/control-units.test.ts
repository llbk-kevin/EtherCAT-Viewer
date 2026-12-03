import { beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, reactive } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import ControlPage from '../../viewer/frontend/src/pages/ControlPage.vue'

const mocks = vi.hoisted(() => ({ store: {} as any, command: vi.fn() }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))
beforeEach(() => {
  mocks.command.mockReset().mockResolvedValue({ ok: true })
  const source = { id: 'm:AO1', module_id: 'm', channel: 1, label: '耦合器 1 / EL4134 / AO1', kind: 'ao', unit: 'V' }
  const profile = { name: '', engineering: { enabled: true, unit: 'N', voltage1: 0, value1: 0, voltage2: 10, value2: 100 } }
  mocks.store = reactive({ state: { channels: { ai: [], ao: [source], typed: [] }, connection: 'OP', ready: true, period_ms: 10, output_owners: ['web'], config_revision: 1, targets: [0] }, config: { revision: 1, channels: { 'm:AO1': profile } }, selectedBusId: 'a', buses: [{ id: 'a', name: '模型 A' }], samples: { rows: () => [] }, sampleVersion: 0, lastSample: null, sampleAvailability: 'live', canManage: true, pending: 0, canOutput: () => true, command: mocks.command })
})
function screen() {
  return mount(ControlPage, { props: { active: true }, global: { stubs: { TimePlot: true, HelpTip: true }, components: {
    ElButton: defineComponent({ props: ['disabled', 'nativeType'], template: '<button :disabled="disabled" :type="nativeType || \'button\'"><slot/></button>' }),
  } } })
}
describe('输出单位不能在切换波形时被隐式重解释', () => {
  for (const shape of ['sine', 'triangle', 'square']) it('物理量直流切到 ' + shape + ' 重置为电压峰值并要求显式应用', async () => {
    const wrapper = screen()
    const unit = wrapper.findAll('label').find(row => row.text().startsWith('直流输入单位'))!.get('select')
    await unit.setValue('engineering')
    await wrapper.get('input[aria-label="AO1 目标电压或峰值"]').setValue('1')
    await wrapper.get('select[aria-label="AO1 波形"]').setValue(shape)
    const peak = wrapper.get('input[aria-label="AO1 目标电压或峰值"]')
    expect((peak.element as HTMLInputElement).value).toBe('0')
    expect(peak.attributes('min')).toBe('0'); expect(peak.attributes('max')).toBe('10')
    expect(wrapper.text()).toContain('峰值 / V')
    expect(wrapper.text()).toContain('幅值已重置为 0 V')
    expect(mocks.command).not.toHaveBeenCalled()
    await wrapper.get('form.generator').trigger('submit'); await flushPromises()
    expect(mocks.command).toHaveBeenCalledWith('wave', { channel_id: 'm:AO1', shape, peak: 0, frequency: .2 })
    wrapper.unmount()
  })
  it('映射被外部关闭后保留明确错误，不能把物理量草稿按伏特发送', async () => {
    const wrapper = screen()
    await wrapper.findAll('label').find(row => row.text().startsWith('直流输入单位'))!.get('select').setValue('engineering')
    await wrapper.get('input[aria-label="AO1 目标电压或峰值"]').setValue('1')
    mocks.store.config.channels['m:AO1'].engineering.enabled = false
    await wrapper.get('form.generator').trigger('submit'); await flushPromises()
    expect(mocks.command).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('物理量映射已关闭')
    expect(wrapper.findAll('label').some(row => row.text().startsWith('直流输入单位'))).toBe(true)
    wrapper.unmount()
  })
})

it('重新连接后旧历史窗不能遮住新代次的采样', async () => {
  let rows: any[] = [{ seq: 1, time_ns: 1e9, run_id: 'run', connection_epoch: 'one', session: 1, ai: [], ao: [0], ao_valid: true, output_confirmation: { state: 'acknowledged', last_ack: [0] } }]
  mocks.store.samples.rows = () => rows
  const wrapper = screen()
  mocks.store.sampleVersion++
  await flushPromises()
  rows = [rows[0], { ...rows[0], seq: 2, time_ns: 71e9 }]
  mocks.store.sampleVersion++
  await flushPromises()
  wrapper.findComponent({ name: 'TimePlot' }).vm.$emit('range', 60, 70)
  await flushPromises()
  expect(wrapper.text()).toContain('10.0 s · 历史')
  rows = [{ ...rows[0], seq: 1, time_ns: 101e9, connection_epoch: 'two', session: 2 }]
  mocks.store.sampleVersion++
  await flushPromises()
  expect(wrapper.text()).toContain('30.0 s · 实时')
  expect(wrapper.findComponent({ name: 'TimePlot' }).props('range')).toEqual([0, 30])
  wrapper.unmount()
})
