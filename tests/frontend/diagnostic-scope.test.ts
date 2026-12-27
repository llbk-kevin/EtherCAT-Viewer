import { afterEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { nextTick, reactive } from 'vue'
import DiagnosticsPage from '../../viewer/frontend/src/pages/DiagnosticsPage.vue'
import ParameterField from '../../viewer/frontend/src/components/ParameterField.vue'
import { downsample } from '../../viewer/frontend/src/lib/plot'
import type { ChangeRequest } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} as any }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
enableAutoUnmount(afterEach)

it('事件分类在各自最近 100 条内查找，较早的报警不会被其他类别挤掉', async () => {
  const event = (n: number, category: string, message: string) => ({
    event_id: String(n), time_ms: 1700000000000 + n, category, message,
    severity: category === 'alarm' ? 'error' : 'info', revision: 1, fragment_state: 'none',
  })
  const events = [
    event(0, 'alarm', '探头断线'),
    ...Array.from({ length: 100 }, (_, i) => event(i + 1, 'control', '控制记录 ' + (i + 1))),
  ]
  mocks.store = reactive({
    selectedBusId: 'a', state: { connection: 'OP' }, config: { topology: { channels: {} } },
    lastSample: null, sampleAvailability: 'waiting', canManage: true,
    get: vi.fn(async (url: string) => url.startsWith('/api/diagnostics/history')
      ? { rows: [] } : { generation: 1, events }),
  })
  const page = mount(DiagnosticsPage, {
    attachTo: document.body, props: { active: true }, global: { stubs: {
      CommunicationSettings: true, TimePlot: true, HelpTip: true,
      EventDetail: { props: ['event'], template: '<p class="event">{{ event.message }}</p>' },
    } },
  })
  await flushPromises()
  const messages = () => page.findAll('.event').filter(e => e.isVisible()).map(e => e.text())
  const filter = page.get('select[aria-label="事件分类"]')
  expect(messages()).toHaveLength(100)
  expect(messages()[0]).toBe('控制记录 100')
  await filter.setValue('alarm')
  expect(messages()).toEqual(['探头断线'])
  await filter.setValue('control')
  expect(messages()).toHaveLength(100)
  expect(messages()).not.toContain('探头断线')
})

it('所有总线能查旧导入记录，图上仍只标当前总线，换总线后缩回本总线', async () => {
  const old = { bus_id:'old', bus_name:'旧总线', event_id:'old-event', category:'control',
    message:'导入前核对', revision:1, time_ms:3000, severity:'warning', fragment_state:'none' }
  const current = { ...old, bus_id:'a', bus_name:'现总线', event_id:'new-event', time_ms:4000, message:'现在' }
  const get = vi.fn(async (url:string) => {
    if (url.startsWith('/api/diagnostics/history')) return {rows:[]}
    if (url.startsWith('/api/events/old-event?')) {
      expect(url).toContain('scope=all')
      return {generation:'g',event:{...old,import_stop:{result:'输出状态无法确认',disconnected:true}}}
    }
    return {generation:'g',events:url.includes('scope=all') ? [old,current] : [current]}
  })
  mocks.store = reactive({selectedBusId:'a', state:{connection:'DISCONNECTED'}, config:{topology:{channels:{}}},
    lastSample:null, sampleAvailability:'waiting', canManage:true, get})
  const page = mount(DiagnosticsPage, {props:{active:true},global:{stubs:{CommunicationSettings:true,
    HelpTip:true,TimePlot:{props:['eventTimes'],template:'<span class="marks">{{eventTimes}}</span>'}}}})
  await flushPromises()
  expect(page.text()).not.toContain('旧总线')
  const select = page.get('select[aria-label="查看、导出与清空范围"]')
  await select.setValue('all')
  await flushPromises()
  expect(page.text()).toContain('旧总线')
  expect(page.text()).toContain('清空所有总线诊断')
  expect(page.get('a[href*="diagnostics/export"]').attributes('href')).toContain('scope=all')
  expect(JSON.parse(page.get('.marks').text())).toEqual([4])
  const oldDetail = page.findAll('details.event').find(d=>d.text().includes('旧总线'))!
  ;(oldDetail.element as HTMLDetailsElement).open = true
  await oldDetail.trigger('toggle')
  await flushPromises()
  expect(oldDetail.text()).toContain('输出状态无法确认')
  mocks.store.selectedBusId = 'b'
  await flushPromises()
  expect((select.element as HTMLSelectElement).value).toBe('bus')
  expect(page.text()).not.toContain('旧总线')
  expect(page.get('a[href*="diagnostics/export"]').attributes('href')).toContain('scope=bus')
})

describe('实时曲线上的调度漏期', () => {
  function series(schedule: number[]) {
    const rows = schedule.map((scheduled_seq, i) => ({
      seq: i + 1, scheduled_seq, time_ns: scheduled_seq * 1e6, ai: [i + 1], ao: [],
    }))
    return downsample(rows, 0, 0, 1, 1, row => row.ai[0])
  }
  it('同一像素内连续的样本序号跨过计划时隙时仍要断线，保留两侧有效值', () => {
    const [time, values] = series([10, 12])
    expect(values).toEqual([1, null, 2])
    expect(time[1]).toBeGreaterThan(time[0])
    expect(time[1]).toBeLessThan(time[2])
  })
  it('计划序号相对样本序号有固定偏移且连续时保持连线', () => {
    expect(series([10, 11])[1]).toEqual([1, 2])
  })
})

it('启动开关以数字字符串作为卡 ID，读取、重排和提交均指向原卡', async () => {
  const first = { id: '1', start_on_boot: false }
  const second = { id: 'other', start_on_boot: true }
  const path = ['bridge', 'cards', '1', 'start_on_boot']
  const requestSetting = vi.fn(async (action: string, { changes }: { changes: ChangeRequest[] }) => {
    if (action === 'preview_settings') return { plan: { mode: 'offline', changes } }
    return {}
  })
  mocks.store = reactive({
    config: { bridge: { cards: [first, second] } }, state: {}, selectedBusId: 'a', canManage: true,
    captureScope: () => ({ assert: vi.fn() }), requestSetting,
  })
  const field = mount(ParameterField, {
    props: { definition: { path, label: '启动时监听本卡', kind: 'switch', instant: true } },
    global: { stubs: { HelpTip: true, ElButton: true } },
  })
  const toggle = field.get<HTMLInputElement>('input[role="switch"]')
  expect(toggle.element.checked).toBe(false)
  mocks.store.config.bridge.cards.reverse()
  await nextTick()
  expect(toggle.element.checked).toBe(false)
  await toggle.setValue(true)
  await flushPromises()
  const applied = requestSetting.mock.calls.filter(([action]) => action === 'apply_settings')
  expect(applied).toHaveLength(1)
  expect(applied[0][1].changes).toEqual([{ path, base: false, value: true }])
})
