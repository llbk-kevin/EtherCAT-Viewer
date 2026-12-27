<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useViewerStore } from '../stores/viewer'
import { useNotifications } from '../stores/notifications'
import type { Channel, Sample, WireRecord } from '../types'
import { channelDisplayName, channelOrigin, channelStatus, typedMeasurements, unitDisplay, encoderSignalHelp } from '../lib/presentation'
import { downsample, type PlotData } from '../lib/plot'
import { acknowledgedVoltage, latestOutput, latestSafety, receiptState, voltageText } from '../lib/output'
import TimePlot from '../components/TimePlot.vue'
import HelpTip from '../components/HelpTip.vue'
import RecordingControls from '../components/RecordingControls.vue'
import { conversion, engineeringValue, physicalVoltage, targetPreview } from '../lib/physicalTarget'

const props = withDefaults(defineProps<{ active?: boolean }>(), { active: true })
const store = useViewerStore(), notices = useNotifications()
const catalog = computed(() => store.state.channels || store.config?.topology.channels || { ai: [], ao: [], typed: [] })
const profiles = computed(() => store.config && store.config.revision >= (store.state.config_revision || 0) ? store.config.channels : store.state.channel_profiles || store.config?.channels || {})
const allChannels = computed(() => [...catalog.value.ao.map((c, i) => ({ ...c, kind: 'ao', index: i })), ...catalog.value.ai.map((c, i) => ({ ...c, kind: 'ai', index: i })), ...catalog.value.typed.map((c, i) => ({ ...c, index: i }))])
const filters = reactive<Record<string, string>>({})
const filter = computed({ get: () => filters[store.selectedBusId] || '', set: value => { filters[store.selectedBusId] = value } })
const modules = computed(() => [...new Map(allChannels.value.map(c => [c.module_id, c.label?.split(/\s*[/／]\s*/).slice(0, -1).join(' / ') || c.module_id])).entries()])
const channels = computed(() => allChannels.value.filter(c => !filter.value || c.module_id === filter.value))
const busName = computed(() => store.buses.find(b => b.id === store.selectedBusId)?.name || '当前总线')
const staleFilter = computed(() => !!filter.value && !modules.value.some(([id]) => id === filter.value))
const available = computed(() => channels.value.filter(c => c.kind === 'ao' && store.state.output_owners?.[c.index] === 'locked'))
const canGrant = computed(() => store.canManage && store.state.ready && store.state.authorization_available !== false &&
  !store.state.zero_interlock_pending && !store.state.protection_error && !store.pending && !staleFilter.value)
const mayStop = (index: number) => store.canManage && store.state.output_owners?.[index] === 'web'
const batch = ref<HTMLDialogElement>()
const scopePreview = ref('')
const grantList = computed(() => available.value.map(c => channelOrigin(c, busName.value)))
const grantKey = computed(() => JSON.stringify([store.selectedBusId, store.state.connection_epoch, filter.value, ...available.value.map(c=>c.id)]))
function grant(confirm = false) {
  if (!canGrant.value || !available.value.length) return
  if (!filter.value && !confirm) {
    scopePreview.value = grantKey.value
    batch.value?.showModal()
    return
  }
  if (confirm && grantKey.value !== scopePreview.value) return
  batch.value?.close()
  void command('arm', { channel_ids: available.value.map(c => c.id) })
}
function accessibleName(c: Channel) {
  const label = channelDisplayName(c)
  return catalog.value.ao.filter(row => row.channel === c.channel).length > 1
    ? channelOrigin(c, busName.value) : label
}
const plots = shallowRef<Record<string, PlotData>>({})
const pairs = reactive<Record<string,{output:string;input:string}>>({})
const pair = computed(() => pairs[JSON.stringify([store.selectedBusId,store.state.fingerprint])] ||= {output:'',input:''})
const comparison = computed(() => {
  const out = allChannels.value.find(c=>c.kind==='ao' && c.id===pair.value.output)
  const input = allChannels.value.find(c=>c.kind==='ai' && c.id===pair.value.input)
  return out && input ? {out,input} : null
})
const windows = reactive<Record<string, { from: number; to: number; width: number; follow: boolean }>>({})
const view = computed(() => windows[store.selectedBusId] ||= { from: 0, to: 30, width: 30, follow: true })
const range = computed<[number, number]>(() => [view.value.from, view.value.to])
const origins = new Map<string, { epoch: unknown; run: unknown; session: unknown; ns: number }>()
const output = computed(() => latestOutput(store.state, store.lastSample))
const safety = computed(() => latestSafety(store.state, store.lastSample))
type GeneratorDraft = { shape: string; voltage: number; frequency: number; unit: string; dirty: boolean;
  busy: boolean; error: string; notice: string; context?: string }
const drafts = reactive<Record<string, GeneratorDraft>>({})
function draft(c: Channel): GeneratorDraft {
  return drafts[JSON.stringify([store.selectedBusId,c.id])] ||= {
    shape: 'dc', voltage: 0, frequency: .2, unit: 'voltage', dirty: false, busy: false, error: '', notice: ''
  }
}
function context(c: Channel) {
  return JSON.stringify([store.state.run_id, store.state.connection_epoch, store.state.session, c.id, conversion(profiles.value[c.id])])
}
function needsReview(c: Channel) {
  const d = draft(c)
  return d.dirty && d.context !== context(c)
}
function edit(c: Channel) {
  Object.assign(draft(c), { dirty: true, context: context(c), error: '', notice: '' })
}
function changeUnit(c: Channel, event: Event) {
  const d = draft(c), next = (event.target as HTMLSelectElement).value
  if (next === d.unit) return
  const map = profiles.value[c.id]?.engineering
  const voltage = needsReview(c) ? NaN : physicalVoltage(d.voltage, d.unit, map)
  d.voltage = next === 'voltage' ? voltage : engineeringValue(voltage, map)
  d.unit = next
  edit(c)
  if (!Number.isFinite(d.voltage)) d.error = '无法使用当前映射换算，请重新输入目标'
}
function usesEngineering(c: Channel) { const d = draft(c); return d.shape === 'dc' && d.unit === 'engineering' }
function changeShape(c: Channel) {
  const d = draft(c)
  if (!needsReview(c)) edit(c)
  if (d.shape !== 'dc' && d.unit === 'engineering') {
    d.unit = 'voltage'; d.voltage = 0
    d.notice = '周期波形使用电压峰值，幅值已重置为 0 V，请核对后应用。'
  }
}
function owner(index: number) { const value = store.state.output_owners?.[index]; return value === 'web' ? '网页控制' : !value || value === 'locked' ? '锁定' : 'TCP · ' + (store.state.bridge?.cards?.find((c: WireRecord) => c.id === value)?.name || value) }
function sampleValue(sample: Sample | null, c: Channel & { index: number }) {
  if (!sample) return null
  if (c.kind === 'ao') { const value = acknowledgedVoltage(sample, c.index); return { value, valid: value !== null } }
  if (c.kind === 'ai') return { value: sample.ai?.[c.index], valid: sample.valid?.[c.index], flags: sample.flags?.[c.index] }
  return sample.typed?.find(value => (value.channel_id || value.id) === c.id) || null
}
function status(c: Channel & { index: number }) {
  if (c.kind === 'ao' && output.value?.state !== 'acknowledged') return { kind: 'unknown', label: '输出状态无法确认' }
  const value = sampleValue(store.lastSample, c)
  const current = c.kind !== 'ao' && c.kind !== 'ai' ? store.state.typed?.find((v: WireRecord) => (v.channel_id || v.id) === c.id) : null
  return channelStatus(current?.valid === false ? current : value, store.sampleAvailability)
}
function reading(c: Channel & { index: number }) {
  if (c.kind === 'ao') return store.sampleAvailability === 'live' && output.value?.state === 'acknowledged' ? voltageText(output.value.last_ack?.[c.index]) : '—'
  const value = sampleValue(store.lastSample, c)
  if (status(c).kind !== 'normal' || !Number.isFinite(value?.value)) return '—'
  return Number(value!.value).toFixed(c.kind === 'counter' ? 0 : c.kind === 'temperature' ? value?.resolution === .01 ? 2 : 1 : 3) + ' ' + unitDisplay(c.unit || 'V')
}
function engineering(c: Channel & { index: number }) {
  if (!profiles.value[c.id]?.engineering?.enabled || status(c).kind !== 'normal') return ''
  const mapping = profiles.value[c.id].engineering
  const voltage = output.value?.last_ack?.[c.index]
  const value = c.kind === 'ao' ? Number.isFinite(voltage) ? mapping.value1 + (voltage - mapping.voltage1) * (mapping.value2 - mapping.value1) / (mapping.voltage2 - mapping.voltage1) : null : store.lastSample?.engineering?.[c.index]
  return Number.isFinite(value) ? Number(value).toFixed(3) + ' ' + profiles.value[c.id].engineering.unit : ''
}
async function command(action: string, args: WireRecord = {}) { try { return await store.command(action, args) } catch (error) { notices.show(error, true) } }
async function apply(c: Channel & { index: number }, stop = false) {
  const d = draft(c), bus = store.selectedBusId, snapshot = { ...d }
  if (stop ? !mayStop(c.index) : !store.canOutput(c.index) || d.busy) return
  d.busy = true; d.error = ''
  try {
    if (!stop && (!Number.isFinite(d.voltage) || (d.shape !== 'dc' && !Number.isFinite(d.frequency)))) throw Error('请输入有效数值')
    if (!stop && usesEngineering(c) && !profiles.value[c.id]?.engineering?.enabled) throw Error('物理量映射已关闭，请切换为电压输入并核对目标值')
    if (!stop && d.shape !== 'dc' && d.unit !== 'voltage') throw Error('周期波形必须使用电压峰值，请重新选择波形并核对幅值')
    if (!stop && needsReview(c)) throw Error('连接、校准或映射已变化，请重新核对目标')
    const args: WireRecord = { channel_id: c.id }
    if (!stop && store.state.run_id) args.profile_review = conversion(profiles.value[c.id])
    let action = 'stop_wave'
    if (!stop && d.shape === 'dc') { action = 'set_output'; args[d.unit === 'engineering' ? 'engineering' : 'voltage'] = d.voltage }
    else if (!stop) { action = 'wave'; Object.assign(args, { shape: d.shape, peak: d.voltage, frequency: d.frequency }) }
    await store.command(action, args)
    if (bus === store.selectedBusId && d.shape === snapshot.shape && d.voltage === snapshot.voltage && d.frequency === snapshot.frequency && d.unit === snapshot.unit) {
      d.dirty = false
      d.notice = ''
      if (stop) Object.assign(d, { shape: 'dc', voltage: 0, unit: 'voltage' })
    }
  } catch (error) { d.error = error instanceof Error ? error.message : String(error) } finally { d.busy = false }
}
const limit = computed(() => Math.min(100, 250 / (store.state.period_ms || 10)))
function points(c: Channel) { return 1000 / (store.state.period_ms || 10) / draft(c).frequency }
function update() {
  if (!props.active || document.hidden) return
  const buffer = store.samples
  const first = buffer.at?.(0) ?? buffer.rows()[0]
  if (!first) { plots.value = {}; return }
  let origin = origins.get(store.selectedBusId)
  if (!origin || origin.epoch !== first.connection_epoch || origin.run !== first.run_id || origin.session !== first.session) {
    origin = { epoch: first.connection_epoch, run: first.run_id, session: first.session, ns: first.time_ns }
    origins.set(store.selectedBusId, origin)
    Object.assign(view.value, { from: 0, to: 30, width: 30, follow: true })
  }
  const latest = ((buffer.latest ?? buffer.rows().at(-1)!).time_ns - origin.ns) / 1e9
  if (view.value.follow) { view.value.to = Math.max(view.value.width, latest); view.value.from = view.value.to - view.value.width }
  else if (view.value.from < (first.time_ns - origin.ns) / 1e9) { view.value.from = (first.time_ns - origin.ns) / 1e9; view.value.to = view.value.from + view.value.width }
  const rows = buffer.window?.(origin.ns + view.value.from*1e9, origin.ns + view.value.to*1e9) ?? buffer.rows()
  const next: Record<string, PlotData> = {}
  const visible = comparison.value ? [...channels.value,comparison.value.out,comparison.value.input] : channels.value
  for (const c of visible) if (!next[c.id]) next[c.id] = downsample(rows, origin.ns, view.value.from, view.value.to, 600, row => {
    const value = sampleValue(row, c)
    return value?.valid === true && Number.isFinite(value.value) ? value.value : null
  })
  plots.value = next
}
function select(from: number, to: number) { const width = Math.max(.05, Math.min(120, to - from)); Object.assign(view.value, { from: Math.max(0, from), to: Math.max(0, from) + width, width, follow: false }); update() }
function zoom(factor: number) { const midpoint = (view.value.from + view.value.to) / 2, width = view.value.width * factor; select(midpoint - width / 2, midpoint + width / 2) }
function follow() { Object.assign(view.value, { width: 30, follow: true }); update() }
watch(() => [store.state, store.selectedBusId], () => {
  for (const [index, c] of catalog.value.ao.entries()) {
    const d = draft(c)
    if (d.dirty || d.busy) continue
    const wave = store.state.wave_tasks?.[index]
    if (wave && wave.shape !== 'table') {
      Object.assign(d, { shape: wave.shape, unit: 'voltage', voltage: wave.peak, frequency: wave.frequency })
    } else if (!wave) {
      d.shape = 'dc'
      const v = store.state.targets?.[index]
      if (Number.isFinite(v)) d.voltage = d.unit === 'voltage' ? v : engineeringValue(v,profiles.value[c.id]?.engineering)
    }
  }
})
watch(() => [store.sampleVersion, props.active, filter.value, store.selectedBusId,pair.value.output,pair.value.input], update)
onMounted(() => document.addEventListener('visibilitychange', update))
onBeforeUnmount(() => document.removeEventListener('visibilitychange', update))
</script>
<template>
  <section aria-label="实时波形与控制" class="control-page">
    <div class="toolbar panel">
      <label>查看模块 <select v-model="filter" aria-label="查看模块"><option value="">全部模块</option><option v-if="staleFilter" disabled :value="filter">原模块已移除，请重新选择</option><option v-for="[id, label] in modules" :key="id" :value="id">{{ label }}</option></select></label>
      <div class="toolbar-group"><el-button @click="zoom(.5)">− 时间窗</el-button><el-button @click="zoom(2)">+ 时间窗</el-button><el-button @click="follow">回到实时</el-button><span>{{ view.width.toFixed(1) }} s · {{ view.follow ? '实时' : '历史' }}</span></div>
      <el-button v-if="available.length" :disabled="!canGrant" @click="grant()">允许网页控制{{ filter ? '本模块' : '本总线' }}空闲 AO · {{ available.length }} 路</el-button>
      <RecordingControls @request="command"/>
      <dialog ref="batch" aria-label="核对整条总线授权">
        <h3>允许网页控制 {{ busName }} 的空闲 AO</h3>
        <ul><li v-for="channel in grantList" :key="channel">{{ channel }}</li></ul>
        <p v-if="grantKey !== scopePreview" role="alert">可用通道已变化，请关闭后重新核对。</p>
        <div class="toolbar-group"><el-button @click="batch?.close()">取消</el-button>
          <el-button type="primary" :disabled="grantKey !== scopePreview || !canGrant" @click="grant(true)">确认授权 {{ available.length }} 路</el-button></div>
      </dialog>
    </div>
    <p class="muted">AO 曲线展示获通信回执的目标值。端子电压请对照 AI 或万用表。<HelpTip text="滚轮按指针缩放，拖拽框选时间段，双击恢复跟随。查看历史期间仍缓存采样。失效、漏期或连接换代处留空。" /></p>
    <p v-if="staleFilter" class="warning">此前选择的模块已移除，批量授权已暂停。请重新选择模块。</p>
    <div v-else-if="!channels.length" class="empty-state">等待发现真实模块通道</div>
    <details v-if="catalog.ao.length && catalog.ai.length" class="panel feedback">
      <summary>手动对照 AO 目标与 AI 回读</summary>
      <p>按实际接线指定两路，沿用上方时间窗。仅叠加观察，不会改变通道授权或发送信号。</p>
      <div class="feedback-selectors">
        <label>AO 目标 · {{comparison ? reading(comparison.out) : '—'}}
          <select v-model="pair.output" aria-label="对照输出">
            <option value="">选择输出端子</option>
            <option v-for="channel in catalog.ao" :key="channel.id" :value="channel.id">{{channelOrigin(channel)}}</option>
          </select>
        </label>
        <label>AI 回读 · {{comparison ? reading(comparison.input) : '—'}}
          <select v-model="pair.input" aria-label="对照采集">
            <option value="">选择采集端子</option>
            <option v-for="channel in catalog.ai" :key="channel.id" :value="channel.id">{{channelOrigin(channel)}}</option>
          </select>
        </label>
        <button type="button" @click="pair.input=pair.output=''">移除对照</button>
      </div>
      <TimePlot v-if="comparison" :data="plots[comparison.out.id] || [[],[]]" :compare="plots[comparison.input.id]||[[],[]]"
        :visible="active" unit="V" kind="voltage" :height="210" :step="true" :range="range" @range="select" @follow="follow"/>
    </details>
    <div class="channel-grid">
      <article v-for="c in channels" :key="store.selectedBusId + c.id" class="panel chart-card" :data-channel="c.id" :data-module="c.module_id">
        <div class="chart-head"><h3>{{ channelDisplayName(c, profiles) }}</h3><output>{{ reading(c) }}</output></div>
        <p class="channel-origin">{{ channelOrigin(c, busName) }}</p>
        <p class="channel-state" :data-status="status(c).kind">{{ status(c).label }}{{ c.kind === 'ao' ? ' · ' + owner(c.index) : '' }} <HelpTip v-if="c.kind === 'counter'" :text="encoderSignalHelp" /></p>
        <TimePlot :data="plots[c.id] || [[], []]" :range="range" :kind="c.kind" :unit="unitDisplay(c.unit || 'V')" :step="c.kind === 'ao'" :visible="active" @range="select" @follow="follow" />
        <p v-if="engineering(c)" class="engineering-reading">{{ engineering(c) }}</p>
        <p v-if="c.kind === 'counter'" class="muted">{{ typedMeasurements(sampleValue(store.lastSample, c), store.sampleAvailability) }}</p>
        <template v-if="c.kind === 'ao'">
          <details class="output-receipts"><summary>{{ output?.state === 'acknowledged' ? '输出目标已获通信回执' : '输出状态无法确认' }}</summary>
            <p>当前请求目标：{{ voltageText(output?.requested?.[c.index]) }}</p>
            <p>上次获回执目标：{{ voltageText(output?.last_ack?.[c.index]) }}<span v-if="output?.last_ack_cycle"> · 周期 {{ output.last_ack_cycle.cycle_seq }}</span></p>
            <p v-if="safety">最近保护目标：{{ voltageText(safety.requested?.[c.index]) }} · {{ receiptState(safety.state) }}<span v-if="safety.cycle"> · 周期 {{ safety.cycle.cycle_seq }}</span></p>
            <p v-else-if="output?.safety_requested">保护目标：{{ voltageText(output.safety_requested[c.index]) }} · {{ receiptState(output.safety_state) }}</p>
            <p v-else>保护目标：尚无独立保护回执</p>
            <p class="muted">通信回执确认报文处理结果，端子实际电压仍需 AI 回环或万用表核对。</p>
          </details>
          <div class="toolbar-group">
            <el-button :disabled="!canGrant || store.state.output_owners?.[c.index] !== 'locked'"
              :aria-label="accessibleName(c)+' 允许网页控制'" @click="command('arm', { channel_ids: [c.id] })">允许网页控制</el-button>
            <el-button :disabled="!mayStop(c.index)" :aria-label="accessibleName(c)+' 清零并锁定本通道'"
              @click="command('lock_channel', { channel_ids: [c.id] })">清零并锁定本通道</el-button>
          </div>
          <form class="generator" @submit.prevent="apply(c)">
            <label>波形<select v-model="draft(c).shape" :disabled="!store.canOutput(c.index) || draft(c).busy" :aria-label="accessibleName(c) + ' 波形'" @change="changeShape(c)"><option value="dc">直流</option><option value="sine">正弦波</option><option value="triangle">三角波</option><option value="square">方波</option></select></label>
            <label>{{ usesEngineering(c) ? '目标 / ' + profiles[c.id]?.engineering?.unit : draft(c).shape === 'dc' ? '目标电压 / V' : '峰值 / V' }}<input v-model.number="draft(c).voltage" type="number" step="any" required :min="usesEngineering(c) ? undefined : draft(c).shape === 'dc' ? -10 : 0" :max="usesEngineering(c) ? undefined : 10" :disabled="!store.canOutput(c.index) || draft(c).busy" :aria-label="accessibleName(c) + ' 目标电压或峰值'" @input="edit(c)"></label>
            <label>频率 / Hz<input v-model.number="draft(c).frequency" type="number" step="any" min=".01" :max="limit" required :disabled="!store.canOutput(c.index) || draft(c).busy || draft(c).shape === 'dc'" :aria-label="accessibleName(c) + ' 频率'" @input="edit(c)"></label>
            <label v-if="(profiles[c.id]?.engineering?.enabled || draft(c).unit === 'engineering') && draft(c).shape === 'dc'">直流输入单位<select :value="draft(c).unit" :disabled="!store.canOutput(c.index) || draft(c).busy" @change="changeUnit(c,$event)"><option value="voltage">电压 / V</option><option value="engineering" :disabled="!profiles[c.id]?.engineering?.enabled">物理量</option></select></label>
            <p v-if="draft(c).shape === 'dc'" class="conversion-preview">{{ targetPreview(draft(c).voltage, draft(c).unit, profiles[c.id]) }}</p>
            <p v-if="needsReview(c)" class="warning">连接、校准或映射已变化，应用前请核对目标。
              <button type="button" @click="edit(c)">已核对换算</button>
            </p>
            <p v-if="draft(c).notice" class="muted" role="status">{{ draft(c).notice }}</p>
            <p v-if="draft(c).shape !== 'dc'" :class="{ warning: points(c) < 20 }">约 {{ points(c).toFixed(1) }} 点 / 波形周期{{ points(c) < 20 ? ' · 台阶明显' : '' }}</p>
            <p v-if="draft(c).error" class="field-error" role="alert">{{ draft(c).error }}</p>
            <div class="toolbar-group"><el-button native-type="submit" type="primary" :disabled="!store.canOutput(c.index) || draft(c).busy || needsReview(c)">应用</el-button><el-button :disabled="!mayStop(c.index)" @click="apply(c, true)">停波清零</el-button></div>
          </form>
        </template>
      </article>
    </div>
  </section>
</template>
<style scoped>
.feedback-selectors {display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr) auto;align-items:end;gap:12px;margin:12px 0}
.feedback-selectors label {color:#165eaa;font-weight:600}
.feedback-selectors label + label {color:#ad520f}
@media(max-width:720px){.feedback-selectors{grid-template-columns: minmax(0,1fr)}}
</style>
