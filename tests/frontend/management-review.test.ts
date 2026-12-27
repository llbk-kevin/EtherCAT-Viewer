import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { defineComponent, nextTick, reactive } from 'vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import SystemPage from '../../viewer/frontend/src/pages/SystemPage.vue'
import TopologyPage from '../../viewer/frontend/src/pages/TopologyPage.vue'
import { configurationChanges } from '../../viewer/frontend/src/lib/configurationReview'

const mocks = vi.hoisted(() => ({ store: {} }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/navigation', () => ({ useNavigationStore: () => ({ selectModule: vi.fn() }) }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: vi.fn() }) }))
enableAutoUnmount(afterEach)

const global = { stubs: {
  ParameterField: true, ModulePicture: true,
  ElButton: defineComponent({ template: '<button><slot /></button>' }),
} }
const output = (id: string, channel: number) => ({
  id, channel, module_id: 'out', label: '耦合器 1 / EL4134 / AO' + channel, kind: 'ao',
})
function currentDocument() {
  const card = {
    id: '1', name: '控制卡', enabled: true, host: '127.0.0.1', port: 6000,
    ao: ['out:AO1'], ao_writable: [false], start_on_boot: false, authorize_on_boot: false,
  }
  const bus = {
    id: 'a', name: '测试总线', revision: 7, hardware: { interface: 'adapter-a' }, startup: { auto_connect: false },
    topology: { fingerprint: 'saved', channels: { ai: [], ao: [output('out:AO1', 1), output('out:AO2', 2)], typed: [] } },
    bridge: { cards: [card, { ...card, id: '2', name: '采集卡', port: 6001, ao: ['out:AO2'], ao_writable: [false] }] },
    channels: { 'out:AO1': { calibration: { enabled: true, gain: 1, offset: 0 }, engineering: { enabled: true, unit: 'N' } } },
    faults: { policies: { tcp: { 'out:AO1': { action: 'zero', voltage: 0 } } } },
  }
  return { version: 4, revision: 31, startup: { login: false }, buses: [bus] }
}
function createStore() {
  const saved = currentDocument()
  return reactive({
    selectedBusId: 'a', buses: [{ id: 'a', name: '测试总线' }], canManage: true, pending: 0,
    transport: 'online', sampleAvailability: 'offline', config: saved.buses[0], configError: '',
    state: {
      app_version: '0.4.0', connection: 'REVIEW',
      discovery: { fingerprint: 'scan-1', channels: { ai: [], ao: [output('out:AO2', 2), output('out:AO3', 3)], typed: [] } },
    },
    get: vi.fn().mockResolvedValue({ items: [] }), requestSetting: vi.fn(),
    command: vi.fn().mockResolvedValue({}), loadConfig: vi.fn().mockResolvedValue({ document: saved }),
  })
}
let store: ReturnType<typeof createStore>
beforeEach(() => {
  store = createStore()
  mocks.store = store
})
function system() {
  const page = mount(SystemPage, { global })
  const button = (label: string) => page.findAll('button').find(b => b.text().startsWith(label))!
  async function click(label: string) {
    await button(label).trigger('click')
    await flushPromises()
  }
  return { page, button, click }
}

describe('配置恢复与导入核对', () => {
  it('备份仅供预览，取消后重建需再次确认，并提交本机文档修订号', async () => {
    store.configError = '配置无法解析'
    const backup = { ...currentDocument(), revision: 15 }
    const defaults = { ...currentDocument(), revision: 1, startup: { login: true } }
    store.requestSetting.mockResolvedValueOnce({ proposed: backup }).mockResolvedValueOnce({ proposed: defaults })
    const { page, click } = system()
    expect(page.get('[role="alert"]').text()).toContain('配置无法解析')
    expect(page.get('#config-export').attributes('disabled')).toBeDefined()
    await click('检查本地备份')
    expect(store.requestSetting).toHaveBeenCalledWith('recovery_preview', { source: 'backup' })
    expect(page.get('#import-summary').text()).toContain('本地备份')
    await click('取消导入')
    expect(page.find('#import-preview').exists()).toBe(false)
    await click('预览重建为默认配置')
    expect(store.requestSetting).toHaveBeenCalledWith('recovery_preview', { source: 'defaults' })
    expect(page.get('#import-summary').text()).toContain('默认配置')
    expect(page.get('#import-preview').text()).toContain('Windows 登录启动 开')
    expect(store.command).not.toHaveBeenCalled()
    await click('清零断开并导入')
    expect(store.command).toHaveBeenCalledExactlyOnceWith('config_save', { config: defaults, revision: 31 })
    expect(page.find('#import-preview').exists()).toBe(false)
  })

  it('备份检查失败后可重试，管理权丢失时迟到的预览不能继续导入', async () => {
    store.configError = '配置无法解析'
    let finish!: (reply: unknown) => void
    const waiting = new Promise(resolve => { finish = resolve })
    store.requestSetting.mockRejectedValueOnce(new Error('备份校验失败')).mockReturnValueOnce(waiting)
    const { page, click, button } = system()
    await click('检查本地备份')
    expect(page.get('.field-error').text()).toContain('备份校验失败')
    await click('检查本地备份')
    expect(store.requestSetting).toHaveBeenCalledTimes(2)
    store.canManage = false
    finish({ proposed: currentDocument() })
    await flushPromises()
    expect(page.find('#import-preview').exists()).toBe(false)
    for (const label of ['检查本地备份', '预览重建为默认配置', '导入配置']) {
      expect(button(label).attributes('disabled')).toBeDefined()
    }
    expect(store.command).not.toHaveBeenCalled()
  })

  it('选择文件后先列出写权限、失联电压、校准与启动风险，转只读后不能提交', async () => {
    const proposed = currentDocument()
    const bus = proposed.buses[0]
    bus.hardware.interface = 'adapter-b'
    bus.startup.auto_connect = true
    const card = bus.bridge.cards[0]
    card.ao_writable[0] = true
    card.start_on_boot = true
    card.authorize_on_boot = true
    bus.channels['out:AO1'].calibration.offset = -0.25
    bus.channels['out:AO1'].engineering.unit = 'kN'
    bus.faults.policies.tcp['out:AO1'] = { action: 'value', voltage: -0.5 }
    const { page } = system()
    const input = page.get('input[type="file"]')
    const file = new File([JSON.stringify(proposed)], '台架副本.json', { type: 'application/json' })
    Object.defineProperty(input.element, 'files', { value: [file] })
    await input.trigger('change')
    await flushPromises()
    expect(page.get('#import-summary').text()).toMatch(/台架副本.json.*清零.*断开全部总线/)
    const changes = page.findAll('#import-preview li').map(li => li.text())
    for (const risk of [/网卡变更/, /启动时连接 开/, /控制卡.*启动监听 开.*启动授权 开/,
      /新增写权限.*控制卡.*AO1.*EL4134.*AO1/, /AO1.*校准.*偏移 -0.25 V/, /AO1.*物理量映射.*kN/,
      /AO1.*TCP失联.*指定电压 -0.5 V/]) {
      expect(changes.some(text => risk.test(text)), String(risk)).toBe(true)
    }
    expect(changes.join('')).not.toContain('采集卡')
    store.canManage = false
    await nextTick()
    expect(page.get('#config-import-apply').attributes('disabled')).toBeDefined()
    await page.get('#config-import-apply').trigger('click')
    expect(store.command).not.toHaveBeenCalled()
  })

  it('按稳定 ID 核对虚拟卡，调换顺序不产生权限变化，移除卡会单独提示', () => {
    const original = currentDocument(), updated = currentDocument()
    updated.buses[0].bridge.cards.reverse()
    expect(configurationChanges(original, updated)).toEqual([])
    updated.buses[0].bridge.cards.pop()
    expect(configurationChanges(original, updated)).toEqual([expect.stringContaining('移除虚拟卡 控制卡')])
  })
})

describe('系统页正式版更新', () => {
  const release = {
    current: '0.4.0', version: '0.5.0', available: true, name: '测试更新.exe', size: 8 * 1048576,
    url: 'https://example.invalid/releases/tag/v0.5.0',
  }
  const verified = { ...release, path: '模拟目录/测试更新.exe', sha256: 'ab'.repeat(32) }

  it('只读时不能检查更新，检查途中失去管理权后不能下载', async () => {
    store.canManage = false
    const { button, click, page } = system()
    expect(page.text()).toContain('当前版本 0.4.0')
    expect(button('检查更新').attributes('disabled')).toBeDefined()
    await click('检查更新')
    expect(store.requestSetting).not.toHaveBeenCalled()
    store.canManage = true
    await nextTick()
    let finish!: (reply: unknown) => void
    store.requestSetting.mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
    await button('检查更新').trigger('click')
    expect(button('正在检查').attributes('disabled')).toBeDefined()
    store.canManage = false
    finish({ update: release })
    await flushPromises()
    expect(button('下载并校验').attributes('disabled')).toBeDefined()
    await click('下载并校验')
    expect(store.requestSetting).toHaveBeenCalledExactlyOnceWith('check_update', {})
  })

  it.each(['0.3.0', '0.4.0'])('正式版 %s 不高于当前版本时展示版本并隐藏下载', async version => {
    store.requestSetting.mockResolvedValueOnce({ update: { ...release, version, available: false } })
    const { page, click, button } = system()
    await click('检查更新')
    expect(page.text()).toContain('最新正式版 v' + version)
    expect(page.text()).toContain('没有更高的正式版')
    expect(button('下载并校验')).toBeUndefined()
    expect(button('打开下载文件夹')).toBeUndefined()
  })

  it('校验失败可重试，成功后显示摘要和安全提示，单独点击才打开文件夹', async () => {
    store.requestSetting.mockResolvedValueOnce({ update: release })
      .mockRejectedValueOnce(new Error('文件摘要不符'))
      .mockResolvedValueOnce({ update: verified })
      .mockResolvedValueOnce({ update: {} })
    const { page, click, button } = system()
    expect(store.requestSetting).not.toHaveBeenCalled()
    await click('检查更新')
    expect(page.text()).toContain('最新正式版 v0.5.0')
    expect(button('下载并校验').text()).toContain('8.0 MiB')
    expect(store.requestSetting).toHaveBeenCalledExactlyOnceWith('check_update', {})
    await click('下载并校验')
    expect(page.get('[role="alert"]').text()).toContain('文件摘要不符')
    expect(page.text()).not.toContain('校验已通过')
    expect(button('打开下载文件夹')).toBeUndefined()
    await click('下载并校验')
    expect(page.find('[role="alert"]').exists()).toBe(false)
    for (const detail of ['校验已通过', verified.path, verified.sha256, '清零并锁定']) {
      expect(page.text()).toContain(detail)
    }
    expect(store.requestSetting.mock.calls).toEqual([
      ['check_update', {}], ['download_update', { version: '0.5.0' }], ['download_update', { version: '0.5.0' }],
    ])
    await click('打开下载文件夹')
    expect(store.requestSetting).toHaveBeenLastCalledWith('show_update', {})
    expect(store.command).not.toHaveBeenCalled()
  })

  it('重新检查未收到发布信息时撤下旧下载入口，重试成功后恢复', async () => {
    store.requestSetting.mockResolvedValueOnce({ update: release }).mockResolvedValueOnce({})
      .mockResolvedValueOnce({ update: release })
    const { page, click, button } = system()
    await click('检查更新')
    await click('检查更新')
    expect(page.get('[role="alert"]').text()).toContain('没有收到发布信息')
    expect(button('下载并校验')).toBeUndefined()
    await click('检查更新')
    expect(page.find('[role="alert"]').exists()).toBe(false)
    expect(button('下载并校验').attributes('disabled')).toBeUndefined()
  })
})

describe('拓扑变化与虚拟卡核对', () => {
  function topology() {
    const page = mount(TopologyPage, { global })
    const review = page.get('#topology-review')
    const check = review.get<HTMLInputElement>('input[type="checkbox"]')
    const confirm = review.get<HTMLButtonElement>('#confirm-topology')
    return { review, check, confirm }
  }

  it('区分失效映射和保留映射，显式核对后才提交扫描指纹和总线修订号', async () => {
    const { review, check, confirm } = topology()
    const impacts = review.findAll('li').map(row => row.text())
    expect(impacts).toEqual(expect.arrayContaining([
      expect.stringMatching(/移除.*AO1.*校准.*物理量映射.*失联策略/),
      expect.stringMatching(/新增.*AO3.*初始参数/),
      expect.stringMatching(/控制卡.*解除.*AO1.*停用本卡和自动接管/),
      expect.stringMatching(/采集卡.*保留.*6001/),
    ]))
    expect(confirm.element.disabled).toBe(true)
    await confirm.trigger('click')
    expect(store.command).not.toHaveBeenCalled()
    await check.setValue(true)
    expect(confirm.element.disabled).toBe(false)
    await confirm.trigger('click')
    await flushPromises()
    expect(store.command).toHaveBeenCalledExactlyOnceWith('confirm_topology', {
      fingerprint: 'scan-1', review_mappings: true, review_revision: 7,
    })
    expect(store.loadConfig).toHaveBeenCalledTimes(1)
  })

  it.each([
    { field: '扫描指纹', change: () => { store.state.discovery.fingerprint = 'scan-2' } },
    { field: '配置修订号', change: () => { store.config.revision++ } },
    { field: '当前总线', change: () => { store.selectedBusId = 'b' } },
  ])('$field 改变后必须重新核对', async ({ change }) => {
    const { check, confirm } = topology()
    await check.setValue(true)
    expect(confirm.element.disabled).toBe(false)
    change()
    await nextTick()
    expect(check.element.checked).toBe(false)
    expect(confirm.element.disabled).toBe(true)
    await confirm.trigger('click')
    expect(store.command).not.toHaveBeenCalled()
  })

  it('已核对后转只读不能继续确认', async () => {
    const { check, confirm } = topology()
    await check.setValue(true)
    expect(confirm.element.disabled).toBe(false)
    store.canManage = false
    await nextTick()
    expect(confirm.element.disabled).toBe(true)
    await confirm.trigger('click')
    expect(store.command).not.toHaveBeenCalled()
  })
})
