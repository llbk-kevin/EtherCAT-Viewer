import { channelDisplayName, channelStatus, type Availability, type ChannelValue } from '../../lib/presentation'
import type { Channel, Channels, Sample, WireRecord } from '../../types'

export type Issue = string | { message?: string; blocking?: boolean }
export interface TopologyDevice {
  requires_new_parameters?: boolean
  id?: string
  module_id?: string
  name?: string
  model?: string
  label?: string
  station_id?: string | null
  station_index?: number
  position?: number
  state?: string | number
  al_status?: string | number
  kind?: string
  supported?: boolean
  issues?: Issue[]
}
export interface Topology {
  devices?: TopologyDevice[]
  modules?: TopologyDevice[]
  channels?: Channels
  supported?: boolean
  can_confirm?: boolean
  issues?: Issue[]
  fingerprint?: string
  review_reason?: string
  identity_notice?: string
}
export function deviceId(device: TopologyDevice): string {
  return device.module_id || device.id || ''
}

export function topologyDevices(
  live: TopologyDevice[] | undefined,
  ...topologies: (Topology | undefined)[]
): TopologyDevice[] {
  const rows = live?.length ? live : topologies.flatMap(topology => [
    topology?.devices, topology?.modules,
  ]).find(candidate => candidate?.length) ?? []
  return rows.map(device => ({
    ...device,
    module_id: deviceId(device),
    name: device.name || device.model,
  }))
}
export function messageForIssue(issue: Issue): string {
  return typeof issue === 'string' ? issue : issue.message || '核对失败'
}
export function topologyConfirmable(topology: Topology, issues: Issue[]): boolean {
  return topology.supported !== false && topology.can_confirm !== false &&
    !issues.some(issue => typeof issue === 'string' || issue.blocking !== false)
}
export function groupDevices(devices: readonly TopologyDevice[]) {
  const groups = new Map<string, { id: string; stationIndex?: number; devices: TopologyDevice[] }>()
  for (const device of devices) {
    const id = device.station_id || 'unassigned'
    if (!groups.has(id)) groups.set(id, { id, stationIndex: device.station_index, devices: [] })
    groups.get(id)?.devices.push(device)
  }
  return [...groups.values()]
}
function findTyped(rows: ChannelValue[] | Record<string, ChannelValue> | undefined, id: string): ChannelValue | undefined {
  if (Array.isArray(rows)) return rows.find((row: WireRecord) => (row.channel_id ?? row.id) === id)
  return rows?.[id]
}
export function typedSample(sample: Sample | null | undefined, liveValues: WireRecord | undefined, id: string) {
  if (!sample) return undefined
  const value = findTyped(sample.typed, id)
  const live = findTyped(liveValues, id)
  return value?.valid && live?.valid === false ? live : value
}
type ChannelReport = { source: Channel; status: ReturnType<typeof channelStatus> }
export function moduleReports(channels: Channels | undefined, sample: Sample | null | undefined,
    currentTyped: WireRecord | undefined, availability: Availability) {
  const reports = new Map<string, ChannelReport[]>()
  function add(source: Channel, value: ChannelValue | null | undefined) {
    const report = { source, status: channelStatus(value, availability) }
    const rows = reports.get(source.module_id)
    if (rows) rows.push(report)
    else reports.set(source.module_id, [report])
  }
  channels?.ai.forEach((source, index) => add(source, sample && {
    value: sample.ai?.[index], valid: sample.valid?.[index], flags: sample.flags?.[index],
  }))
  for (const source of channels?.typed ?? []) add(source, typedSample(sample, currentTyped, source.id))
  return reports
}
export function describeDevice(device: TopologyDevice, reports: readonly ChannelReport[], connection: string | undefined,
    availability: Availability, profiles: Record<string, { name?: string }>): string {
  if (device.issues?.length) return device.issues.map(messageForIssue).join('；')
  if (device.supported === false || device.kind === 'unsupported') return '尚未支持'
  if (connection === 'REVIEW' || connection === 'DISCOVERED') {
    return Number(device.state) & 16 ? '已发现 · 设备报告状态错误' : '已发现 · 等待拓扑核对'
  }
  if (availability === 'offline') return '离线 · 等待连接'
  if (availability === 'stale') return '通信数据过期'
  if (connection !== 'OP') return '等待通信'
  if (device.al_status && Number(device.al_status) !== 0) return '设备通信报警'
  if (Number(device.state) !== 8) return '等待从站 OP'
  const alarms = reports.filter(row => row.status.kind === 'alarm')
  if (alarms.length) return '通信正常 · ' + alarms.length + ' 路通道报警（'
    + alarms.map(row => channelDisplayName(row.source, profiles)).join('、') + '）'
  if (reports.some(row => row.status.kind === 'waiting')) return '通信正常 · 等待通道数据'
  return reports.length ? '通信正常 · 通道数据有效' : '通信正常'
}
