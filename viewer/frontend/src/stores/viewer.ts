import { computed, markRaw, ref, shallowRef } from 'vue'
import { defineStore } from 'pinia'
import type { BusStatus, BusSummary, ChangeRequest, CommandResponse, ConfigEnvelope, FieldPath,
  PagePacket, Sample, SampleAvailability, SettingPlan, WireRecord } from '../types'
import { ApiError, postCommand, queryCommand, readJson, readSession, StaleScopeError, writeSession } from '../lib/api'
import { DraftRegistry, type SaveStatus } from '../lib/drafts'
import { SampleBuffer, sameConnection } from '../lib/samples'
import { PageObservations, pageRevision } from '../lib/observations'

interface BusView {
  state: BusStatus
  config?: ConfigEnvelope
  configTask?: Promise<ConfigEnvelope>
  drafts: DraftRegistry
  samples: SampleBuffer
  scopeVersion: number
  observations: PageObservations
  details?: { url: string; request?: AbortController; retryAt: number }
  nextConfigRead: number
}
function createBusView(): BusView {
  return { state: {}, drafts: markRaw(new DraftRegistry()), samples: markRaw(new SampleBuffer()),
    scopeVersion: 0, observations: new PageObservations(), nextConfigRead: 0 }
}
export const useViewerStore = defineStore('viewer', () => {
  const views = new Map<string, BusView>()
  const view = (id = selectedBusId.value): BusView => {
    let found = views.get(id)
    if (!found) { found = createBusView(); views.set(id, found) }
    return found
  }
  const selectedBusId = ref(readSession('viewer-bus'))
  const state = shallowRef<BusStatus>({})
  const buses = shallowRef<BusSummary[]>([])
  const envelope = shallowRef<ConfigEnvelope>()
  const config = computed(() => envelope.value?.config ?? null)
  const capabilities = computed(() => envelope.value?.capabilities ?? [])
  const moduleCatalog = computed(() => envelope.value?.module_catalog ?? {})
  const documentConfig = computed(() => envelope.value?.document ?? null)
  const configPath = computed(() => envelope.value?.path ?? '')
  const login = computed(() => envelope.value?.login ?? null)
  const configError = computed(() => envelope.value?.error || state.value.config_error || '')
  const drafts = computed(() => view(selectedBusId.value).drafts)
  const samples = computed(() => view(selectedBusId.value).samples)
  const sampleVersion = ref(0)
  const lastSample = shallowRef<Sample | null>(null)
  const sampleAvailability = ref<SampleAvailability>('waiting')
  const transport = ref<'connecting' | 'online' | 'offline'>('offline')
  const switchingBus = ref(false)
  const controller = ref(false)
  const pending = ref(0)
  const lastError = ref('')
  const hasManagement = computed(() => transport.value === 'online' && controller.value)
  const canManage = computed(() => hasManagement.value && !switchingBus.value && !!state.value.bus_id &&
    !!state.value.run_id && state.value.connection_epoch != null &&
    (!buses.value.length || buses.value.some(bus => bus.id === selectedBusId.value)) && !state.value.status_pending)
  const canOutput = (index: number) => canManage.value && state.value.connection === 'OP' && state.value.ready === true &&
    !state.value.manual_lock && !state.value.zero_interlock_pending && !state.value.protection_error &&
    state.value.output_owners?.[index] === 'web' && !pending.value && sampleAvailability.value !== 'stale'

  let active = false, selection = 0, session = 0, authority = 0, protection = 0
  let controllerRevision = 0, listRevision = 0, zeroRevision = 0
  let sequence = Number(readSession('viewer-command-sequence')) || 0
  let token = '', socket: WebSocket | undefined, lastFrame = 0
  let heartbeat: ReturnType<typeof setInterval> | undefined, reconnect: ReturnType<typeof setTimeout> | undefined
  let displayTimer: ReturnType<typeof setTimeout> | undefined

  function observeController(value: boolean | undefined) {
    if (value !== undefined && controller.value !== value) { controller.value = value; authority++ }
  }
  function display() {
    const bus = view()
    state.value = bus.state
    lastSample.value = bus.samples.latest ?? null
    sampleVersion.value = bus.samples.version
    if (switchingBus.value || !bus.state.connection || bus.state.connection === 'CONNECTING') sampleAvailability.value = 'waiting'
    else if (transport.value !== 'online') sampleAvailability.value = 'offline'
    else if (bus.state.connection === 'STALE') sampleAvailability.value = 'stale'
    else if (bus.state.connection !== 'OP') sampleAvailability.value = 'offline'
    else if (bus.state.health === 'TOLERATING') sampleAvailability.value = 'stale'
    else if (!bus.samples.latest) sampleAvailability.value = 'waiting'
    else sampleAvailability.value = performance.now() - bus.samples.receivedAt > 3000 ? 'stale' : 'live'
  }
  function queueDisplay() {
    if (displayTimer === undefined) displayTimer = setTimeout(() => { displayTimer = undefined; display() }, 50)
  }
  function select(id: string) {
    view().details?.request?.abort()
    view().configTask = undefined
    selectedBusId.value = id
    writeSession('viewer-bus', id)
    selection++
    envelope.value = view(id).config
    display()
  }
  function captureScope() {
    const id = selectedBusId.value, bus = view(id), initialSelection = selection, initialSession = session
    const initialScope = bus.scopeVersion, initialAuthority = authority, initialProtection = protection
    function assertView() {
      if (selection !== initialSelection || session !== initialSession || view(id) !== bus) throw new StaleScopeError()
    }
    function assertRead() {
      assertView()
      if (bus.scopeVersion !== initialScope) throw new StaleScopeError()
    }
    function assertAuthority() {
      assertView()
      if (authority !== initialAuthority || protection !== initialProtection) throw new StaleScopeError()
    }
    function assert() { assertRead(); assertAuthority() }
    return { id, assertView, assertRead, assertAuthority, assert }
  }
  async function get<T = WireRecord>(url: string) {
    const scope = captureScope()
    const data = await readJson<T>(url, scope.id, token)
    scope.assertRead()
    return data
  }
  function acceptBuses(list: BusSummary[] | undefined) {
    if (!list) return
    buses.value = list
    const current = new Set(list.map(bus => bus.id))
    for (const [id, bus] of views) if (id && id !== selectedBusId.value && !current.has(id)) {
      bus.details?.request?.abort()
      views.delete(id)
    }
  }
  function acceptConfig(bus: BusView, data: ConfigEnvelope, changes?: ChangeRequest[]) {
    if (bus.config && data.config.revision < bus.config.config.revision) {
      if (changes) {
        bus.drafts.accepted(data.config, changes)
        bus.drafts.sync(bus.config.config)
      }
      return
    }
    if (changes) bus.drafts.accepted(data.config, changes)
    else bus.drafts.sync(data.config)
    bus.config = data
    if (bus === view()) envelope.value = data
  }
  function loadConfig(): Promise<ConfigEnvelope> {
    const scope = captureScope(), bus = view()
    if (bus.configTask) return bus.configTask
    const request = (async () => {
      const data = await readJson<ConfigEnvelope>('/api/config', scope.id, token)
      scope.assertView()
      const id = data.selected_bus_id || data.config.id
      if (scope.id && id !== scope.id) throw new StaleScopeError()
      if (!scope.id) select(id)
      if (!listRevision) acceptBuses(data.buses)
      acceptConfig(view(id), data)
      return data
    })()
    bus.configTask = request
    void request.finally(() => { if (bus.configTask === request) bus.configTask = undefined }).catch(() => {})
    return request
  }
  function autoConfig(bus: BusView) {
    if (bus.configTask || bus.nextConfigRead > performance.now()) return
    if (bus.config && (bus.state.config_revision ?? 0) <= bus.config.config.revision) return
    bus.nextConfigRead = performance.now() + 1000
    void loadConfig().catch(report)
  }
  function report(error: unknown) {
    if (!(error instanceof StaleScopeError)) lastError.value = error instanceof Error ? error.message : String(error)
  }
  function hydrate(bus: BusView) {
    const entry = bus.details
    if (!entry || !token || entry.request || entry.retryAt > performance.now()) return
    const scope = captureScope(), request = new AbortController()
    entry.request = request
    void (async () => {
      try {
        const full = await readJson<BusStatus>(entry.url, scope.id, token, request.signal)
        scope.assertRead()
        if (entry !== bus.details || !sameConnection(bus.state, full) || bus.state.config_revision !== full.config_revision) return
        acceptPacket({ bus_id: scope.id, status: full }, true)
      } catch (error) { if (!request.signal.aborted && bus.details === entry) report(error) }
      finally { entry.retryAt = performance.now() + 3000; entry.request = undefined }
    })()
  }
  function acceptPacket(packet: PagePacket, filling = false) {
    const id = packet.bus_id || packet.status?.bus_id || selectedBusId.value || buses.value[0]?.id
    if (!id) return
    if ((packet.kind === 'hello' || !selectedBusId.value) && selectedBusId.value !== id) select(id)
    const bus = view(id)
    const incoming = packet.status
    let listed: BusSummary[] | undefined
    if (incoming) {
      const previous = bus.state
      const fresh: BusStatus = { ...incoming, bus_id: id }
      if (packet.viewer_drops != null) fresh.viewer_drops = packet.viewer_drops
      const revision = pageRevision(fresh)
      const complete = packet.status_complete !== false && !packet.status_incremental
      if (!revision) {
        bus.state = { ...previous, status_pending: true }
        lastError.value = '页面状态缺少有效观测版本，请刷新并核对服务与页面版本'
      }
      const next = revision >= zeroRevision ? bus.observations.merge(previous, fresh, complete) : undefined
      if (next) {
        const same = sameConnection(previous, next)
        if (!same) { bus.scopeVersion++; bus.samples.setScope(next) }
        const scopeChanged = !same || previous.config_revision !== next.config_revision
        if (scopeChanged || !filling && (complete || bus.details?.url !== packet.status_url)) {
          bus.details?.request?.abort()
          bus.details = undefined
        }
        bus.state = next
        if (!complete && packet.status_url && (!packet.status_incremental || next.status_pending) && !bus.details)
          bus.details = { url: packet.status_url, retryAt: 0 }
        if (revision > controllerRevision && typeof fresh.controller === 'boolean') {
          controllerRevision = revision
          observeController(fresh.controller)
        }
        if (revision > listRevision && (packet.buses || fresh.buses)) {
          listRevision = revision
          listed = packet.buses ?? fresh.buses
          acceptBuses(listed)
        }
      }
    }
    if (packet.samples?.length && bus.state.bus_id) bus.samples.append(bus.state, packet.samples, performance.now())
    if (id === selectedBusId.value) {
      if (incoming && (!sameConnection(state.value, bus.state) || state.value.ready !== bus.state.ready ||
          state.value.manual_lock !== bus.state.manual_lock ||
          state.value.status_pending !== bus.state.status_pending || state.value.connection !== bus.state.connection ||
          state.value.output_owners?.join() !== bus.state.output_owners?.join())) display()
      else queueDisplay()
      hydrate(bus)
      autoConfig(bus)
    }
    if (listed?.length && !switchingBus.value && !pending.value && !listed.some(item => item.id === selectedBusId.value))
      void switchBus(listed[0].id).catch(report)
  }
  async function switchBus(id: string) {
    if (!id || (id === selectedBusId.value && !switchingBus.value && state.value.bus_id && config.value)) return
    switchingBus.value = true
    select(id)
    const scope = captureScope(), bus = view(), change = selection
    bus.state = { ...bus.state, status_pending: true }
    try {
      const [snapshot] = await Promise.all([readJson<BusStatus>('/api/status', id, token), loadConfig()])
      scope.assertView()
      if (snapshot.bus_id !== id) throw new StaleScopeError()
      acceptPacket({ bus_id: id, status: snapshot })
    } finally {
      if (selection === change && selectedBusId.value === id && view() === bus) {
        switchingBus.value = false
        display()
        hydrate(bus)
      }
    }
  }
  function open() {
    if (!active) return
    transport.value = 'connecting'
    const params = new URLSearchParams({ resume: readSession('viewer-session'), bus_id: selectedBusId.value })
    const ws = socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws?' + params)
    lastFrame = performance.now()
    ws.onmessage = event => {
      if (ws !== socket) return
      try {
        const packet: PagePacket = JSON.parse(event.data)
        lastFrame = performance.now()
        if (packet.kind === 'hello' && packet.token) {
          token = packet.token
          writeSession('viewer-session', token)
          transport.value = 'online'
        }
        if (token) acceptPacket(packet)
      } catch (error) { report(error) }
    }
    ws.onclose = () => {
      if (ws !== socket) return
      socket = undefined
      invalidateSession()
      if (active) reconnect = setTimeout(open, 1000)
    }
  }
  function invalidateSession() {
    session++
    controllerRevision = listRevision = zeroRevision = 0
    token = ''
    transport.value = 'offline'
    observeController(false)
    for (const bus of views.values()) {
      bus.details?.request?.abort()
      bus.details = undefined
      bus.observations = new PageObservations()
      bus.configTask = undefined
      bus.nextConfigRead = 0
      // Require a current-session snapshot before accepting writes on any bus.
      bus.state = { ...bus.state, status_pending: true, controller: false }
    }
    display()
  }
  function pagehide() {
    if (socket?.readyState === WebSocket.OPEN) socket.send('pagehide')
  }
  function start() {
    if (active) return
    active = true
    window.addEventListener('pagehide', pagehide)
    open()
    heartbeat = setInterval(() => {
      if (socket?.readyState === WebSocket.OPEN) {
        if (performance.now() - lastFrame > 3000) socket.close()
        else socket.send('heartbeat')
      }
      display()
    }, 500)
  }
  function stop() {
    active = false
    pagehide()
    window.removeEventListener('pagehide', pagehide)
    clearTimeout(reconnect); clearInterval(heartbeat); clearTimeout(displayTimer)
    displayTimer = undefined
    const old = socket
    socket = undefined
    old?.close()
    invalidateSession()
  }

  async function requestSetting(action: string, args: WireRecord = {}, onSubmit?: (id: string) => void): Promise<CommandResponse> {
    const urgent = action === 'zero', claiming = action === 'claim', bus = view()
    if (!token || transport.value !== 'online' || !claiming && !hasManagement.value)
      throw Error('本页为只读，请先切换管理到本页')
    if (!urgent && !claiming && (!canManage.value || bus.state.status_pending)) throw Error('正在加载总线状态，请稍后再试')
    if (urgent) protection++
    const scope = captureScope()
    const submittedAuthority = authority, submittedProtection = protection, submittedSession = session
    const id = crypto.randomUUID(), sequenceNumber = ++sequence
    const targetBus = urgent && buses.value.length && !buses.value.some(item => item.id === scope.id) ? buses.value[0].id : scope.id
    writeSession('viewer-command-sequence', String(sequenceNumber))
    const background = ['check_update','download_update','show_update'].includes(action)
    if (!background) pending.value++
    try {
      onSubmit?.(id)
      const response = await postCommand({ id, sequence: sequenceNumber, action,
        args: { ...args, bus_id: targetBus, connection_epoch: view(targetBus).state.connection_epoch } }, token)
      const result = response.result
      // Global zero affects every bus in this service session, including buses
      // that no longer own the active view when its receipt arrives.
      if (urgent && submittedSession === session && pageRevision(result) > zeroRevision) {
        zeroRevision = pageRevision(result)
        for (const other of views.values()) {
          if (other.observations.latest >= zeroRevision) continue
          other.details?.request?.abort()
          other.details = undefined
          other.observations = new PageObservations()
          other.state = { ...other.state, status_pending: true, output_owners: undefined, output_confirmation: undefined }
        }
        if (result?.bus_id) acceptPacket({ bus_id: result.bus_id, status: result })
        display()
      }
      // A deliberate connect/disconnect or parameter reconnect may itself change scope.
      // Permit its matching terminal receipt, without publishing an older snapshot.
      const importedDocument = action === 'config_save' && response.selected_bus_id &&
        result?.bus_id === response.selected_bus_id
      const expectedTransition = importedDocument || ['connect', 'disconnect', 'confirm_topology', 'scan', 'apply_settings', 'config_save'].includes(action) &&
        result && sameConnection(result, bus.state)
      if (urgent || claiming) scope.assertView()
      else if (expectedTransition) scope.assertAuthority()
      else scope.assert()
      const currentReceipt = submittedAuthority === authority && submittedProtection === protection
      if (!urgent && result?.bus_id === scope.id && currentReceipt)
        acceptPacket({ bus_id: scope.id, status: result })
      if (action === 'apply_settings' && response.config?.id === scope.id && bus.config)
        acceptConfig(bus, { ...bus.config, config: response.config }, args.changes)
      return response
    } catch (error) {
      if (urgent || claiming) scope.assertView()
      else scope.assertAuthority()
      throw error
    } finally { if (!background) pending.value-- }
  }
  async function command(action: string, args: WireRecord = {}) {
    if (pending.value && !['zero','stop_wave','lock_channel','disconnect'].includes(action)) throw Error('请等待前一条命令完成')
    return requestSetting(action, args)
  }
  const claim = () => command('claim', { takeover: true })
  async function commandResult(id: string, busId = selectedBusId.value) {
    const scope = captureScope()
    const data = await queryCommand(id, busId, token)
    scope.assertView()
    return data
  }
  async function applyFields(paths: readonly FieldPath[], confirm?: (plan: SettingPlan) => boolean | Promise<boolean>) {
    const scope = captureScope(), registry = view().drafts
    const rows = paths.map(path => registry.entry(path))
    const serials = rows.map(row => row.serial)
    const changes = paths.map(path => registry.request(path))
    function mark(status: SaveStatus, error = '', commandId?: string) {
      rows.forEach((row, i) => {
        if (row.serial === serials[i]) { row.status = status; row.error = error; row.commandId = commandId }
      })
    }
    function ensureCurrent() {
      scope.assert()
      if (rows.some((row, i) => row.serial !== serials[i] || row.conflict)) throw Error('字段已修改，请重新查看应用方案')
    }
    try {
      ensureCurrent()
      mark('checking')
      const { plan } = await requestSetting('preview_settings', { changes }) as CommandResponse & { plan: SettingPlan }
      ensureCurrent()
      if (plan.mode === 'reconnect' || plan.changes.some(item => item.related)) {
        if (!confirm) throw Error('请先确认关联调整及重连影响')
        if (!await confirm(plan)) { mark('idle'); return null }
        ensureCurrent()
      }
      mark('saving')
      return await requestSetting('apply_settings', { changes, approved: plan.changes,
        review: { mode: plan.mode, impacts: plan.impacts } })
    } catch (error) {
      mark(error instanceof ApiError && ['pending', 'unknown', 'expired_or_unknown', 'partial'].includes(error.outcome ?? '') ? 'unknown' : 'error',
        error instanceof Error ? error.message : String(error), error instanceof ApiError ? error.commandId : undefined)
      throw error
    }
  }
  return { state, config, document: documentConfig, capabilities, moduleCatalog, configPath, login, buses, selectedBusId,
    drafts, samples, sampleVersion, lastSample, sampleAvailability, transport, switchingBus, pending, lastError, configError,
    hasManagement, canManage, canOutput, get, captureScope, loadConfig, switchBus, start, stop, command, claim,
    requestSetting, commandResult, applyFields }
})
