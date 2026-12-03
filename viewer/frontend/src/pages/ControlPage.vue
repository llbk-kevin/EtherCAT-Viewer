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
const plots = shallowRef<Record<string, PlotData>>({})
const windows = reactive<Record<string, { from: number; to: number; width: number; follow: boolean }>>({})
const view = computed(() => windows[store.selectedBusId] ||= { from: 0, to: 30, width: 30, follow: true })
const range = computed<[number, number]>(() => [view.value.from, view.value.to])
const origins = new Map<string, { epoch: unknown; run: unknown; session: unknown; ns: number }>()
const output = computed(() => latestOutput(store.state, store.lastSample))
const safety = computed(() => latestSafety(store.state, store.lastSample))
const drafts = reactive<Record<string, { shape: string; voltage: number; frequency: number; unit: string; dirty: boolean; busy: boolean; error: string; notice: string }>>({})
function draft(c: Channel) { return drafts[store.selectedBusId + '/' + c.id] ||= { shape: 'dc', voltage: 0, frequency: .2, unit: 'voltage', dirty: false, busy: false, error: '', notice: '' } }
function usesEngineering(c: Channel) { const d = draft(c); return d.shape === 'dc' && d.unit === 'engineering' }
function changeShape(c: Channel) {
  const d = draft(c); d.dirty = true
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
  if (!store.canOutput(c.index) || d.busy) return
  d.busy = true; d.error = ''
  try {
    if (!stop && (!Number.isFinite(d.voltage) || (d.shape !== 'dc' && !Number.isFinite(d.frequency)))) throw Error('请输入有效数值')
    if (!stop && usesEngineering(c) && !profiles.value[c.id]?.engineering?.enabled) throw Error('物理量映射已关闭，请切换为电压输入并核对目标值')
    if (!stop && d.shape !== 'dc' && d.unit !== 'voltage') throw Error('周期波形必须使用电压峰值，请重新选择波形并核对幅值')
    const args: WireRecord = { channel_id: c.id }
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
  const rows = store.samples.rows(), first = rows[0]
  if (!first) { plots.value = {}; return }
  let origin = origins.get(store.selectedBusId)
  if (!origin || origin.epoch !== first.connection_epoch || origin.run !== first.run_id || origin.session !== first.session) {
    origin = { epoch: first.connection_epoch, run: first.run_id, session: first.session, ns: first.time_ns }
    origins.set(store.selectedBusId, origin)
    Object.assign(view.value, { from: 0, to: 30, width: 30, follow: true })
  }
  const latest = (rows.at(-1)!.time_ns - origin.ns) / 1e9
  if (view.value.follow) { view.value.to = Math.max(view.value.width, latest); view.value.from = view.value.to - view.value.width }
  else if (view.value.from < (first.time_ns - origin.ns) / 1e9) { view.value.from = (first.time_ns - origin.ns) / 1e9; view.value.to = view.value.from + view.value.width }
  const next: Record<string, PlotData> = {}
  for (const c of channels.value) next[c.id] = downsample(rows, origin.ns, view.value.from, view.value.to, 600, row => { const value = sampleValue(row, c); return value?.valid === true && Number.isFinite(value.value) ? value.value : null })
  plots.value = next
}
function select(from: number, to: number) { const width = Math.max(.05, Math.min(120, to - from)); Object.assign(view.value, { from: Math.max(0, from), to: Math.max(0, from) + width, width, follow: false }); update() }
function zoom(factor: number) { const midpoint = (view.value.from + view.value.to) / 2, width = view.value.width * factor; select(midpoint - width / 2, midpoint + width / 2) }
function follow() { Object.assign(view.value, { width: 30, follow: true }); update() }
watch(() => [store.state, store.selectedBusId], () => {
  for (const [index, c] of catalog.value.ao.entries()) { const d = draft(c); if (d.dirty || d.busy) continue; const wave = store.state.wave_tasks?.[index]; if (wave && wave.shape !== 'table') Object.assign(d, { shape: wave.shape, voltage: wave.peak, frequency: wave.frequency }); else if (!wave) { d.shape = 'dc'; if (d.unit === 'voltage' && Number.isFinite(store.state.targets?.[index])) d.voltage = store.state.targets[index] } }
})
watch(() => [store.sampleVersion, props.active, filter.value, store.selectedBusId], update)
onMounted(() => document.addEventListener('visibilitychange', update))
onBeforeUnmount(() => document.removeEventListener('visibilitychange', update))
</script>
<template>
  <section aria-label="实时波形与控制" class="control-page">
    <div class="toolbar panel">
      <label>查看模块 <select v-model="filter" aria-label="查看模块"><option value="">全部模块</option><option v-for="[id, label] in modules" :key="id" :value="id">{{ label }}</option></select></label>
      <div class="toolbar-group"><el-button @click="zoom(.5)">− 时间窗</el-button><el-button @click="zoom(2)">+ 时间窗</el-button><el-button @click="follow">回到实时</el-button><span>{{ view.width.toFixed(1) }} s · {{ view.follow ? '实时' : '历史' }}</span></div>
      <div class="toolbar-group"><el-button :disabled="!store.canManage || !store.state.ready || store.pending > 0" @click="command('arm', { channel_ids: catalog.ao.filter((_, i) => store.state.output_owners?.[i] === 'locked').map(c => c.id) })">允许网页控制空闲通道</el-button><el-button :disabled="!store.canManage || (store.state.connection !== 'OP' && !store.state.recording) || store.pending > 0" @click="command(store.state.recording ? 'record_stop' : 'record_start')">{{ store.state.recording ? '停止记录' : '开始记录' }}</el-button><a v-if="store.state.export" :href="'/api/recording?bus_id=' + encodeURIComponent(store.selectedBusId)">下载 CSV</a></div>
    </div>
    <p class="muted">AO 曲线表示获通信回执的下发目标；端子电压请对照 AI 或万用表。<HelpTip text="滚轮以指针位置缩放，拖拽框选时间段，双击或点击回到实时恢复跟随。查看历史期间仍继续缓存采样；没有回执或数据无效处保留缺口。" /></p>
    <div v-if="!channels.length" class="empty-state">等待发现真实模块通道</div>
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
          <div class="toolbar-group"><el-button :disabled="!store.canManage || !store.state.ready || store.state.output_owners?.[c.index] !== 'locked' || store.pending > 0" @click="command('arm', { channel_ids: [c.id] })">允许网页控制</el-button><el-button :disabled="!store.canManage || store.state.output_owners?.[c.index] !== 'web' || store.pending > 0" @click="command('lock_channel', { channel_ids: [c.id] })">清零并锁定本通道</el-button></div>
          <form class="generator" @submit.prevent="apply(c)">
            <label>波形<select v-model="draft(c).shape" :disabled="!store.canOutput(c.index) || draft(c).busy" :aria-label="channelDisplayName(c) + ' 波形'" @change="changeShape(c)"><option value="dc">直流</option><option value="sine">正弦波</option><option value="triangle">三角波</option><option value="square">方波</option></select></label>
            <label>{{ usesEngineering(c) ? '目标 / ' + profiles[c.id]?.engineering?.unit : draft(c).shape === 'dc' ? '目标电压 / V' : '峰值 / V' }}<input v-model.number="draft(c).voltage" type="number" step="any" required :min="usesEngineering(c) ? undefined : draft(c).shape === 'dc' ? -10 : 0" :max="usesEngineering(c) ? undefined : 10" :disabled="!store.canOutput(c.index) || draft(c).busy" :aria-label="channelDisplayName(c) + ' 目标电压或峰值'" @input="draft(c).dirty = true"></label>
            <label>频率 / Hz<input v-model.number="draft(c).frequency" type="number" step="any" min=".01" :max="limit" required :disabled="!store.canOutput(c.index) || draft(c).busy || draft(c).shape === 'dc'" :aria-label="channelDisplayName(c) + ' 频率'" @input="draft(c).dirty = true"></label>
            <label v-if="(profiles[c.id]?.engineering?.enabled || draft(c).unit === 'engineering') && draft(c).shape === 'dc'">直流输入单位<select v-model="draft(c).unit" :disabled="!store.canOutput(c.index) || draft(c).busy" @change="draft(c).dirty = true"><option value="voltage">电压 / V</option><option value="engineering" :disabled="!profiles[c.id]?.engineering?.enabled">物理量</option></select></label>
            <p v-if="draft(c).notice" class="muted" role="status">{{ draft(c).notice }}</p>
            <p v-if="draft(c).shape !== 'dc'" :class="{ warning: points(c) < 20 }">约 {{ points(c).toFixed(1) }} 点 / 波形周期{{ points(c) < 20 ? ' · 台阶明显' : '' }}</p>
            <p v-if="draft(c).error" class="field-error" role="alert">{{ draft(c).error }}</p>
            <div class="toolbar-group"><el-button native-type="submit" type="primary" :disabled="!store.canOutput(c.index) || draft(c).busy">应用</el-button><el-button :disabled="!store.canOutput(c.index) || draft(c).busy" @click="apply(c, true)">停波清零</el-button></div>
          </form>
        </template>
      </article>
    </div>
  </section>
</template>
