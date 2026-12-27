import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick, reactive } from 'vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ControlPage from '../../viewer/frontend/src/pages/ControlPage.vue'

const mocks = vi.hoisted(() => ({ store: {} as any, command: vi.fn() }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))
enableAutoUnmount(afterEach)

function outputs(station: number) {
  return [1, 2, 3, 4].map(channel => ({
    id: 'm' + station + ':AO' + channel, module_id: 'm' + station, channel,
    label: '耦合器 ' + station + ' / EL4134 / AO' + channel, kind: 'ao', unit: 'V',
  }))
}
beforeEach(() => {
  mocks.command.mockReset().mockResolvedValue({ ok: true })
  const ao = [...outputs(1), ...outputs(2)]
  const ai = [{ id: 'input:AI1', module_id: 'input', channel: 1, label: '耦合器 1 / EL3104 / AI1', kind: 'ai', unit: 'V' }]
  const engineering = { enabled: true, unit: 'N', voltage1: 0, value1: 0, voltage2: 10, value2: 100 }
  mocks.store = reactive({
    state: {
      channels: { ai, ao, typed: [] }, connection: 'OP', ready: true, period_ms: 10,
      output_owners: ['web', 'locked', 'locked', 'locked', 'locked', 'card', 'web', 'locked'],
      config_revision: 1, targets: ao.map(() => 0), recording: false, recording_state: 'idle',
    },
    config: { revision: 1, channels: { 'm1:AO1': { name: '', engineering } } },
    selectedBusId: 'a', buses: [{ id: 'a', name: '模型 A' }], samples: { rows: () => [] }, sampleVersion: 0,
    lastSample: null, sampleAvailability: 'live', canManage: true, pending: 0,
    canOutput: (i: number) => mocks.store.state.output_owners[i] === 'web', command: mocks.command,
  })
})
function screen() {
  const page = mount(ControlPage, {
    props: { active: true }, global: { stubs: { TimePlot: true, HelpTip: true }, components: {
      ElButton: defineComponent({
        props: ['disabled', 'nativeType'],
        template: '<button :disabled="disabled" :type="nativeType || \'button\'"><slot/></button>',
      }),
    } },
  })
  const button = (text: string) => page.findAll('button').find(b => b.text().includes(text))
  const filter = page.get('select[aria-label="查看模块"]')
  return { page, button, filter }
}

describe('按当前模块批量授权', () => {
  it('同型号的第二块 EL4134 只授权其空闲 AO，跳过 TCP 和已授权通道', async () => {
    const { filter, button } = screen()
    await filter.setValue('m2')
    await button('空闲')!.trigger('click')
    expect(mocks.command).toHaveBeenCalledTimes(1)
    expect(mocks.command).toHaveBeenCalledWith('arm', expect.objectContaining({
      channel_ids: ['m2:AO1', 'm2:AO4'],
    }))
  })
  it('选中输入模块时不能授权隐藏的 AO', async () => {
    const { filter, button } = screen()
    await filter.setValue('input')
    await button('空闲')?.trigger('click')
    expect(mocks.command).not.toHaveBeenCalled()
  })
  it('选中的输出模块消失后不能默认扩大授权范围', async () => {
    const { filter, button } = screen()
    await filter.setValue('m2')
    mocks.store.state.channels.ao = outputs(1)
    mocks.store.state.output_owners = ['web', 'locked', 'locked', 'locked']
    await nextTick()
    await button('空闲')?.trigger('click')
    expect(mocks.command).not.toHaveBeenCalled()
  })
})

function firstOutput() {
  const { page } = screen()
  const form = page.get('[data-channel="m1:AO1"] form')
  const target = () => form.get<HTMLInputElement>('input[aria-label*="目标"]')
  const unit = form.findAll('label').find(l => l.text().includes('直流输入单位'))!.get('select')
  return { form, target, unit }
}
describe('直流输入单位切换保持目标', () => {
  it('5 V 切到物理量显示 50 N，主动应用后才提交', async () => {
    const { form, target, unit } = firstOutput()
    await target().setValue('5')
    await unit.setValue('engineering')
    expect(target().element.valueAsNumber).toBeCloseTo(50)
    expect(mocks.command).not.toHaveBeenCalled()
    await form.trigger('submit')
    await flushPromises()
    expect(mocks.command).toHaveBeenCalledWith('set_output', expect.objectContaining({
      channel_id: 'm1:AO1', engineering: 50,
    }))
  })
  it.each([
    { voltage1: 2, value1: 30, voltage2: 8, value2: 90, newtons: 50, volts: 4 },
    { voltage1: -5, value1: 100, voltage2: 5, value2: 0, newtons: 70, volts: -2 },
  ])('$newtons N 按含截距的映射反算为 $volts V，再切回原值', async ({ newtons, volts, ...points }) => {
    Object.assign(mocks.store.config.channels['m1:AO1'].engineering, points)
    const { target, unit } = firstOutput()
    await unit.setValue('engineering')
    await target().setValue(String(newtons))
    await unit.setValue('voltage')
    expect(target().element.valueAsNumber).toBeCloseTo(volts)
    await unit.setValue('engineering')
    expect(target().element.valueAsNumber).toBeCloseTo(newtons)
    expect(mocks.command).not.toHaveBeenCalled()
  })
  it('外部更新映射后，直接应用旧物理量草稿不会下发', async () => {
    const { form, target, unit } = firstOutput()
    await unit.setValue('engineering')
    await target().setValue('50')
    mocks.store.config.channels['m1:AO1'].engineering.value2 = 200
    mocks.store.config.revision++
    await nextTick()
    await form.trigger('submit')
    await flushPromises()
    expect(mocks.command).not.toHaveBeenCalled()
    expect(form.text()).toMatch(/映射|换算|重新核对/)
  })
})

describe('CSV 记录状态', () => {
  it('本次失败显示原因，若仍可下载则标明是此前的 CSV', () => {
    Object.assign(mocks.store.state, { recording_state: 'failed', record_error: '磁盘写入失败', export: true })
    const { page } = screen()
    expect.soft(page.text()).toContain('磁盘写入失败')
    const download = page.find('a[href*="/api/recording"]')
    if (download.exists()) expect(download.text()).toMatch(/上[一次]|此前|之前|最近.*(?:成功|完成)|历史/)
  })
  it('停止后仍在写盘期间禁止重启，完成后可再次记录', async () => {
    mocks.store.state.recording_state = 'flushing'
    const { button } = screen()
    await button('开始记录')?.trigger('click')
    expect(mocks.command).not.toHaveBeenCalled()
    mocks.store.state.recording_state = 'complete'
    await nextTick()
    await button('开始记录')!.trigger('click')
    expect(mocks.command.mock.calls.map(([action]) => action)).toEqual(['record_start'])
  })
})
