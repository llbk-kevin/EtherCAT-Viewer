import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { nextTick, reactive } from 'vue'
import ParameterField from '../../viewer/frontend/src/components/ParameterField.vue'
import CommunicationSettings from '../../viewer/frontend/src/components/modules/CommunicationSettings.vue'
import TwoPointCalibration from '../../viewer/frontend/src/components/modules/TwoPointCalibration.vue'
import { createChannelEditor } from '../../viewer/frontend/src/components/modules/channelEditor'
import { ApiError } from '../../viewer/frontend/src/lib/api'
import { DraftRegistry } from '../../viewer/frontend/src/lib/drafts'
import type { BusStatus, ChangeRequest, SettingPlan } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))

const stubs = { ElButton: { template: '<button><slot /></button>' }, HelpTip: true }
const period = { path: ['hardware', 'period_ms'], label: '通信周期 / ms', kind: 'number' as const, min: 1, max: 50 }
const switchField = { path: ['startup', 'open_browser'], label: '自动打开管理网页', kind: 'switch' as const, instant: true }

function testStore() {
  const config = {
    revision: 1, hardware: { period_ms: 10, receive_timeout_us: 2000 }, startup: { open_browser: false, auto_connect: false },
    topology: { devices: [{ id: 'ao-1', label: '耦合器 1 / EL4134' }] },
    channels: { 'ai-1:AI1': { calibration: { enabled: false, gain: 1, offset: 0 }, measurements: [] } },
  }
  const store = reactive({
    config, drafts: new DraftRegistry(config), selectedBusId: 'bus-1', canManage: true, sampleAvailability: 'live',
    capabilities: [], buses: [],
    state: { connection_epoch: 1, connection: 'OP', timing: { latest: 0 } } as BusStatus,
    requestSetting: vi.fn<(action: string, args?: Record<string, unknown>, onSubmit?: (id: string) => void) => Promise<unknown>>(),
    commandResult: vi.fn(),
    loadConfig: vi.fn().mockImplementation(async () => ({ config: store.config })),
    captureScope: () => ({ assert() {}, assertView() {} }),
  })
  mocks.store = store
  return store
}

function plan(changes: ChangeRequest[], mode = 'live'): SettingPlan {
  return { changes, mode }
}

afterEach(() => vi.useRealTimers())

describe('逐项参数保存', () => {
  it('区分锁定时的有效替代值、已保存的非零故障目标和真正的回读异常', async () => {
    const store = testStore()
    const path = ['faults', 'policies', 'bus', 'ao:AO1']
    const policy = { action: 'value', voltage: -0.5 }
    const zero = { action: 'zero', voltage: 0 }
    Object.assign(store.config, { faults: { policies: { bus: { 'ao:AO1': policy } } } })
    store.state.manual_zero_channels = ['ao:AO1']
    store.state.parameter_readback = {
      values: { [path.join('/')]: zero },
      effective_policies: { 'ao:AO1': zero },
    }
    const definition = { label: '总线故障', path, kind: 'policy' as const, compact: true, fallback: zero }
    const wrapper = mount(ParameterField, { props: { definition }, global: { stubs } })
    expect(wrapper.text()).toContain('锁定期间替代目标为 0 V')
    expect(wrapper.get('button').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).not.toContain('不一致')
    store.state.zero_interlock_pending = true
    await nextTick()
    expect(wrapper.text()).toContain('暂未确认')
    store.state.zero_interlock_pending = false
    store.state.parameter_readback.values[path.join('/')] = policy
    await nextTick()
    expect(wrapper.text()).toContain('当前应为')
    store.state.manual_zero_channels = []
    store.state.parameter_readback.effective_policies['ao:AO1'] = policy
    await nextTick()
    expect(wrapper.text()).not.toMatch(/暂未确认|当前应为|不一致|锁定期间/)
    expect(store.requestSetting).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it.each([
    ['OP', 'live', '应用'],
    ['DISCONNECTED', 'offline', '保存参数'],
  ])('持续状态推送时，%s 草稿仍会预览并保留应用入口', async (connection, mode, button) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const store = testStore()
    store.requestSetting.mockImplementation(async (_action, args) => {
      await new Promise<void>(resolve => setTimeout(resolve, 100))
      return { plan: plan(args?.changes as ChangeRequest[], mode) }
    })
    store.state = { ...store.state, connection }
    const wrapper = mount(ParameterField, { props: { definition: period }, global: { stubs } })
    await wrapper.get('input').setValue('13')
    for (let update = 0; update < 15; update++) {
      store.state = { ...store.state, timing: { latest: update } }
      await vi.advanceTimersByTimeAsync(50)
    }
    expect(store.requestSetting).toHaveBeenCalledExactlyOnceWith('preview_settings', {
      changes: [{ path: period.path, base: 10, value: 13 }],
    })
    const apply = wrapper.get('.apply-setting')
    expect(apply.text()).toBe(button)
    expect(apply.attributes('disabled')).toBeUndefined()
    expect(wrapper.get('input').element.value).toBe('13')
    wrapper.unmount()
  })


  it('连接换代作废在途预览，并在新代重新校验', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const store = testStore()
    let resolveFirst!: (result: { plan: SettingPlan }) => void
    const first = new Promise(resolve => { resolveFirst = resolve })
    store.requestSetting.mockReturnValueOnce(first)
      .mockImplementation(async (_action, args) => ({ plan: plan(args?.changes as ChangeRequest[], 'reconnect') }))
    const wrapper = mount(ParameterField, { props: { definition: period }, global: { stubs } })
    await wrapper.get('input').setValue('13')
    await vi.advanceTimersByTimeAsync(230)
    expect(store.requestSetting).toHaveBeenCalledTimes(1)
    store.state = { ...store.state, connection_epoch: 2 }
    resolveFirst({ plan: plan([{ path: period.path, base: 10, value: 13 }]) })
    await flushPromises()
    expect(wrapper.get('.apply-setting').attributes('disabled')).toBeDefined()
    await vi.advanceTimersByTimeAsync(230)
    expect(store.requestSetting).toHaveBeenCalledTimes(2)
    expect(wrapper.get('.apply-setting').text()).toBe('清零并重连应用')
    await wrapper.get('input').setValue('51')
    await vi.advanceTimersByTimeAsync(230)
    expect(wrapper.get('.field-error').text()).toBe('请输入有效值')
    expect(store.requestSetting).toHaveBeenCalledTimes(2)
    await wrapper.get('.apply-setting').trigger('click')
    expect(store.requestSetting).toHaveBeenCalledTimes(2)
    wrapper.unmount()
  })

  it('维护确认跨状态推送保留，真实换代时取消', async () => {
    const store = testStore()
    const field = { polling: { status: 'needs_maintenance' } }
    store.state = { ...store.state, ready: true, parameter_readback: { fields: { field } } }
    const wrapper = mount(CommunicationSettings, { global: { stubs: { ...stubs, ParameterField: true } } })
    const text = '确认清零锁定并读取'
    await wrapper.findAll('button').find(button => button.text() === '读取一项待维护参数')!.trigger('click')
    for (let update = 0; update < 10; update++) {
      store.state = { ...store.state, timing: { latest: update } }
      await nextTick()
    }
    expect(wrapper.findAll('button').some(button => button.text() === text)).toBe(true)
    store.state = { ...store.state, connection_epoch: 2 }
    await nextTick()
    expect(wrapper.findAll('button').some(button => button.text() === text)).toBe(false)
    wrapper.unmount()
  })

  it('预览关联调整，只提交选定字段及用户看到的相关项', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const store = testStore()
    const related = { path: ['modules', 'ao-1', 'watchdog_ms'], base: 550, value: 600, related: true, reason: '覆盖容错' }
    store.requestSetting.mockImplementation(async (action, data) => {
      const changes = data?.changes as ChangeRequest[]
      if (action === 'preview_settings') return { plan: plan([...changes, related], 'reconnect') }
      store.config = { ...store.config, revision: 2, hardware: { ...store.config.hardware, period_ms: 2 } }
      store.drafts.accepted(store.config, changes)
      return { config: store.config }
    })
    const wrapper = mount(ParameterField, { props: { definition: period }, global: { stubs } })
    const unrelated = ['hardware', 'receive_timeout_us']
    store.drafts.edit(unrelated, 2300)
    await wrapper.get('input').setValue('2')
    expect(store.requestSetting).not.toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(230)
    expect(wrapper.text()).toContain('耦合器 1 / EL4134 · 硬件看门狗')
    expect(wrapper.text()).toContain('清零并重连应用')
    expect(store.requestSetting.mock.calls.map(([action]) => action)).toEqual(['preview_settings'])
    await wrapper.get('.apply-setting').trigger('click')
    await flushPromises()
    expect(store.requestSetting).toHaveBeenLastCalledWith('apply_settings', {
      changes: [{ path: period.path, base: 10, value: 2 }],
      approved: [{ path: period.path, base: 10, value: 2 }, related],
      review: expect.objectContaining({ mode: 'reconnect' }),
    })
    expect(store.drafts.entry(unrelated).draft).toBe(2300)
    wrapper.unmount()
  })

  it('结果待确认时只查询原命令，不重复发送', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const store = testStore()
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      throw new ApiError('原命令仍在执行', 0, [], 'pending', 'request-old')
    })
    store.commandResult.mockResolvedValue({ state: 'pending' })
    const wrapper = mount(ParameterField, { props: { definition: period }, global: { stubs } })
    await wrapper.get('input').setValue('3')
    await vi.advanceTimersByTimeAsync(230)
    await wrapper.get('.apply-setting').trigger('click')
    await flushPromises()
    expect(wrapper.get('.apply-setting').text()).toBe('核对后台结果')
    await wrapper.get('.apply-setting').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenCalledWith('request-old')
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    expect(wrapper.text()).toContain('仍无法确认')
    wrapper.unmount()
  })

  it('即时开关的请求响应丢失后用保存值复核，无普通草稿或重复写入', async () => {
    const store = testStore()
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      store.config = { ...store.config, revision: 2, startup: { ...store.config.startup, open_browser: true } }
      throw new ApiError('响应未收到', 0, [], 'unknown', 'request-1')
    })
    store.commandResult.mockResolvedValue({ state: 'unknown' })
    const wrapper = mount(ParameterField, { props: { definition: switchField }, global: { stubs } })
    await wrapper.get('.setting-label').trigger('click')
    expect(store.requestSetting).not.toHaveBeenCalled()
    await wrapper.get('input').setValue(true)
    await flushPromises()
    expect(store.commandResult).toHaveBeenCalledWith('request-1')
    expect(store.loadConfig).toHaveBeenCalledOnce()
    expect(wrapper.get('.switch-status').text()).toBe('已开启')
    expect(wrapper.classes()).not.toContain('has-draft')
    expect(store.drafts.dirty).toBe(false)
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    wrapper.unmount()
  })
  it('按总线保留待确认状态，切回后只核对原命令', async () => {
    const store = testStore()
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      throw new ApiError('原命令仍在执行', 0, [], 'pending', 'auto-connect-a')
    })
    store.commandResult.mockResolvedValue({ state: 'pending' })
    const autoConnect = { ...switchField, path: ['startup', 'auto_connect'], label: '启动时自动连接' }
    const wrapper = mount(ParameterField, { props: { definition: autoConnect }, global: { stubs } })
    await wrapper.get('input').setValue(true)
    await flushPromises()
    expect(wrapper.get('.instant-retry').text()).toBe('核对后台结果')
    store.selectedBusId = 'bus-2'
    await nextTick()
    expect(wrapper.find('.instant-retry').exists()).toBe(false)
    expect(wrapper.get('.switch-status').text()).toBe('已关闭')
    store.selectedBusId = 'bus-1'
    await nextTick()
    expect(wrapper.get('.switch-status').text()).toBe('状态待确认')
    await wrapper.get('.instant-retry').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenLastCalledWith('auto-connect-a')
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    wrapper.unmount()
  })

  it('文档级开关在另一总线查询原总线账本，并保留目标值', async () => {
    const store = testStore()
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      throw new ApiError('原命令仍在执行', 0, [], 'pending', 'document-a')
    })
    store.commandResult.mockResolvedValue({ state: 'pending' })
    const definition = { ...switchField, scope: 'document' as const }
    const wrapper = mount(ParameterField, { props: { definition }, global: { stubs } })
    await wrapper.get('input').setValue(true)
    await flushPromises()
    wrapper.unmount()
    store.selectedBusId = 'bus-2'
    const remounted = mount(ParameterField, { props: { definition }, global: { stubs } })
    expect(remounted.get('.switch-status').text()).toBe('状态待确认')
    expect(remounted.get('input').element.checked).toBe(false)
    store.commandResult.mockImplementation(async () => {
      store.config = { ...store.config, revision: 2, startup: { ...store.config.startup, open_browser: true } }
      return { state: 'complete' }
    })
    await remounted.get('.instant-retry').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenLastCalledWith('document-a', 'bus-1')
    expect(remounted.get('input').element.checked).toBe(true)
    expect(remounted.find('.instant-retry').exists()).toBe(false)
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    remounted.unmount()
  })


  it('原总线删除后核对文档保存值，用户可放弃回执再发起新操作', async () => {
    const store = testStore()
    let submit = 0
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      if (++submit === 1) throw new ApiError('原命令仍在执行', 0, [], 'pending', 'removed-origin')
      store.config = { ...store.config, revision: 2, startup: { ...store.config.startup, open_browser: true } }
      return {}
    })
    store.commandResult.mockResolvedValue({ state: 'pending' })
    const definition = { ...switchField, scope: 'document' as const }
    const wrapper = mount(ParameterField, { props: { definition }, global: { stubs } })
    await wrapper.get('input').setValue(true)
    await flushPromises()
    store.selectedBusId = 'bus-2'
    store.commandResult.mockRejectedValue(new ApiError('指定的总线不存在', 404))
    store.loadConfig.mockResolvedValue({ config: store.config, document: { revision: 1, startup: { open_browser: false } } })
    await wrapper.get('.instant-retry').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenLastCalledWith('removed-origin', 'bus-1')
    expect(wrapper.get('.field-error').text()).toBe('原回执不可追溯，当前保存值为关闭。')
    expect(wrapper.get('input').element.checked).toBe(false)
    expect(wrapper.get('input').element.disabled).toBe(true)
    expect(submit).toBe(1)
    await wrapper.get('.instant-discard').trigger('click')
    expect(wrapper.find('.instant-retry').exists()).toBe(false)
    expect(wrapper.get('input').element.disabled).toBe(false)
    expect(submit).toBe(1)
    await wrapper.get('input').setValue(true)
    await flushPromises()
    expect(submit).toBe(2)
    expect(wrapper.get('.switch-status').text()).toBe('已开启')
    wrapper.unmount()
  })

  it.each([
    ['账本暂时不可达', new Error('网络中断'), true],
    ['账本已删除且文档读回失败', new ApiError('指定的总线不存在', 404), false],
  ])('%s 时保留原命令，不提供放弃入口', async (_context, lookupFailure, documentAvailable) => {
    const store = testStore()
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      throw new ApiError('原命令仍在执行', 0, [], 'pending', 'original')
    })
    store.commandResult.mockResolvedValueOnce({ state: 'pending' }).mockRejectedValue(lookupFailure)
    const definition = { ...switchField, scope: 'document' as const }
    const wrapper = mount(ParameterField, { props: { definition }, global: { stubs } })
    await wrapper.get('input').setValue(true)
    await flushPromises()
    store.selectedBusId = 'bus-2'
    if (documentAvailable) {
      store.loadConfig.mockResolvedValue({ config: store.config, document: { startup: { open_browser: false } } })
    } else store.loadConfig.mockRejectedValue(new Error('重新读取文档失败'))
    await wrapper.get('.instant-retry').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenLastCalledWith('original', 'bus-1')
    expect(wrapper.get('.switch-status').text()).toBe('状态待确认')
    expect(wrapper.get('input').element.disabled).toBe(true)
    expect(wrapper.find('.instant-discard').exists()).toBe(false)
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    wrapper.unmount()
  })

  it.each([['连接换代', false], ['跨总线切换', true]])(
    '%s 期间返回的旧请求只保留原 ID，等待当前作用域核对', async (_context, switchingBus) => {
    const store = testStore()
    let finish!: () => void
    const pending = new Promise<void>(resolve => { finish = resolve })
    store.captureScope = () => {
      const epoch = store.state.connection_epoch
      const bus = store.selectedBusId
      return {
        assert() {
          if (store.state.connection_epoch !== epoch || store.selectedBusId !== bus) throw new Error('连接已更换')
        },
        assertView() {
          if (store.selectedBusId !== bus) throw new Error('总线已更换')
        },
      }
    }
    store.requestSetting.mockImplementation(async (action, args, onSubmit) => {
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      onSubmit?.('before-change')
      await pending
      return {}
    })
    store.commandResult.mockResolvedValue({ state: 'pending' })
    const wrapper = mount(ParameterField, { props: { definition: switchField }, global: { stubs } })
    await wrapper.get('input').setValue(true)
    await flushPromises()
    expect(wrapper.get('.switch-status').text()).toBe('保存中')
    if (switchingBus) store.selectedBusId = 'bus-2'
    store.state = { ...store.state, connection_epoch: 2 }
    finish()
    await flushPromises()
    if (switchingBus) {
      expect(wrapper.get('.switch-status').text()).toBe('已关闭')
      expect(wrapper.find('.instant-retry').exists()).toBe(false)
      store.selectedBusId = 'bus-1'
      await nextTick()
    }
    expect(wrapper.get('.switch-status').text()).toBe('状态待确认')
    expect(wrapper.get('input').element.checked).toBe(false)
    expect(store.commandResult).not.toHaveBeenCalled()
    await wrapper.get('.instant-retry').trigger('click')
    await flushPromises()
    expect(store.commandResult).toHaveBeenCalledExactlyOnceWith('before-change')
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    wrapper.unmount()
  })

})

describe('两点校准', () => {
  it('输入更新后忽略迟到计算响应，并在新预览后一起保存参数和记录', async () => {
    const store = testStore()
    let returnFirst!: (value: { calibration: { gain: number; offset: number } }) => void
    const first = new Promise(resolve => { returnFirst = resolve })
    let calls = 0
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'calibration_two_point') return calls++ === 0 ? first : { calibration: { gain: 2, offset: 0 } }
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[], 'reconnect') }
      return { config: store.config }
    })
    const editor = reactive(createChannelEditor())
    const wrapper = mount(TwoPointCalibration, { props: { editor,
      channel: { id: 'ai-1:AI1', module_id: 'ai-1', channel: 1, label: 'AI1', kind: 'ai' } }, global: { stubs } })
    await wrapper.get('button').trigger('click')
    await wrapper.findAll('input')[3].setValue('2')
    returnFirst({ calibration: { gain: 1, offset: 0 } })
    await flushPromises()
    expect(wrapper.findAll('button')).toHaveLength(1)
    expect(wrapper.text()).toContain('重新计算')
    expect(store.requestSetting.mock.calls.map(([action]) => action)).toEqual(['calibration_two_point'])
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.findAll('button')[1].trigger('click')
    await flushPromises()
    const [, request] = store.requestSetting.mock.calls.at(-1)!
    expect(request?.changes).toEqual([
      { path: ['channels', 'ai-1:AI1', 'calibration'], base: { enabled: false, gain: 1, offset: 0 }, value: { enabled: false, gain: 2, offset: 0 } },
      { path: ['channels', 'ai-1:AI1', 'measurements'], base: [], value: [expect.objectContaining({ y2: 2, gain: 2 })] },
    ])
    wrapper.unmount()
  })

  it('结果未知时保留原命令，重新挂载后确认记录也不会重复提交', async () => {
    const store = testStore()
    let submitted: ChangeRequest[] = []
    store.requestSetting.mockImplementation(async (action, args) => {
      if (action === 'calibration_two_point') return { calibration: { gain: 2, offset: 0 } }
      if (action === 'preview_settings') return { plan: plan(args?.changes as ChangeRequest[]) }
      submitted = args?.changes as ChangeRequest[]
      throw new ApiError('原命令仍在执行', 0, [], 'pending', 'two-points-old')
    })
    const editor = reactive(createChannelEditor())
    const channel = { id: 'ai-1:AI1', module_id: 'ai-1', channel: 1, label: 'AI1', kind: 'ai' }
    const wrapper = mount(TwoPointCalibration, { props: { channel, editor }, global: { stubs } })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(editor.pendingCalibration?.commandId).toBe('two-points-old')
    wrapper.unmount()

    store.config.channels['ai-1:AI1'].measurements = submitted[1].value
    store.commandResult.mockResolvedValue({ state: 'complete' })
    const reopened = mount(TwoPointCalibration, { props: { channel, editor }, global: { stubs } })
    await reopened.findAll('button')[1].trigger('click')
    await flushPromises()
    expect(reopened.text()).toContain('校准测量记录已保存')
    expect(store.commandResult).toHaveBeenCalledWith('two-points-old')
    expect(editor.pendingCalibration).toBeUndefined()
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    reopened.unmount()
  })
})
