import type { WireRecord } from '../types'

// Only the conversion and connection identify an output draft. Renaming another
// channel or adding a measurement does not invalidate an otherwise identical goal.
export function conversion(profile: WireRecord = {}) {
  return { calibration: profile.calibration ?? null, engineering: profile.engineering ?? null }
}
export function engineeringValue(volts: number, map: WireRecord | undefined) {
  if (!map?.enabled || !Number.isFinite(volts)) return NaN
  return map.value1 + (volts - map.voltage1) * (map.value2 - map.value1) / (map.voltage2 - map.voltage1)
}
export function physicalVoltage(value: number, unit: string, map: WireRecord | undefined) {
  if (!Number.isFinite(value)) return NaN
  if (unit === 'voltage') return value
  if (!map?.enabled) return NaN
  return map.voltage1 + (value - map.value1) * (map.voltage2 - map.voltage1) / (map.value2 - map.value1)
}
export function targetPreview(value: number, unit: string, profile: WireRecord = {}) {
  const mapping = profile.engineering, calibration = profile.calibration
  const volts = physicalVoltage(value, unit, mapping)
  if (!Number.isFinite(volts)) return '请重新输入目标'
  const drive = calibration?.enabled ? (volts - calibration.offset) / calibration.gain : volts
  const physical = engineeringValue(volts, mapping)
  const parts = ['目标 ' + volts.toFixed(4) + ' V']
  if (Number.isFinite(physical)) parts.unshift(physical.toFixed(4) + ' ' + mapping.unit)
  parts.push('设备指令 ' + drive.toFixed(4) + ' V')
  if (!Number.isFinite(drive) || Math.abs(volts) > 10 || Math.abs(drive) > 10) parts.push('超出 ±10 V')
  return parts.join(' · ')
}
