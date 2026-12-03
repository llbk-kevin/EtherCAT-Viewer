import type { FieldPath } from '../../types'
import type { FieldChoice, ParameterDefinition } from './parameters'


export interface PendingCalibration { commandId: string; path: FieldPath; recordedAt: string }

export type ProfileTab = 'calibration' | 'engineering' | 'policies'
export type CalibrationMethod = 'direct' | 'two-point'
export interface ChannelEditor {
  tab: ProfileTab
  method: CalibrationMethod
  points: Record<'x1' | 'y1' | 'x2' | 'y2', number | string>
  preset: number | string
  pendingCalibration?: PendingCalibration
}
export function createChannelEditor(): ChannelEditor {
  return { tab: 'calibration', method: 'direct', points: { x1: 0, y1: 0, x2: 1, y2: 1 }, preset: 0 }
}

export function catalogField(descriptor: Record<string, unknown>, parent: FieldPath, index?: string): ParameterDefinition | null {
  const { key, label, kind, fallback, unit, help, min, max, step, options } = descriptor
  if (typeof key !== 'string' || typeof label !== 'string' || (kind !== 'select' && kind !== 'number')) return null
  const path = index === undefined ? [...parent, key] : [...parent, key, index]
  const normalizedOptions = Array.isArray(options) ? options.filter((item): item is FieldChoice =>
    Array.isArray(item) && (typeof item[0] === 'number' || typeof item[0] === 'string') && typeof item[1] === 'string')
    : undefined
  return {
    path, kind, label: label + (typeof unit === 'string' && unit ? ' / ' + unit : ''), fallback, compact: true,
    help: typeof help === 'string' ? help : undefined,
    min: typeof min === 'number' ? min : undefined,
    max: typeof max === 'number' ? max : undefined,
    step: step === 'any' || typeof step === 'number' ? step : undefined,
    options: normalizedOptions,
  }
}

export function focusTabKey(event: KeyboardEvent) {
  const list = event.currentTarget as HTMLElement
  const tabs = [...list.querySelectorAll<HTMLElement>('[role="tab"]')]
  const index = tabs.indexOf(event.target as HTMLElement)
  if (index < 0 || !tabs.length) return
  const next = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs.at(-1)
    : event.key === 'ArrowLeft' ? tabs[(index + tabs.length - 1) % tabs.length]
    : event.key === 'ArrowRight' ? tabs[(index + 1) % tabs.length] : undefined
  if (!next) return
  event.preventDefault()
  next.click()
  next.focus()
}

type CalibrationRecord = { date?: string; x1: number; y1: number; x2: number; y2: number; gain?: number; offset?: number }
export function measurementText(measurement: CalibrationRecord) {
  const { date, x1, y1, x2, y2 } = measurement
  const gain = measurement.gain ?? (y2 - y1) / (x2 - x1)
  const offset = measurement.offset ?? y1 - gain * x1
  return [(date ? new Date(date).toLocaleString() : '时间未记录'),
    '测量点 1：' + x1 + ' V → ' + y1 + ' V',
    '测量点 2：' + x2 + ' V → ' + y2 + ' V',
    '增益 ' + Number(gain.toPrecision(12)) + ' · 偏移 ' + Number(offset.toPrecision(12)) + ' V'].join('\n')
}
