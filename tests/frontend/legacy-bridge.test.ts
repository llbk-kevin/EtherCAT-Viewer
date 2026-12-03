import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import { beforeEach, expect, it, vi } from 'vitest'
import BridgePage from '../../viewer/frontend/src/pages/BridgePage.vue'
import type { WireRecord } from '../../viewer/frontend/src/types'

const mocks = vi.hoisted(() => ({ store: {} as WireRecord, notice: vi.fn(), command: vi.fn() }))
vi.mock('../../viewer/frontend/src/stores/viewer', () => ({ useViewerStore: () => mocks.store }))
vi.mock('../../viewer/frontend/src/stores/notifications', () => ({ useNotifications: () => ({ show: mocks.notice }) }))

beforeEach(() => {
  sessionStorage.clear()
  mocks.notice.mockClear()
  mocks.command.mockReset()
})

function setup(profile: 'legacy' | 'extended') {
  const card = { id: 'stable', bus_id: 'bus-a', name: '测试卡', enabled: true, profile, host: '127.0.0.1',
    port: 6000, allow: ['127.0.0.1/32'], ai: [null], ao: [], ao_writable: [], typed: ['t1', 'c2'],
    auto_reauthorize: false, ao_range: 'original', sampling: 'hold', send_ms: 50, backlog_ms: 2000,
    saved_range: 2, saved_divider: 65000, start_on_boot: false, authorize_on_boot: false }
  const config = { version: 1, fingerprint: 'fp', cards: [card] }
  const typed = [{ id: 't1', kind: 'temperature' }, { id: 'c1', kind: 'counter' }, { id: 'c2', kind: 'counter' }]
  mocks.store = reactive({ selectedBusId: 'bus-a', canManage: true, pending: 0, document: { buses: [] },
    state: { bus_id: 'bus-a', controller: true, ready: true, fingerprint: 'fp', channels: { ai: [], ao: [], typed },
      bridge: { active: true, config, cards: [{ id: card.id, listening: true, address: '127.0.0.1:6000', connections: 0 }] } },
    config: { bridge: config }, get: vi.fn().mockResolvedValue({ addresses: ['127.0.0.1'] }), command: mocks.command })
  return mount(BridgePage, { global: { stubs: { HelpTip: true, ParameterField: true } } })
}

it('桥接摘要只统计扩展卡已映射的类型化通道', () => {
  const extended = setup('extended')
  expect(extended.get('[role="tab"]').text()).toContain('1 计数 / 1 温度')
  extended.unmount()
  const legacy = setup('legacy')
  expect(legacy.get('[role="tab"]').text()).not.toContain('温度')
  legacy.unmount()
})

it('停止通知按通道去重，并区分清零回执和其他控制方', async () => {
  const wrapper = setup('legacy')
  const stop = wrapper.findAll('button').find(button => button.text() === '停止全部虚拟卡')!
  for (const [reply, terms] of [
    [{}, [/已停止监听|监听已停止/]],
    [{ card_stop: { zero_confirmed: [], unaffected: [{ channel_id: 'a', owner: 'web', target: 0.75 }] } }, [/1 路由其他控制方保持/]],
    [{ card_stops: [{ zero_confirmed: ['b'], unaffected: [{ channel_id: 'a' }] },
      { zero_confirmed: ['b'], unaffected: [{ channel_id: 'a' }] }] }, [/1 路零目标.*回执/, /1 路由其他控制方保持/]],
  ] as const) {
    mocks.notice.mockClear()
    mocks.command.mockResolvedValue(reply)
    await stop.trigger('click')
    await flushPromises()
    expect(mocks.command).toHaveBeenLastCalledWith('bridge_stop', {})
    expect(mocks.notice).toHaveBeenCalledTimes(1)
    for (const expression of terms) expect(mocks.notice.mock.calls[0][0]).toMatch(expression)
  }
  wrapper.unmount()
})
