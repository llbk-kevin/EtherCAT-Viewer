<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, watch } from 'vue'
import { ApiError } from '../../lib/api'
import ImpactReview from '../ImpactReview.vue'
import { valueAt } from '../../lib/drafts'
import type { ChannelEditor } from './channelEditor'
import { useViewerStore } from '../../stores/viewer'
import type { Channel, ChangeRequest, SettingPlan } from '../../types'
import { parameterError, relatedChangeText } from './parameters'

const props = defineProps<{ channel: Channel; editor: ChannelEditor }>()
const store = useViewerStore()
const inputRows = computed(() => [
  ['x1', props.channel.kind === 'ao' ? '第一次下发 / V' : '第一次原始电压 / V'],
  ['y1', '第一次参考实测 / V'],
  ['x2', props.channel.kind === 'ao' ? '第二次下发 / V' : '第二次原始电压 / V'],
  ['y2', '第二次参考实测 / V'],
] as const)
const calculating = ref(false)
const saving = ref(false)
const notice = ref('')
const failure = ref('')
const pendingWrite = computed(() => props.editor.pendingCalibration)
const approved = shallowRef<{ plan: SettingPlan; requests: ChangeRequest[]; measurementPath: string[]; recordedAt: string; assertCurrent: () => void }>()
let version = 0
watch([
  () => props.editor.points.x1,
  () => props.editor.points.y1,
  () => props.editor.points.x2,
  () => props.editor.points.y2,
], () => {
  version += 1
  approved.value = undefined
  failure.value = ''
  notice.value = '输入已改变，请重新计算'
}, { flush: 'sync' })
onBeforeUnmount(() => { version += 1 })

async function calculate() {
  if (!store.canManage || calculating.value || saving.value || pendingWrite.value || !store.config) return
  const inputs = { ...props.editor.points }
  if (!Object.values(inputs).every(item => typeof item === 'number' && Number.isFinite(item))) {
    failure.value = '请输入有效的两点电压'
    return
  }
  const snapshot = version
  const scope = store.captureScope()
  calculating.value = true
  failure.value = ''
  approved.value = undefined
  try {
    const result = await store.requestSetting('calibration_two_point', inputs)
    if (snapshot !== version) return
    scope.assert()
    if (!store.config) throw new Error('配置不可用，请重新加载')
    const { gain, offset } = result.calibration ?? {}
    if (typeof gain !== 'number' || !Number.isFinite(gain) || typeof offset !== 'number' || !Number.isFinite(offset)) {
      throw new Error('服务未返回有效的校准参数')
    }
    const calibrationPath = ['channels', props.channel.id, 'calibration']
    const measurementsPath = ['channels', props.channel.id, 'measurements']
    const calibration = valueAt(store.config, calibrationPath)
    const measurements = valueAt(store.config, measurementsPath)
    const measurement = { date: new Date().toISOString(), type: 'two_point', ...inputs, gain, offset }
    const requests = [
      { path: calibrationPath, base: calibration, value: { ...calibration, gain, offset } },
      { path: measurementsPath, base: measurements, value: [...(measurements ?? []), measurement] },
    ]
    const confirmation = await store.requestSetting('preview_settings', { changes: requests })
    if (snapshot !== version) return
    scope.assert()
    if (!confirmation.plan) throw new Error('服务未返回两点参数应用计划')
    approved.value = { requests, plan: confirmation.plan, measurementPath: measurementsPath,
      recordedAt: measurement.date, assertCurrent: scope.assert }
    notice.value = '增益 ' + Number(gain.toPrecision(7)) + ' · 偏移 ' + Number(offset.toPrecision(7)) + ' V · 保留当前校准开关'
  } catch (error) {
    if (snapshot === version) failure.value = parameterError(error)
  } finally {
    calculating.value = false
  }
}

async function apply() {
  const submission = approved.value
  if (!submission || !store.canManage || saving.value) return
  approved.value = undefined
  saving.value = true
  notice.value = '正在保存两点参数与记录…'
  failure.value = ''
  try {
    submission.assertCurrent()
    await store.requestSetting('apply_settings', { changes: submission.requests, approved: submission.plan.changes,
      review: { mode: submission.plan.mode, impacts: submission.plan.impacts } })
    notice.value = '两点参数与校准记录已保存，校准开关保持原值'
  } catch (error) {
    notice.value = ''
    if (error instanceof ApiError && error.commandId
      && ['pending', 'partial', 'unknown', 'expired_or_unknown'].includes(error.outcome ?? '')) {
      props.editor.pendingCalibration = { commandId: error.commandId, path: submission.measurementPath, recordedAt: submission.recordedAt }
      failure.value = parameterError(error)
    } else failure.value = parameterError(error) + '，请重新计算以核对当前参数'
  } finally {
    saving.value = false
  }
}
async function verifyWrite() {
  const waiting = pendingWrite.value
  if (!waiting || !store.canManage || saving.value) return
  const scope = store.captureScope()
  saving.value = true
  try {
    const ledger = await store.commandResult(waiting.commandId).catch(() => undefined)
    const { config } = await store.loadConfig()
    scope.assertView()
    const measurements: { date?: string }[] = valueAt(config, waiting.path) ?? []
    if (measurements.some(record => record.date === waiting.recordedAt)) {
      props.editor.pendingCalibration = undefined
      failure.value = ''
      notice.value = '已核对后台，校准测量记录已保存'
    } else if (ledger?.state === 'failed' || ledger?.state === 'expired_or_unknown') {
      props.editor.pendingCalibration = undefined
      failure.value = '后台未保存测量记录，请重新计算并核对参数'
    } else failure.value = '原命令结果仍无法确认，请稍后核对'
  } catch (error) {
    failure.value = parameterError(error)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div class="two-point-calculation">
    <p class="muted">输入两组电压后先计算预览，再应用参数。现有校准开关保持原值。</p>
    <div class="form-grid">
      <label v-for="[key, label] in inputRows" :key="key">{{ label }}
        <input v-model.number="editor.points[key]" type="number" required step="any" :data-field="label"
          :aria-label="channel.label + ' · ' + label" :disabled="!store.canManage || saving">
      </label>
    </div>
    <div class="group">
      <ElButton :disabled="!store.canManage || calculating || saving || !!pendingWrite" @click="calculate">计算并预览</ElButton>
      <ElButton v-if="pendingWrite" :disabled="!store.canManage || saving" @click="verifyWrite">核对两点参数结果</ElButton>
      <ElButton v-if="approved" :disabled="!store.canManage || saving" @click="apply">{{
        approved.plan.mode === 'reconnect' ? '清零并重连应用两点参数' : '应用两点参数与记录'
      }}</ElButton>
    </div>
    <div v-if="notice || approved" class="setting-plan" role="status">
      <div>{{ notice }}</div>
      <div v-for="change in approved?.plan.changes.filter(item => item.related)" :key="change.path.join('/')">{{
        relatedChangeText(change)
      }}</div>
      <ImpactReview v-if="approved" :plan="approved.plan" />
    </div>
    <p v-if="failure" class="field-error" role="status">{{ failure }}</p>
  </div>
</template>

<style scoped>
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; margin: 8px 0; }
.two-point-calculation .setting-plan { margin-top: 8px; }
</style>
