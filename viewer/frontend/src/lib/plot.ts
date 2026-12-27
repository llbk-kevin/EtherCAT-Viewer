import type { Sample } from '../types'

export type PlotData = [number[], (number | null)[]]
export function channelPlotRange(kind: string, min: number | null, max: number | null): [number, number] {
  if (kind === 'voltage' || kind === 'ai' || kind === 'ao') return [Math.min(-1.1, min ?? 0), Math.max(1.1, max ?? 0)]
  if (min == null || max == null) return [0, 1]
  const padding = Math.max(kind === 'counter' ? 1 : kind === 'temperature' ? .5 : .1, (max - min) * .1)
  return kind === 'counter' ? [Math.floor(min - padding), Math.ceil(max + padding)] : [min - padding, max + padding]
}
export function channelAxisValues(kind: string, values: number[], available = true) {
  return values.map(value => !available ? '' : kind === 'counter' ? Number.isInteger(value) ? String(value) : '' : kind === 'temperature' ? value.toFixed(1) : Number(value.toPrecision(6)).toString())
}
export function firstAt(rows: readonly Sample[], timeNs: number) {
  let low = 0, high = rows.length
  while (low < high) { const middle = (low + high) >>> 1; if (rows[middle].time_ns < timeNs) low = middle + 1; else high = middle }
  return low
}
export function downsample(rows: readonly Sample[], origin: number, from: number, to: number, pixels: number, read: (row: Sample) => number | null): PlotData {
  const x: number[] = [], y: (number | null)[] = []
  let low: { x: number; value: number } | undefined, high: typeof low, previous: Sample | undefined, bucket = -1
  function flush() { if (!low || !high) return; for (const point of low === high ? [low] : low.x <= high.x ? [low, high] : [high, low]) { x.push(point.x); y.push(point.value) } low = high = undefined }
  function gap(time: number) { flush(); if (y.at(-1) !== null) { x.push(time); y.push(null) } }
  const begin = Math.max(0, firstAt(rows, origin + from * 1e9) - 1)
  const end = Math.min(rows.length, firstAt(rows, origin + to * 1e9) + 1)
  for (let index = begin; index < end; index++) {
    const row = rows[index], time = (row.time_ns - origin) / 1e9
    if (previous && (row.seq !== previous.seq + 1 || row.connection_epoch !== previous.connection_epoch ||
        row.bus_id !== previous.bus_id || row.session !== previous.session || row.run_id !== previous.run_id ||
        (row.scheduled_seq != null && previous.scheduled_seq != null && row.scheduled_seq > previous.scheduled_seq + 1) ||
        (row.missed_slots != null && previous.missed_slots != null && row.missed_slots > previous.missed_slots) ||
        (row.period_ms > 0 && previous.period_ms > 0 && row.time_ns - previous.time_ns > 1.5e6 * Math.max(row.period_ms, previous.period_ms))))
      gap(((previous.time_ns + row.time_ns) / 2 - origin) / 1e9)
    const next = Math.floor((time - from) * pixels / Math.max(.001, to - from))
    if (next !== bucket) { flush(); bucket = next }
    const value = read(row)
    if (value == null || !Number.isFinite(value)) gap(time)
    else { const point = { x: time, value }; if (!low || value < low.value) low = point; if (!high || value > high.value) high = point }
    previous = row
  }
  flush(); return [x, y]
}
