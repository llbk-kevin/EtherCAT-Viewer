<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef, useId, watch } from 'vue'
import HelpTip from './HelpTip.vue'
import ImpactReview from './ImpactReview.vue'
import { ApiError } from '../lib/api'
import { sameValue, valueAt } from '../lib/drafts'
import { useViewerStore } from '../stores/viewer'
import type { ChangeRequest, SettingPlan } from '../types'
import {
  formatParameter, instantFieldStates, parameterError, parameterObservation, policyChoices, readbackNotice,
  relatedChangeText, type FaultPolicy, type InstantFieldState, type ParameterDefinition,
} from './modules/parameters'

const { definition } = defineProps<{ definition: ParameterDefinition }>()
const store = useViewerStore()
const fieldId = useId()
const entry = computed(() => definition.instant ? null : store.drafts.entry(definition.path, definition.fallback))
const saved = computed(() => store.config ? valueAt(store.config, definition.path) : null)
const observation = computed(() => parameterObservation(
  store.state.parameter_readback, definition.path, store.sampleAvailability,
  (store.state.hardware_details ?? []).filter((item: { kind: string }) => item.kind === 'ai' || item.kind === 'ao').length,
))
const busPolicy = computed(() => definition.kind === 'policy' && definition.path[2] === 'bus')
const expected = computed(() => (busPolicy.value
  ? store.state.parameter_readback?.effective_policies?.[definition.path[3]!]
  : undefined) ?? saved.value ?? definition.fallback)
const interlockPending = computed(() => busPolicy.value && store.state.zero_interlock_pending)
const drift = computed(() => !interlockPending.value && observation.value.value !== undefined && saved.value !== 'current'
    && !sameValue(observation.value.value, expected.value))

const busy = ref(false)
const instantKey = computed(() => JSON.stringify([
  definition.scope === 'document' ? null : store.selectedBusId,
  definition.path,
]))
const instantStates = definition.instant ? instantFieldStates(store) : undefined
const instantState = computed(() => instantStates?.get(instantKey.value))
const instantUnknown = computed(() => !!instantState.value?.unknown)
const saving = computed(() => busy.value || !!instantState.value?.busy)
const switchInput = ref<HTMLInputElement>()
const error = ref('')
const preview = shallowRef<SettingPlan>()
const requiresConfirmation = (plan: SettingPlan) =>
  plan.mode === 'reconnect' || plan.changes.some(change => change.related)
const disabled = computed(() => !store.config || !store.canManage || saving.value)
const unknown = computed(() => entry.value?.status === 'unknown' || instantUnknown.value)
const fieldError = computed(() => instantState.value?.error || error.value || entry.value?.error || '')
const applicable = computed(() => !disabled.value && (entry.value?.status === 'unknown'
  || (!entry.value?.conflict && !!(entry.value?.dirty || drift.value))))
const currentValue = computed(() => definition.instant
  ? (instantState.value?.busy && !instantUnknown.value ? instantState.value.target : saved.value)
  : entry.value ? entry.value.draft : definition.fallback)
const policy = computed(() => (currentValue.value ?? { action: 'zero', voltage: 0 }) as FaultPolicy)
const choices = computed(() => definition.kind === 'policy'
  ? policyChoices.filter(([value]) => value !== 'continue' || definition.allowContinue)
  : definition.options ?? [])
const isKnownChoice = computed(() => choices.value.some(([value]) => sameValue(value, currentValue.value)))
const status = computed(() => {
  if (saving.value) return instantUnknown.value ? '核对中' : '保存中'
  if (unknown.value) return '状态待确认'
  if (entry.value?.dirty) return currentValue.value ? '待应用 · 开启' : '待应用 · 关闭'
  return currentValue.value ? '已开启' : '已关闭'
})
const feedback = computed(() => {
  const format = (value: unknown) => formatParameter(value, definition)
  const notice = readbackNotice(observation.value, format)
  const stored = format(saved.value ?? definition.fallback)
  const actual = format(observation.value.value)
  if (definition.compact || definition.kind === 'switch') {
    if (notice) return notice
    if (interlockPending.value) return '正在核对硬件替代值，暂未确认。'
    if (busPolicy.value && !sameValue(expected.value, saved.value ?? definition.fallback)) {
      if (drift.value) return '设备回读为 ' + actual + '，当前应为 ' + format(expected.value) + '。'
      if (store.state.connection !== 'OP' || observation.value.value === undefined) return '硬件替代值尚未确认。'
      return store.state.manual_zero_channels?.includes(definition.path[3])
        ? '锁定期间替代目标为 0 V。重新授权后才启用已保存的故障策略。'
        : '指定值与校准零点对应相同的硬件码值。'
    }
    return drift.value ? '设备回读为 ' + actual + '，与已保存值 ' + stored + ' 不一致。' : ''
  }
  return '已保存：' + stored + (notice ? ' · ' + notice
    : observation.value.value !== undefined ? ' · 实际：' + actual : '')
    + (entry.value?.dirty ? ' · 未应用草稿' : '')
})
const related = computed(() => preview.value?.changes.filter(change => change.related) ?? [])
const applyLabel = computed(() => {
  if (saving.value) return '保存中'
  if (unknown.value) return '核对后台结果'
  if (fieldError.value) return '重试'
  if (preview.value?.mode === 'reconnect') return '清零并重连应用'
  if (preview.value?.mode === 'offline') return '保存参数'
  if (entry.value?.status === 'saved' && !entry.value.dirty && !drift.value) return '已保存'
  return '应用'
})

const usesDcForPeriod = computed(() => definition.path.join('/') === 'hardware/period_ms'
  && (store.state.hardware_details ?? []).some((device: { sync_mode?: number }) =>
    device.sync_mode === 2 || device.sync_mode === 3))

let revision = 0
let timer: ReturnType<typeof setTimeout> | undefined
// Compare each scope value so replacement telemetry snapshots do not restart the debounce.
watch([
  () => store.selectedBusId,
  () => store.state.run_id,
  () => store.state.connection_epoch ?? store.state.session,
  () => store.state.connection,
  () => store.config?.revision,
  () => store.canManage,
  () => entry.value?.serial,
  () => entry.value?.conflict,
  drift,
  usesDcForPeriod,
], () => {
  const version = ++revision
  preview.value = undefined
  clearTimeout(timer)
  if (applicable.value && !busy.value && !unknown.value && !fieldError.value) timer = setTimeout(() => void check(version), 220)
}, { immediate: true, flush: 'sync' })
watch(() => store.selectedBusId, () => { error.value = '' })
onBeforeUnmount(() => {
  revision += 1
  clearTimeout(timer)
})

function edit(value: unknown) {
  error.value = ''
  store.drafts.edit(definition.path, value)
}
function editInput(event: Event) {
  const input = event.target as HTMLInputElement
  if (definition.kind === 'number') {
    edit(input.value === '' ? null : input.valueAsNumber)
  } else edit(input.value)
}
function editSelection(event: Event) {
  const value = (event.target as HTMLSelectElement).value
  const selected = choices.value.find(([candidate]) => String(candidate) === value)?.[0]
  if (selected === undefined) return
  if (definition.kind === 'policy') edit({ action: selected, voltage: selected === 'value' ? policy.value.voltage ?? 0 : 0 })
  else edit(selected)
}
const selectedValue = computed(() => choices.value.find(([value]) =>
  sameValue(value, definition.kind === 'policy' ? policy.value.action : currentValue.value))?.[0])

function numberValid(value: unknown, min?: number, max?: number, step?: number | 'any') {
  return typeof value === 'number' && Number.isFinite(value) && (min === undefined || value >= min)
    && (max === undefined || value <= max)
    && (typeof step !== 'number' || Math.abs((value - (min ?? 0)) / step - Math.round((value - (min ?? 0)) / step)) < 1e-7)
}
function isValid(value: unknown) {
  if (definition.kind === 'number') return numberValid(value, definition.min, definition.max, definition.step)
  if (definition.kind === 'select') return isKnownChoice.value
  if (definition.kind === 'policy') return policy.value.action !== 'value' || numberValid(policy.value.voltage, -10, 10)
  return true
}

async function planFor(request: ChangeRequest): Promise<SettingPlan> {
  const response = await store.requestSetting('preview_settings', { changes: [request] })
  if (!response.plan) throw new Error('服务未返回参数应用计划')
  return response.plan
}
async function check(version: number) {
  if (version !== revision || !applicable.value || unknown.value) return
  const request = store.drafts.request(definition.path)
  if (!isValid(request.value)) {
    if (version === revision) error.value = '请输入有效值'
    return
  }
  try {
    const plan = await planFor(request)
    if (version === revision && !busy.value) preview.value = plan
  } catch (failure) {
    if (version === revision && !busy.value) error.value = parameterError(failure)
  }
}
function uncertainCommand(failure: unknown) {
  return failure instanceof ApiError && ['pending', 'partial', 'unknown', 'expired_or_unknown'].includes(failure.outcome ?? '')
    ? failure.commandId : undefined
}

async function verifyOutcome(commandId: string | undefined, requested: unknown, commandBusId?: string) {
  const scope = store.captureScope()
  const path = definition.path
  const documentWide = definition.scope === 'document'
  let ledgerMissing = false
  const ledger = commandId ? await (commandBusId && commandBusId !== store.selectedBusId
    ? store.commandResult(commandId, commandBusId)
    : store.commandResult(commandId)).catch(failure => {
    ledgerMissing = documentWide && failure instanceof ApiError && failure.status === 404
    return undefined
  }) : undefined
  scope.assertView()
  const snapshot = await store.loadConfig()
  scope.assertView()
  const { config } = snapshot
  if (ledgerMissing) {
    const savedValue = valueAt(snapshot.document ?? {}, path)
    if (snapshot.error || typeof savedValue !== 'boolean') throw new Error('无法确认文档配置当前保存值')
    return { state: 'untraceable' as const, config, savedValue }
  }
  const applied = ledger?.state === 'complete' && ledger.response?.config
    ? valueAt(ledger.response.config, path) : requested
  if (sameValue(valueAt(config, path), applied)) return { state: 'saved' as const, config }
  if (!commandId || ledger?.state === 'failed' || ledger?.state === 'expired_or_unknown' || ledger?.state === 'complete') {
    return { state: 'retry' as const, config }
  }
  return { state: 'unknown' as const, config }
}

async function verifyField(row: NonNullable<typeof entry.value>) {
  const registry = store.drafts
  const request = registry.request(definition.path)
  try {
    const result = await verifyOutcome(row.commandId, request.value)
    if (result.state === 'saved') registry.accepted(result.config, [request])
    else if (result.state === 'retry') {
      row.status = 'error'
      row.commandId = undefined
      row.error = '已核对后台值，原目标未保存。请核对后重试。'
    } else row.error = '原命令结果仍无法确认，请稍后核对。'
  } catch (failure) {
    row.error = '当前状态无法确认：' + parameterError(failure)
  }
}

async function apply() {
  const row = entry.value
  if (!applicable.value || !row) return
  if (row.status === 'unknown') {
    busy.value = true
    try { await verifyField(row) } finally { busy.value = false }
    return
  }
  const scope = store.captureScope()
  const request = store.drafts.request(definition.path)
  if (!isValid(request.value)) {
    error.value = '请输入有效值'
    return
  }
  const version = revision
  error.value = ''
  busy.value = true
  let submitted = false
  try {
    row.error = ''
    const displayed = preview.value
    const plan = displayed ?? await planFor(request)
    scope.assert()
    if (revision !== version) throw new Error('参数状态已改变，请重新核对')
    if (!displayed && requiresConfirmation(plan)) {
      preview.value = plan
      return
    }
    submitted = true
    row.status = 'saving'
    await store.requestSetting('apply_settings', { changes: [request], approved: plan.changes,
      review: { mode: plan.mode, impacts: plan.impacts } })
    preview.value = undefined
  } catch (failure) {
    preview.value = undefined
    row.commandId = submitted ? uncertainCommand(failure) : undefined
    row.status = row.commandId ? 'unknown' : 'error'
    row.error = parameterError(failure)
  } finally {
    busy.value = false
  }
}

async function saveInstant(value: boolean) {
  if (disabled.value || !instantStates) return
  const key = instantKey.value
  const scope = store.captureScope()
  const busId = store.selectedBusId
  const path = [...definition.path]
  if (!instantStates.has(key)) instantStates.set(key, { target: value, busy: false, unknown: false, error: '' })
  const item = instantStates.get(key)!
  const refocus = switchInput.value === document.activeElement
  item.target = value
  item.busy = true
  let submittedId: string | undefined

  function isCurrent() {
    try {
      scope.assert()
      return instantKey.value === key
    } catch {
      return false
    }
  }
  function retainUnconfirmed() {
    if (submittedId) {
      item.commandId = submittedId
      item.commandBusId = busId
    }
    if (item.commandId || item.unknown) {
      showInstantOutcome(item, 'unknown', '连接或管理身份已改变。')
    } else if (!item.error) {
      item.error = '连接或管理身份已改变，请核对当前状态后重试。'
    }
  }

  try {
    if (item.unknown) {
      const commandId = item.commandId
      const outcome = await verifyOutcome(commandId, value, item.commandBusId)
      if (!isCurrent()) return retainUnconfirmed()
      showInstantVerification(item, outcome, '已核对后台值。')
      if (commandId || outcome.state !== 'retry') return
    }
    item.error = ''
    if (sameValue(saved.value, value)) return
    const request = { path, value, base: saved.value }
    const plan = await planFor(request)
    if (!isCurrent()) return retainUnconfirmed()
    if (requiresConfirmation(plan)) throw new Error('该项需要确认关联配置，请核对后台状态')
    await store.requestSetting('apply_settings', { changes: [request], approved: plan.changes }, id => {
      submittedId = id
    })
    if (!isCurrent()) return retainUnconfirmed()
    if (path.join('/') === 'startup/login') await store.loadConfig()
  } catch (failure) {
    if (!isCurrent()) return retainUnconfirmed()
    item.commandId = uncertainCommand(failure) ?? item.commandId
    if (item.commandId && !item.commandBusId) item.commandBusId = busId
    const message = '保存未完成：' + parameterError(failure) + '。'
    try {
      const outcome = await verifyOutcome(item.commandId, value, item.commandBusId)
      if (!isCurrent()) return retainUnconfirmed()
      showInstantVerification(item, outcome, message)
    } catch {
      if (!isCurrent()) return retainUnconfirmed()
      showInstantOutcome(item, 'unknown', message)
    }
  } finally {
    item.busy = false
    if (!item.error && !item.unknown) instantStates.delete(key)
    if (isCurrent()) {
      if (switchInput.value) switchInput.value.checked = !!saved.value
      if (refocus) requestAnimationFrame(() => {
        if (isCurrent() && document.activeElement === document.body) switchInput.value?.focus({ preventScroll: true })
      })
    }
  }
}

function showInstantVerification(
  item: InstantFieldState,
  outcome: Awaited<ReturnType<typeof verifyOutcome>>,
  message: string,
) {
  if (outcome.state !== 'untraceable') return showInstantOutcome(item, outcome.state, message)
  item.unknown = true
  item.untraceable = true
  item.error = '原回执不可追溯，当前保存值为' + formatParameter(outcome.savedValue) + '。'
}

function discardUntraceable() {
  if (disabled.value || !instantState.value?.untraceable) return
  instantStates?.delete(instantKey.value)
}

function showInstantOutcome(item: InstantFieldState, outcome: 'saved' | 'retry' | 'unknown', message: string) {
  item.unknown = outcome === 'unknown'
  item.untraceable = false
  if (outcome !== 'unknown') {
    item.commandId = undefined
    item.commandBusId = undefined
  }
  item.error = outcome === 'saved' ? '' : message + (outcome === 'retry'
    ? '原目标未保存，可重试。' : '当前状态无法确认，可恢复连接后核对。')
}
function changeSwitch(event: Event) {
  const input = event.target as HTMLInputElement
  if (disabled.value || unknown.value) {
    input.checked = !!currentValue.value
    return
  }
  if (definition.instant) void saveInstant(input.checked)
  else edit(input.checked)
}

function resolveConflict(keepDraft: boolean) {
  error.value = ''
  if (keepDraft) store.drafts.rebase(definition.path)
  else store.drafts.discard(definition.path)
}
function moduleLabel(path: readonly (number | string)[]) {
  const devices = store.config?.topology.devices ?? []
  return devices.find((device: { id?: string; module_id?: string }) => (device.module_id ?? device.id) === path[1])?.label
}
</script>

<template>
  <div class="parameter-row setting-row" :class="{ 'checkbox-setting': definition.kind === 'switch',
    'has-draft': entry?.dirty, 'has-error': !!(fieldError || entry?.conflict) }" :data-path="definition.path.join('/')"
    :aria-busy="saving">
    <div class="setting-label">
      <span v-if="definition.kind === 'switch'" :id="fieldId + '-label'">{{ definition.label }}</span>
      <label v-else :id="fieldId + '-label'" :for="fieldId">{{ definition.label }}</label>
      <HelpTip v-if="definition.help" :text="definition.help" :label="'查看' + definition.label + '说明'" />
    </div>
    <div class="field-controls setting-edit">
      <label v-if="definition.kind === 'switch'" class="switch parameter-switch" :class="{ 'is-unknown': instantUnknown }">
        <input :id="fieldId" ref="switchInput" type="checkbox" class="switch-input" role="switch"
          :aria-labelledby="fieldId + '-label'" :data-field="definition.label"
          :checked="!!currentValue" :disabled="disabled || unknown" @change="changeSwitch">
        <span class="switch-track" aria-hidden="true" />
      </label>
      <select v-else-if="definition.kind === 'select' || definition.kind === 'policy'" :id="fieldId"
        :data-field="definition.label" :value="selectedValue ?? ''" :disabled="disabled || unknown" @change="editSelection">
        <option v-if="selectedValue === undefined" value="" disabled>当前值不受设备支持</option>
        <option v-for="[value, label] in choices" :key="value" :value="value">{{ label }}</option>
      </select>
      <input v-else :id="fieldId" :type="definition.kind" :data-field="definition.label"
        :value="currentValue" :disabled="disabled || unknown" :min="definition.min" :max="definition.max"
        :step="definition.step ?? 'any'" @input="editInput">
      <input v-if="definition.kind === 'policy' && policy.action === 'value'" type="number"
        :aria-label="definition.label + ' 指定电压 / V'" :disabled="disabled || unknown"
        :value="policy.voltage" min="-10" max="10" step="any"
        @input="edit({ action: 'value', voltage: ($event.target as HTMLInputElement).valueAsNumber })">
      <span v-if="definition.kind === 'switch'" class="switch-status" role="status">{{ status }}</span>
      <ElButton v-if="!definition.instant" class="apply-setting" :disabled="!applicable || (!preview && !fieldError && !unknown)"
        @click="apply">{{ applyLabel }}</ElButton>
      <ElButton v-else-if="instantState?.error" class="instant-retry" :disabled="disabled"
        @click="saveInstant(instantState.target)">{{ instantUnknown && instantState.commandId ? '核对后台结果' : '重试保存' }}</ElButton>
      <ElButton v-if="instantState?.untraceable" class="instant-discard" :disabled="disabled"
        @click="discardUntraceable">放弃核对原命令</ElButton>
    </div>
    <div v-if="feedback" class="setting-values field-values muted">{{ feedback }}</div>
    <div v-if="preview && (related.length || preview.mode === 'reconnect')" class="setting-plan" role="status">
      <div v-for="change in related" :key="change.path.join('/')">同时调整 {{ relatedChangeText(change, moduleLabel(change.path)) }}</div>
      <ImpactReview :plan="preview" />
    </div>
    <p v-if="entry?.conflict || fieldError" class="field-error" role="status">{{
      unknown ? fieldError : entry?.conflict ? '后台现值已变化，草稿保留。请先选择处理方式。' : fieldError
    }}</p>
    <div v-if="entry?.conflict && !unknown" class="field-conflict group">
      <ElButton :disabled="disabled" @click="resolveConflict(false)">使用后台值</ElButton>
      <ElButton :disabled="disabled" @click="resolveConflict(true)">保留草稿并重新核对</ElButton>
    </div>
  </div>
</template>

<style scoped>
.parameter-switch { position: relative; display: inline-flex; flex: none; width: 44px; height: 24px; }
.parameter-switch .switch-input { position: absolute; inset: 0; z-index: 1; width: 100%; height: 100%; margin: 0; cursor: pointer; opacity: 0; }
.parameter-switch .switch-track { position: absolute; inset: 1px 0; border: 1px solid #a5b5c7; border-radius: 999px; background: #e4eaf0; }
.parameter-switch .switch-track::after { position: absolute; content: ''; inset: 2px auto 2px 2px; width: 16px; border: 1px solid #9aabbd; border-radius: 50%; background: white; }
.parameter-switch .switch-input:checked + .switch-track { background: #1b61a9; border-color: #1b61a9; }
.parameter-switch .switch-input:checked + .switch-track::after { border-color: white; left: auto; right: 2px; }
.parameter-switch .switch-input:focus-visible + .switch-track { outline: 2px solid #1b61a9; outline-offset: 2px; }
.parameter-switch .switch-input:disabled { cursor: not-allowed; }
.parameter-switch .switch-input:disabled + .switch-track { opacity: .58; }
.parameter-switch.is-unknown .switch-track { border-style: dashed; }
.field-values { grid-column: 1 / -1; overflow-wrap: anywhere; }
.field-controls > .apply-setting { flex: none; }
</style>
