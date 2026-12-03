import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { isReactive, watchEffect } from 'vue'
import { DraftRegistry } from '../../viewer/frontend/src/lib/drafts'
import { SampleBuffer } from '../../viewer/frontend/src/lib/samples'
import { ApiError, postCommand, StaleScopeError } from '../../viewer/frontend/src/lib/api'
import { useViewerStore } from '../../viewer/frontend/src/stores/viewer'
import type { BusStatus, PagePacket, Sample } from '../../viewer/frontend/src/types'

let revision = 0
const live = (id: string, epoch = 'native-1'): BusStatus => ({
  page_revision: ++revision,
  bus_id: id, run_id: 'run-' + id, connection_epoch: epoch, session: 1, config_revision: 1,
  controller: true, ready: true, connection: 'OP', output_owners: ['locked', 'web'],
})
const row = (seq: number, scope = live('a')): Sample => ({
  ...scope, seq, time_ns: seq * 1e6, ao: [0], ai: [seq], typed: [{ kind: 'counter', value: -2147483648 }],
})
const snapshot = (id: string) => ({ config: { id, revision: 1, hardware: { period_ms: 10 } },
  document: {}, path: '', selected_bus_id: id, buses: [{ id: 'a' }, { id: 'b' }] })
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status })
function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

describe('字段草稿与周期缓存', () => {
  it('后台校订、编辑冲突与慢回执保持新草稿，字段更新能触发组件订阅', () => {
    const registry = new DraftRegistry({ hardware: { mode: 1 } })
    const path = ['hardware', 'mode']
    let visible: unknown
    const stop = watchEffect(() => { visible = registry.entry(path).draft }, { flush: 'sync' })
    registry.edit(path, 2)
    expect(visible).toBe(2)
    registry.sync({ hardware: { mode: 3 } })
    expect(registry.entry(path)).toMatchObject({ saved: 3, base: 1, draft: 2, conflict: true })
    registry.rebase(path)
    const submitted = registry.request(path)
    registry.edit(path, 4)
    registry.accepted({ hardware: { mode: 2 } }, [submitted])
    expect(registry.entry(path)).toMatchObject({ saved: 2, base: 2, draft: 4, dirty: true, conflict: false })
    registry.discard(path)
    expect(visible).toBe(2)
    stop()
  })
  it('固定容量、时间窗与跨代清空，保留有效零、整型极值和实际序号跳变', () => {
    const ring = new SampleBuffer(3, 4e6)
    ring.append(live('a'), [row(1), row(2), row(2), row(1), row(4), row(6)], 20)
    expect(ring.rows().map(r => r.seq)).toEqual([2, 4, 6])
    expect(ring.latest?.typed?.[0].value).toBe(-2147483648)
    expect(ring.latest?.ao).toEqual([0])
    ring.append(live('a'), [row(12)], 24)
    expect(ring.rows().map(r => r.seq)).toEqual([12])
    ring.append(live('a', 'native-2'), [row(18)], 32)
    expect(ring.length).toBe(0)
    expect(ring.receivedAt).toBe(0)
  })
})

describe('HTTP 原命令回执', () => {
  afterEach(() => vi.unstubAllGlobals())
  const request = { id: 'original', action: 'wave', sequence: 1, args: { bus_id: 'a' } }
  it('丢失回报后只查询原 ID；待确认与部分执行都不宣告应用成功', async () => {
    for (const state of ['pending', 'partial', 'unknown', 'expired_or_unknown']) {
      const fetch = vi.fn().mockRejectedValueOnce(new TypeError('network')).mockResolvedValueOnce(json({ state }))
      vi.stubGlobal('fetch', fetch)
      await expect(postCommand(request, 'session')).rejects.toMatchObject({ outcome: state, commandId: 'original' })
      expect(fetch).toHaveBeenCalledTimes(2)
      expect(fetch.mock.calls[1][0]).toBe('/api/commands/original?bus_id=a')
      expect(fetch.mock.calls[1][1].method).toBeUndefined()
    }
  })
  it('区分晚到原生回执、后端字段冲突与不匹配的命令 ID', async () => {
    const late = { id: 'native-request', ok: true, outcome: 'completed' }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(json({}, 504)).mockResolvedValueOnce(
      json({ state: 'complete', late: true, response: late })))
    await expect(postCommand(request, 'session')).resolves.toMatchObject({ id: 'original', receipt: late })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(json({ detail: { message: '字段冲突', paths: [['mode']] } }, 409)))
    await expect(postCommand(request, 'session')).rejects.toMatchObject({ status: 409, paths: [['mode']] })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(json({ id: 'other', ok: true })))
    await expect(postCommand(request, 'session')).rejects.toBeInstanceOf(ApiError)
  })
})

class TestSocket {
  static OPEN = 1
  static current: TestSocket
  readyState = 1
  onmessage?: (event: { data: string }) => void
  onclose?: () => void
  constructor() { TestSocket.current = this }
  send() {}
  close() { this.readyState = 3; this.onclose?.() }
  packet(data: PagePacket) { this.onmessage?.({ data: JSON.stringify(data) }) }
}
describe('多总线管理会话', () => {
  let store: ReturnType<typeof useViewerStore>
  let fetcher: ReturnType<typeof vi.fn>
  beforeEach(async () => {
    setActivePinia(createPinia())
    sessionStorage.clear()
    vi.stubGlobal('WebSocket', TestSocket)
    fetcher = vi.fn(async (path: string) => {
      const url = new URL(path, location.origin), id = url.searchParams.get('bus_id') || 'a'
      return json(url.pathname === '/api/config' ? snapshot(id) : live(id))
    })
    vi.stubGlobal('fetch', fetcher)
    store = useViewerStore()
    store.start()
    TestSocket.current.packet({ kind: 'hello', token: 'session', bus_id: 'a', status: live('a'), samples: [row(1)] })
    await store.loadConfig()
  })
  afterEach(() => { store.stop(); vi.unstubAllGlobals() })
  it('管理权与逐通道授权分开，表单与真实样本按总线隔离', async () => {
    expect(store.hasManagement).toBe(true)
    expect(store.canOutput(0)).toBe(false)
    expect(store.canOutput(1)).toBe(true)
    expect(isReactive(store.samples.latest)).toBe(false)
    store.drafts.edit(['hardware', 'period_ms'], 5)
    const delayedRead = deferred<Response>()
    fetcher.mockReturnValueOnce(delayedRead.promise)
    const oldResult = store.get('/api/events')
    await store.switchBus('b')
    delayedRead.resolve(json({ events: ['a'] }))
    await expect(oldResult).rejects.toBeInstanceOf(StaleScopeError)
    expect(store.drafts.dirty).toBe(false)
    expect(store.lastSample).toBeNull()
    await store.switchBus('a')
    expect(store.drafts.entry(['hardware', 'period_ms']).draft).toBe(5)
    expect(store.lastSample?.seq).toBe(1)
  })
  it('全局清零可越过未完成写入，旧回执不覆盖权限及状态', async () => {
    const normal = deferred<Response>()
    const queuedBeforeZero = live('a')
    let oldId = ''
    fetcher.mockImplementationOnce((_url, options: RequestInit) => {
      oldId = JSON.parse(String(options.body)).id
      return normal.promise
    }).mockImplementationOnce((_url, options: RequestInit) => json({ id: JSON.parse(String(options.body)).id,
      ok: true, result: { ...live('a'), output_owners: ['locked', 'locked'] }, bus_results: [{ ok: true, bus_id: 'a' }] }))
    const old = store.command('wave', { channel_id: 'ao2' })
    await store.command('zero')
    normal.resolve(json({ id: oldId, ok: true, result: live('a') }))
    await expect(old).rejects.toBeInstanceOf(StaleScopeError)
    TestSocket.current.packet({ status: queuedBeforeZero })
    expect(store.canOutput(1)).toBe(false)
    expect(store.pending).toBe(0)
  })
  it('确认关联方案期间连接代次变化会停止写入', async () => {
    const confirm = deferred<boolean>()
    const opened = deferred<void>()
    store.drafts.edit(['hardware', 'period_ms'], 5)
    fetcher.mockImplementationOnce((_url, options: RequestInit) => {
      const req = JSON.parse(String(options.body))
      return json({ id: req.id, ok: true, plan: { changes: req.args.changes, mode: 'reconnect' } })
    })
    const saving = store.applyFields([['hardware', 'period_ms']], () => { opened.resolve(); return confirm.promise })
    await opened.promise
    TestSocket.current.packet({ status: live('a', 'native-2'), samples: [row(2)] })
    confirm.resolve(true)
    await expect(saving).rejects.toBeInstanceOf(StaleScopeError)
    expect(fetcher.mock.calls.filter(call => String(call[0]) === '/api/commands')).toHaveLength(1)
    expect(store.samples.length).toBe(0)
    expect(store.drafts.entry(['hardware', 'period_ms']).dirty).toBe(true)
  })
  it('完整状态回填保留随后增量的权限，跨代回填不会重新授权', async () => {
    const read = deferred<Response>()
    fetcher.mockReturnValueOnce(read.promise)
    const status = live('a', 'fragment-1')
    TestSocket.current.packet({ status, status_complete: false, status_url: '/api/status?connection_epoch=fragment-1' })
    expect(store.canManage).toBe(false)
    const earlierFull = { ...status, page_revision: ++revision, topology: { stations: ['observed'] } }
    TestSocket.current.packet({ status: { ...status, page_revision: ++revision, output_owners: ['locked', 'locked'] }, status_complete: false,
      status_incremental: true, status_url: '/api/status?connection_epoch=fragment-1' })
    read.resolve(json(earlierFull))
    await vi.waitFor(() => expect(store.canManage).toBe(true))
    expect(store.canOutput(1)).toBe(false)
    expect(store.state.topology.stations).toEqual(['observed'])

    const stale = deferred<Response>()
    fetcher.mockReturnValueOnce(stale.promise)
    TestSocket.current.packet({ status: live('a', 'fragment-2'), status_complete: false, status_url: '/api/status' })
    TestSocket.current.packet({ status: { ...live('a', 'new'), controller: false, connection: 'DISCONNECTED' } })
    stale.resolve(json({ ...live('a', 'fragment-2'), ready: true, output_owners: ['web', 'web'] }))
    await Promise.resolve()
    expect(store.state.connection_epoch).toBe('new')
    expect(store.hasManagement).toBe(false)
    expect(store.canOutput(0)).toBe(false)
  })
  it('完整 GET 中更新的故障、保护锁定及管理身份不会被旧 WebSocket 状态覆盖', async () => {
    const read = deferred<Response>()
    fetcher.mockReturnValueOnce(read.promise)
    const old = live('a', 'same-scope')
    TestSocket.current.packet({ status: old, status_complete: false, status_url: '/api/status' })
    const queued = { ...old, page_revision: ++revision, controller: true }
    read.resolve(json({ ...old, page_revision: ++revision, connection: 'FAULT', ready: false,
      output_owners: ['locked', 'locked'], controller: false, topology: { stations: ['new'] } }))
    await vi.waitFor(() => expect(store.state.connection).toBe('FAULT'))
    TestSocket.current.packet({ status: queued, status_incremental: true, status_complete: false })
    expect(store.state.ready).toBe(false)
    expect(store.hasManagement).toBe(false)
    expect(store.state.output_owners).toEqual(['locked', 'locked'])
  })
  it('按全局服务观测顺序更新跨总线管理权，缺失版本的状态不能授权输出', () => {
    const older = live('b')
    TestSocket.current.packet({ status: { ...live('a'), controller: false } })
    TestSocket.current.packet({ status: older })
    expect(store.hasManagement).toBe(false)
    TestSocket.current.packet({ status: { ...live('a'), page_revision: undefined } })
    expect(store.canOutput(1)).toBe(false)
    expect(store.state.status_pending).toBe(true)
  })
  it('旧命令可归还真实回执，页面采用较新观测的失联状态', async () => {
    const issued = deferred<Response>()
    const earlier = live('a')
    let id = ''
    fetcher.mockImplementationOnce((_url, options: RequestInit) => {
      expect(JSON.parse(String(options.body)).id).toBe(id)
      return issued.promise
    })
    const request = store.requestSetting('set_output', { channel_id: 'ao2', voltage: .5 }, original => { id = original })
    TestSocket.current.packet({ status: { ...live('a'), connection: 'STALE', ready: false } })
    issued.resolve(json({ id, ok: true, result: earlier }))
    await expect(request).resolves.toMatchObject({ id, ok: true, result: { connection: 'OP' } })
    expect(store.state.connection).toBe('STALE')
    expect(store.canOutput(1)).toBe(false)
    await store.commandResult(id, 'b')
    expect(fetcher.mock.calls.at(-1)?.[0]).toBe('/api/commands/' + id + '?bus_id=b')
  })
  it('全局清零跨越所选总线，滞留状态及保护回执未知时都不能重新启用输出', async () => {
    const deferredZero = deferred<Response>()
    let id = ''
    fetcher.mockImplementationOnce((_url, options: RequestInit) => {
      id = JSON.parse(String(options.body)).id
      return deferredZero.promise
    })
    const done = expect(store.command('zero')).rejects.toBeInstanceOf(StaleScopeError)
    await store.switchBus('b')
    const waitingBus = live('b')
    deferredZero.resolve(json({ id, ok: true, result: { ...live('a'), manual_lock: true } }))
    await done
    TestSocket.current.packet({ status: waitingBus })
    expect(store.canOutput(1)).toBe(false)
    TestSocket.current.packet({ status: { ...live('b'), manual_lock: true, output_confirmation: { state: 'unknown' } } })
    expect(store.canManage).toBe(true)
    expect(store.canOutput(1)).toBe(false)
    TestSocket.current.packet({ status: { ...live('b'), manual_lock: false } })
    expect(store.canOutput(1)).toBe(true)
  })
})
