import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, nextTick, reactive } from 'vue'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ParameterField from '../../viewer/frontend/src/components/ParameterField.vue'
import CommunicationSettings from '../../viewer/frontend/src/components/modules/CommunicationSettings.vue'
import { measurementText } from '../../viewer/frontend/src/components/modules/channelEditor'
import type { ParameterDefinition } from '../../viewer/frontend/src/components/modules/parameters'
import { DraftRegistry, valueAt } from '../../viewer/frontend/src/lib/drafts'
import SystemPage from '../../viewer/frontend/src/pages/SystemPage.vue'
import type { ChangeRequest, SettingPlan, WireRecord } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: undefined as ReturnType<typeof createStore>['store'] | undefined, notice: vi.fn() }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: mocks.notice }) }))

const Button = defineComponent({ template: '<button><slot /></button>' })
const global = { stubs: { ElButton: Button, HelpTip: true } }
const wrappers: VueWrapper[] = []
const startupPath = ['startup', 'open_browser']
const periodPath = ['hardware', 'period_ms']
const switchField: ParameterDefinition = { path: startupPath, label: '自动打开管理网页', kind: 'switch', instant: true }
const periodField: ParameterDefinition = { path: periodPath, label: '通信周期', kind: 'number', min: 1, max: 50, step: 1 }

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

function createStore() {
  const persisted = { startup: { open_browser: false }, hardware: { period_ms: 10 }, revision: 1 }
  const store = reactive({
    config: structuredClone(persisted), document: { revision: 1 }, configPath: '', login: {},
    drafts: new DraftRegistry(persisted), canManage: true, selectedBusId: 'bus-a',
    sampleAvailability: 'live', capabilities: [], buses: [{ id: 'bus-a', name: '台架' }],
    state: { connection: 'OP', connection_epoch: 'epoch-1', ready: true } as WireRecord,
    captureScope: vi.fn(() => ({ assert: vi.fn(), assertView: vi.fn() })), command: vi.fn(),
    loadConfig: vi.fn(async () => refresh()),
    requestSetting: vi.fn(async (action: string, args: { changes: ChangeRequest[] }): Promise<{ plan?: SettingPlan; config?: WireRecord }> => {
      if (action === 'preview_settings') return { plan: { mode: 'offline', changes: args.changes } }
      accept(args.changes)
      return { config: store.config }
    }),
  })
  function setSaved(changes: ChangeRequest[]) {
    for (const { path, value } of changes) {
      if (path.join('/') === startupPath.join('/')) persisted.startup.open_browser = value
      if (path.join('/') === periodPath.join('/')) persisted.hardware.period_ms = value
    }
    persisted.revision++
  }
  function refresh(): { config: typeof persisted; document: { revision: number } } {
    const config = structuredClone(persisted)
    store.config = config
    store.drafts.sync(config)
    return { config, document: { revision: config.revision } }
  }
  function accept(changes: ChangeRequest[]) {
    setSaved(changes)
    const config = structuredClone(persisted)
    store.drafts.accepted(config, changes)
    store.config = config
  }
  return { store, setSaved }
}

let session: ReturnType<typeof createStore>
beforeEach(() => {
  session = createStore()
  mocks.store = session.store
  mocks.notice.mockClear()
})
afterEach(() => {
  for (const wrapper of wrappers.splice(0)) wrapper.unmount()
  vi.unstubAllGlobals()
  document.body.replaceChildren()
})

function mountField(definition = switchField, attached = false) {
  const wrapper = mount(ParameterField, { props: { definition }, global, ...(attached ? { attachTo: document.body } : {}) })
  wrappers.push(wrapper)
  return wrapper
}

async function toggle(wrapper: VueWrapper, checked: boolean) {
  const control = wrapper.get('input[role="switch"]')
  const input = control.element as HTMLInputElement
  input.checked = checked
  await control.trigger('change')
}

function button(wrapper: VueWrapper, text: string) {
  const match = wrapper.findAll('button').find(candidate => candidate.text() === text)
  if (!match) throw new Error('找不到按钮 ' + text)
  return match
}

describe('单字段即时保存', () => {
  it('提交当前开关，未应用的通信周期草稿不会一并提交', async () => {
    const { store } = session
    store.drafts.edit(periodPath, 20)
    const wrapper = mountField()
    await toggle(wrapper, true)
    await flushPromises()
    expect(store.requestSetting).toHaveBeenNthCalledWith(2, 'apply_settings', {
      changes: [{ path: startupPath, base: false, value: true }],
      approved: [{ path: startupPath, base: false, value: true }],
    }, expect.any(Function))
    expect(store.drafts.entries.has(JSON.stringify(startupPath))).toBe(false)
    expect(store.drafts.entry(periodPath)).toMatchObject({ draft: 20, dirty: true })
    expect(valueAt(store.config, startupPath)).toBe(true)
    expect(wrapper.text()).toContain('已开启')
    expect(wrapper.attributes('aria-busy')).toBe('false')
  })

  it('保存后恢复原开关的焦点，并保留用户转移的新焦点', async () => {
    const frames: FrameRequestCallback[] = []
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => frames.push(callback))
    const wrapper = mountField(switchField, true)
    const input = wrapper.get<HTMLInputElement>('input').element
    const other = document.createElement('button')
    document.body.append(other)
    const original = session.store.requestSetting.getMockImplementation()!
    for (const next of [true, false]) {
      const gate = deferred<void>()
      session.store.requestSetting.mockImplementationOnce(original).mockImplementationOnce(async (action, args) => {
        await gate.promise
        return original(action, args)
      })
      input.focus()
      expect(document.activeElement).toBe(input)
      await toggle(wrapper, next)
      expect(input.disabled).toBe(true)
      if (next) input.blur()
      else other.focus()
      gate.resolve()
      await flushPromises()
      frames.splice(0).forEach(frame => frame(0))
      expect(document.activeElement).toBe(next ? input : other)
    }
  })

  it('保存失败显示已确认的旧值并可从字段重试', async () => {
    const { store } = session
    const original = store.requestSetting.getMockImplementation()!
    store.requestSetting.mockImplementationOnce(original).mockRejectedValueOnce(new Error('暂时失败'))
    const wrapper = mountField()
    await toggle(wrapper, true)
    await flushPromises()
    expect(wrapper.get('.field-error').text()).toContain('暂时失败')
    expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(false)
    expect(wrapper.text()).toContain('已关闭')
    await button(wrapper, '重试保存').trigger('click')
    await flushPromises()
    expect(wrapper.find('.field-error').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(true)
  })

  it('保存响应丢失时回读已经生效的值', async () => {
    const { store, setSaved } = session
    const original = store.requestSetting.getMockImplementation()!
    store.requestSetting.mockImplementationOnce(original).mockImplementationOnce(async (_action, args) => {
      setSaved(args.changes)
      throw new Error('响应超时')
    })
    const wrapper = mountField()
    await toggle(wrapper, true)
    await flushPromises()
    expect(store.loadConfig).toHaveBeenCalledTimes(1)
    expect(wrapper.find('.field-error').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(true)
    expect(wrapper.text()).toContain('已开启')
  })

  it('回读也不可达时保留待确认状态，重试先回读再提交', async () => {
    const { store } = session
    const original = store.requestSetting.getMockImplementation()!
    store.requestSetting.mockImplementationOnce(original).mockRejectedValueOnce(new Error('连接中断'))
    store.loadConfig.mockRejectedValueOnce(new Error('无法读取后台'))
    const wrapper = mountField()
    await toggle(wrapper, true)
    await flushPromises()
    expect(wrapper.get('.field-error').text()).toContain('当前状态无法确认')
    expect(wrapper.text()).toContain('状态待确认')
    await button(wrapper, '重试保存').trigger('click')
    await flushPromises()
    expect(store.loadConfig).toHaveBeenCalledTimes(2)
    expect(store.loadConfig.mock.invocationCallOrder[1]).toBeLessThan(store.requestSetting.mock.invocationCallOrder[2])
    expect(wrapper.find('.field-error').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(true)
  })

  it('保存期间忽略重复触发', async () => {
    const { store } = session
    const gate = deferred<void>()
    const original = store.requestSetting.getMockImplementation()!
    store.requestSetting.mockImplementationOnce(original).mockImplementationOnce(async (action, args) => {
      await gate.promise
      return original(action, args)
    })
    const wrapper = mountField()
    await toggle(wrapper, true)
    expect(wrapper.text()).toContain('保存中')
    await toggle(wrapper, false)
    gate.resolve()
    await flushPromises()
    expect(store.requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')).toHaveLength(1)
    expect(wrapper.get<HTMLInputElement>('input').element.checked).toBe(true)
  })

  it('只读页面不会发出即时保存请求', async () => {
    session.store.canManage = false
    const wrapper = mountField()
    expect(wrapper.get<HTMLInputElement>('input').element.disabled).toBe(true)
    await toggle(wrapper, true)
    expect(session.store.requestSetting).not.toHaveBeenCalled()
    expect(session.store.drafts.entries.size).toBe(0)
  })
})

it('普通字段失败只在本字段提示并保留草稿，重试后显示已保存', async () => {
  const { store } = session
  const original = store.requestSetting.getMockImplementation()!
  let fail = true
  store.requestSetting.mockImplementation(async (action, args) => {
    expect(args.changes).toEqual([{ path: periodPath, base: 10, value: 12 }])
    if (action === 'apply_settings' && fail) throw new Error('参数校验失败')
    return original(action, args)
  })
  const wrapper = mountField(periodField)
  await wrapper.get('input').setValue('12')
  await vi.waitFor(() => expect(wrapper.get('.apply-setting').text()).toBe('保存参数'))
  await wrapper.get('.apply-setting').trigger('click')
  await flushPromises()
  expect(wrapper.get('.field-error').text()).toContain('参数校验失败')
  expect(store.drafts.entry(periodPath)).toMatchObject({ draft: 12, dirty: true })
  fail = false
  await button(wrapper, '重试').trigger('click')
  await flushPromises()
  expect(wrapper.find('.field-error').exists()).toBe(false)
  expect(wrapper.get('.apply-setting').text()).toBe('已保存')
  expect(store.config.hardware.period_ms).toBe(12)
  expect(store.drafts.entry(periodPath)).toMatchObject({ draft: 12, dirty: false })
  expect(mocks.notice).not.toHaveBeenCalled()
})

it('从历史测量点恢复校准系数', () => {
  const text = measurementText({ x1: 0, y1: -0.01, x2: 1, y2: 1.99 })
  expect(text).toContain('增益 2 · 偏移 -0.01 V')
  expect(text).not.toMatch(/undefined|NaN/)
})

it('选中旧版本配置会移除先前有效的导入确认', async () => {
  const wrapper = mount(SystemPage, { global })
  wrappers.push(wrapper)
  const input = wrapper.get<HTMLInputElement>('input[type="file"]')
  for (const version of [4, 2]) {
    const file = new File([JSON.stringify({ version, buses: [{ id: 'bus-a' }] })], 'viewer.json')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.find('#import-preview').exists()).toBe(version === 4)
  }
  expect(wrapper.get('.field-error').text()).toContain('配置版本必须为 4')
  expect(session.store.command).not.toHaveBeenCalled()
})

it('继承的默认保护策略与回读匹配时无告警，真实漂移才显示', async () => {
  const path = ['faults', 'policies', 'bus', 'module:AO3']
  const zero = { action: 'zero', voltage: 0 }
  const hold = { action: 'hold', voltage: 0 }
  const { store } = session
  const box = store.config as WireRecord
  store.state.parameter_readback = { connected: true, values: { [path.join('/')]: zero } }
  const wrapper = mountField({ path, label: '总线保护', kind: 'policy', fallback: zero, compact: true })
  expect(wrapper.find('.setting-values').exists()).toBe(false)
  store.state.parameter_readback.values[path.join('/')] = hold
  await nextTick()
  expect(wrapper.get('.setting-values').text()).toContain('不一致')
  box.faults = { policies: { bus: { 'module:AO3': hold } } }
  await nextTick()
  expect(wrapper.find('.setting-values').exists()).toBe(false)
})

it('显式维护每次确认一项，取消、跨代及只读状态均不能执行', async () => {
  const { store } = session
  store.state.parameter_readback = { fields: { key: { polling: { status: 'needs_maintenance' } } } }
  store.state.diagnostic = { needs_maintenance: 0 }
  store.command.mockResolvedValue({ maintenance: { protection: { state: 'acknowledged' }, readback: { status: 'partial' } } })
  const wrapper = mount(CommunicationSettings, { global: { stubs: { ...global.stubs, ParameterField: true } } })
  wrappers.push(wrapper)
  const parameter = '读取一项待维护参数'
  const confirm = '确认清零锁定并读取'
  await button(wrapper, parameter).trigger('click')
  expect(wrapper.text()).toContain('停止输出任务及桥接发布')
  expect(wrapper.text()).not.toContain('读取一项待维护诊断')
  expect(store.command).not.toHaveBeenCalled()
  await button(wrapper, '取消').trigger('click')
  expect(wrapper.text()).not.toContain(confirm)
  await button(wrapper, parameter).trigger('click')
  store.state.connection_epoch = 'epoch-2'
  await nextTick()
  expect(wrapper.text()).not.toContain(confirm)
  expect(store.command).not.toHaveBeenCalled()
  await button(wrapper, parameter).trigger('click')
  await button(wrapper, confirm).trigger('click')
  await flushPromises()
  expect(store.command).toHaveBeenCalledExactlyOnceWith('maintenance_read', { target: 'parameter' })
  expect(mocks.notice).toHaveBeenCalledWith(expect.stringContaining('部分读数'), false)
  expect(wrapper.text()).not.toContain(confirm)
  store.state.parameter_readback.fields.key = { polling: { status: 'partial', maintenance_pending: true } }
  store.canManage = false
  await nextTick()
  expect(button(wrapper, parameter).attributes('disabled')).toBeDefined()
  expect(store.command).toHaveBeenCalledTimes(1)
})
