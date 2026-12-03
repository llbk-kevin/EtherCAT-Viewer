// Extra device and diagnostic fields are supplied by the active driver.
export type WireRecord = Record<string, any>
export interface ConnectionScope {
  bus_id?: string
  run_id?: string
  connection_epoch?: string | number
  session?: number
}
export interface BusSummary extends WireRecord {
  id: string
  name: string
}
export interface Channel extends WireRecord {
  id: string
  module_id: string
  channel: number
  label: string
  kind?: string
  unit?: string
}
export interface Channels { ai: Channel[]; ao: Channel[]; typed: Channel[] }
export interface CycleIdentity extends ConnectionScope { cycle_seq?: number }
export interface OutputConfirmation {
  state: string
  requested?: number[] | null
  attempt_cycle?: CycleIdentity | null
  last_ack?: number[] | null
  last_ack_cycle?: CycleIdentity | null
  safety_requested?: number[] | null
  safety_cycle?: CycleIdentity | null
  safety_state?: string
}
export interface OutputState {
  output_confirmation?: OutputConfirmation
  ordinary_output_confirmation?: OutputConfirmation
  last_exchange_confirmation?: OutputConfirmation
  safety_receipt?: { state: string; requested?: number[] | null; cycle?: CycleIdentity | null;
    send_ns?: number | null; return_ns?: number | null; occurred_ns?: number | null; wkc?: number | null; expected_wkc?: number } | null
}
export interface BusStatus extends ConnectionScope, OutputState, WireRecord {
  page_revision?: number
  connection?: string
  controller?: boolean
  ready?: boolean
  status_pending?: boolean
  config_revision?: number
  output_owners?: string[]
  channels?: Channels
  buses?: BusSummary[]
}
export interface BusConfig extends WireRecord {
  id: string
  revision: number
  topology: WireRecord & { channels: Channels }
  bridge: WireRecord & { cards: WireRecord[] }
  channels: Record<string, WireRecord>
  modules: Record<string, WireRecord>
  startup: WireRecord
  hardware: WireRecord
  faults: WireRecord
}
export interface ModuleCatalogEntry extends WireRecord {
  model: string
  image: string
  kind: string
  description: string
  unit: string
  channelCount: number
  features: string[]
  moduleFields: WireRecord[]
  channelFields: WireRecord[]
}
export interface ConfigEnvelope {
  config: BusConfig
  document: WireRecord
  buses: BusSummary[]
  selected_bus_id: string
  path: string
  login: WireRecord
  capabilities: WireRecord[]
  module_catalog?: Record<string, ModuleCatalogEntry>
  error?: string
}
export interface Sample extends ConnectionScope, OutputState, WireRecord {
  seq: number
  time_ns: number
  ai: (number | null)[]
  ao: (number | null)[]
  typed?: WireRecord[]
  valid?: boolean[]
  ao_valid?: boolean
}
export interface PagePacket {
  kind?: string
  token?: string
  bus_id?: string
  status?: BusStatus
  status_complete?: boolean
  status_incremental?: boolean
  status_url?: string
  controller?: boolean
  samples?: Sample[]
  buses?: BusSummary[]
  viewer_drops?: number
}
export type FieldPath = readonly (string | number)[]
export interface ChangeRequest {
  path: FieldPath
  base: any
  value: any
}
export interface SettingPlan extends WireRecord {
  mode: string
  changes: (ChangeRequest & { related?: boolean; reason?: string })[]
}
export interface CommandResponse extends WireRecord {
  id: string
  ok: boolean
  result?: BusStatus
}
export type SampleAvailability = 'waiting' | 'offline' | 'stale' | 'live'
