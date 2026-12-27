export type Availability = 'live' | 'stale' | 'offline' | 'waiting'
export interface Source { id: string; kind?: string; channel?: number; label?: string; unit?: string; module?: string; module_id?: string; station_index?: number }
export interface ChannelValue { value?: number | null; valid?: boolean; kind?: string; unit?: string; resolution?: number; period_ns?: number | null; frequency_hz?: number | null; flags?: Record<string, unknown> }
export interface ModuleCapability {
  model: string; kind: string; image: string; description: string; unit: string; channelCount: number
  features: string[]; moduleFields: Record<string, unknown>[]; channelFields: Record<string, unknown>[]
}
export function moduleInfo(device: { model?: string; name?: string; kind?: string; supported?: boolean }, catalog: Record<string, ModuleCapability> = {}): ModuleCapability {
  const model = device.model || device.name || '未知模块'
  return (device.kind !== 'unsupported' && device.supported !== false ? catalog[model] : undefined) || { model, kind: 'unsupported', image: '', description: '尚无受支持的模块能力', unit: '', channelCount: 0, features: [], moduleFields: [], channelFields: [] }
}
export function channelDisplayName(source: Source, profiles: Record<string, { name?: string }> = {}) {
  return profiles[source.id]?.name || ({ counter: '计数 ', temperature: '温度 ', frequency: '频率 ', period: '脉冲周期 ', ai: 'AI', ao: 'AO' }[source.kind || ''] || '') + (source.channel ?? source.label ?? source.id)
}
export function channelOrigin(source: Source, busName = '') {
  const parts = (source.label || [source.station_index && '耦合器 ' + source.station_index, source.module, source.id.split(':').at(-1)].filter(Boolean).join(' / ')).split(/\s*[/／]\s*/)
  if (busName && parts[0] !== busName) parts.unshift(busName)
  return parts.join(' / ')
}
export function unitDisplay(unit?: string) { return unit === 'count' ? '计数' : unit || '' }
export const alarms: Record<string, string> = { underrange: '欠量程', overrange: '超量程', error: '通道错误', sync_error: '同步错误', invalid: '数据无效', open_circuit: '探头断线', overflow: '计数溢出', underflow: '计数下溢' }
const statusMasks: Record<string, number> = { underrange: 1, overrange: 2, error: 64, sync_error: 8192, invalid: 16384 }
export function channelStatus(value: ChannelValue | null | undefined, availability: Availability = 'live') {
  if (availability === 'offline') return { kind: 'offline', label: '离线' }
  if (availability === 'stale') return { kind: 'stale', label: '数据过期 · 等待新样本' }
  if (availability === 'waiting' || !value) return { kind: 'waiting', label: '等待数据' }
  const flags = value.flags || {}
  if (value.flags === null) return { kind: 'unknown', label: '本轮无有效回读' }
  const problems = Object.entries(alarms).filter(([key]) => flags[key] || (Number(flags.status) & statusMasks[key])).map(([, label]) => label)
  if (!problems.length && (value.valid === false || ('value' in value && !Number.isFinite(value.value)))) problems.push('读数无效')
  if (problems.length) return { kind: 'alarm', label: '报警 · ' + problems.join('、') }
  return value.valid === true ? { kind: 'normal', label: '正常' } : { kind: 'waiting', label: '等待数据' }
}
export function typedReading(value: ChannelValue | null | undefined, source: Source, availability: Availability = 'live') {
  if (!value || !Number.isFinite(value.value) || channelStatus(value, availability).kind !== 'normal') return '—'
  const digits = source.kind === 'counter' ? 0 : source.kind === 'temperature' ? value.resolution === 0.01 ? 2 : 1 : 3
  return (value.value as number).toFixed(digits) + ' ' + unitDisplay(value.unit || source.unit)
}
export function pulsePeriod(ns: number | null | undefined) {
  if (!Number.isFinite(ns)) return '—'
  const n = ns as number
  const [scale, unit] = n >= 1e9 ? [1e9, 's'] : n >= 1e6 ? [1e6, 'ms'] : n >= 1e3 ? [1e3, 'μs'] : [1, 'ns']
  return Number((n / Number(scale)).toFixed(3)) + ' ' + unit
}
export function typedMeasurements(value?: ChannelValue | null, availability: Availability = 'live') {
  if (value?.kind !== 'counter' || channelStatus(value, availability).kind !== 'normal') return ''
  const text: string[] = []
  if ('period_ns' in value) text.push('脉冲周期 ' + pulsePeriod(value.period_ns))
  if ('frequency_hz' in value) text.push('频率 ' + (Number.isFinite(value.frequency_hz) ? Number(value.frequency_hz!.toFixed(3)) + ' Hz' : '—'))
  for (const phase of ['a', 'b']) if (typeof value.flags?.['input_' + phase] === 'boolean') text.push(phase.toUpperCase() + ' ' + (value.flags['input_' + phase] ? '高' : '低'))
  if (value.flags?.extrapolation_stall) text.push('脉冲外推停滞')
  if (value.value === 0) text.push('计数为 0，请核对输入脉冲')
  return text.join(' · ')
}
export const encoderSignalHelp = 'A、B 表示采样时两路输入电平。脉冲周期是信号相邻脉冲的间隔，并非主站通信周期。计数为 0 时请转动编码器并观察计数与 A/B 电平。'
export function ethercatStateText(value?: number | null) {
  if (value == null) return '状态未回读'
  if (!Number.isInteger(value) || value < 0) return '状态无法解析'
  return ({ 1: '初始化 INIT', 2: '预运行 PREOP', 3: '引导 BOOT', 4: '安全运行 SAFEOP', 8: '运行 OP' }[value & 15] || '未知状态') + ((value & 16) ? ' · 错误标志' : '')
}
