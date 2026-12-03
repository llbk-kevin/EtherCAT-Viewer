import { reactive } from 'vue'
import type { FieldPath, SettingPlan } from '../../types'

export type FieldChoice = readonly [value: string | number, label: string]
export interface ParameterDefinition {
  path: FieldPath
  label: string
  kind: 'text' | 'number' | 'select' | 'switch' | 'policy'
  help?: string
  fallback?: unknown
  options?: readonly FieldChoice[]
  min?: number
  max?: number
  step?: number | 'any'
  instant?: boolean
  scope?: 'document'
  compact?: boolean
  allowContinue?: boolean
}

export interface InstantFieldState {
  target: boolean
  busy: boolean
  unknown: boolean
  error: string
  untraceable?: boolean
  commandId?: string
  commandBusId?: string
}

// The page store is stable across bus changes and field remounts.
const instantStates = new WeakMap<object, Map<string, InstantFieldState>>()

export function instantFieldStates(owner: object) {
  let states = instantStates.get(owner)
  if (!states) {
    states = reactive(new Map<string, InstantFieldState>())
    instantStates.set(owner, states)
  }
  return states
}

export interface FaultPolicy {
  action: 'zero' | 'hold' | 'value' | 'continue'
  voltage: number | null
}

type ReadbackField = {
  status?: string
  error?: string
  value?: unknown
  last_success_value?: unknown
  last_success_ns?: number
  freshness?: string
  maintenance_pending?: boolean
  polling?: ReadbackField
}
export type Readback = {
  connected?: boolean
  fields?: Record<string, ReadbackField>
  values?: Record<string, unknown>
}
type Observation = {
  value?: unknown
  lastValue?: unknown
  lastNs?: number
  status?: string
  error?: string
}

const pollLabels: Record<string, string> = {
  deferred: '周期预算不足，回读已延后',
  needs_maintenance: '回读已过期，等待人工零输出维护',
  partial: '复合参数尚未读全',
  pending: '等待本轮读取',
  unavailable: '设备回读不可用',
  error: '设备参数读取失败',
  offline: '总线离线',
  stale: '设备回读已过期',
}

export const policyChoices: readonly FieldChoice[] = [
  ['zero', '归零并锁定'],
  ['hold', '保持末值'],
  ['value', '指定电压'],
  ['continue', '后台继续任务'],
]

export function parameterObservation(
  readback: Readback | undefined,
  path: FieldPath,
  availability: string,
  voltageModuleCount: number,
): Observation {
  if (!readback) return {}
  const elementIndex = path[0] === 'modules' && path.length === 4 ? Number(path[3]) : null
  const element = (value: unknown) => elementIndex === null
    ? value
    : Array.isArray(value) ? value[elementIndex] : undefined
  const key = (elementIndex === null ? path : path.slice(0, -1)).join('/')
  const field = readback.fields?.[key]
  const latest = field?.polling ?? field
  let status = latest?.status ?? (latest?.error ? 'error' : undefined)
  let lastNs = latest?.last_success_ns ?? field?.last_success_ns
  const lastValue = latest?.last_success_value ?? field?.last_success_value ?? readback.values?.[key]

  if (key === 'hardware/sync' && !field) {
    const modules = Object.entries(readback.fields ?? {})
      .filter(([name]) => name !== key && name.endsWith('/sync'))
      .map(([, item]) => item.polling ?? item)
    const stale = modules.find(item => item.error || (item.status && item.status !== 'ok'))
    if (stale) {
      status = stale.error && (!stale.status || stale.status === 'ok') ? 'error' : stale.status
      const stamps = modules.map(item => item.last_success_ns)
      if (voltageModuleCount === stamps.length && stamps.every(stamp => typeof stamp === 'number')) {
        lastNs = Math.min(...stamps)
      }
    }
  }

  const offline = readback.connected === false || availability === 'offline'
  if ((offline || availability === 'stale') && (field || lastValue !== undefined)) {
    status = offline ? 'offline' : 'stale'
  }
  if ((latest?.freshness === 'stale' || latest?.freshness === 'expired' || field?.freshness === 'expired')
      && (!status || status === 'ok')) status = 'stale'
  if ((status && pollLabels[status]) || latest?.error) {
    return { status: status || 'error', error: latest?.error, lastValue: element(lastValue), lastNs }
  }
  if (offline || availability === 'stale') return {}
  return { value: element(readback.values?.[key] ?? latest?.value) }
}

export function readbackNotice(observation: Observation, format: (value: unknown) => string): string {
  if (!observation.status) return ''
  const { status, lastValue, lastNs, error } = observation
  const detail = error ? '（' + error + '）' : ''
  const stamp = typeof lastNs === 'number' && Number.isFinite(lastNs)
    ? '（主机单调时间 ' + (lastNs / 1e9).toFixed(3) + ' s）'
    : '（时间未记录）'
  const history = lastValue == null ? '尚无成功读数' : '上次成功值 ' + format(lastValue) + stamp
  return (pollLabels[status] ?? '设备回读未知') + detail + ' · ' + history
}

export function formatParameter(value: unknown, field?: ParameterDefinition): string {
  if (value == null) return '未知'
  if (value === 'mixed') return '模块模式不一致'
  if (typeof value === 'boolean') return value ? '开启' : '关闭'
  const choice = field?.options?.find(([candidate]) => candidate === value)
  if (choice) return choice[1]
  if (typeof value === 'object' && 'action' in value) {
    const { action, voltage } = value as FaultPolicy
    return action === 'value'
      ? '指定 ' + String(voltage) + ' V'
      : policyChoices.find(([candidate]) => candidate === action)?.[1] ?? '未知'
  }
  if (Array.isArray(value)) return value.length + ' 条'
  return typeof value === 'number' ? String(Number(value.toPrecision(12))) : String(value)
}

const relatedLabels: Record<string, string> = {
  sync: '电压模块同步模式',
  filter: '输入滤波',
  watchdog_ms: '硬件看门狗 / ms',
}
const relatedChoices: readonly FieldChoice[] = [
  ['off', '关闭'], ['fir50', '50 Hz FIR'], ['fir60', '60 Hz FIR'],
  ['freerun', '自由运行'], ['sm', '帧同步'], ['dc', 'DC 分布式时钟'],
]

export function relatedChangeText(change: SettingPlan['changes'][number], moduleName?: string): string {
  const key = String(change.path.at(-1))
  const label = relatedLabels[key] ?? change.path.join(' / ')
  const from = change.path[0] === 'modules' && moduleName ? moduleName + ' · ' : ''
  const value = relatedChoices.find(([candidate]) => candidate === change.value)?.[1] ?? formatParameter(change.value)
  return from + label + ' → ' + value + (change.reason ? '（' + change.reason + '）' : '')
}

export function parameterError(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}
