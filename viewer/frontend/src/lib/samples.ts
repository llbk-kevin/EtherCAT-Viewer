import type { ConnectionScope, Sample } from '../types'

export function sameConnection(a: ConnectionScope | undefined, b: ConnectionScope | undefined) {
  return !!a && !!b && a.bus_id === b.bus_id && a.run_id === b.run_id &&
    a.connection_epoch === b.connection_epoch && a.session === b.session
}

// Only display revisions are reactive. Samples stay in this bus-owned, bounded ring.
export class SampleBuffer {
  private readonly records: (Sample | undefined)[] = []
  private head = 0
  private count = 0
  private scope?: ConnectionScope
  version = 0
  receivedAt = 0
  constructor(readonly capacity = 120_000, readonly windowNs = 120e9) {
    if (!Number.isSafeInteger(capacity) || capacity < 1) throw new RangeError('采样缓存容量无效')
  }
  get latest() { return this.count ? this.at(this.count - 1) : undefined }
  get length() { return this.count }
  at(index: number): Sample | undefined {
    if (index < 0 || index >= this.count) return undefined
    return this.records[(this.head + index) % this.capacity]
  }
  rows(): Sample[] {
    return Array.from({ length: this.count }, (_, index) => this.at(index)!)
  }
  window(fromNs: number, toNs: number): Sample[] {
    const lower = (ns: number) => {
      let low = 0, high = this.count
      while (low < high) {
        const middle = (low + high) >>> 1
        if (this.at(middle)!.time_ns < ns) low = middle + 1
        else high = middle
      }
      return low
    }
    const first = Math.max(0, lower(fromNs) - 1), last = Math.min(this.count, lower(toNs) + 1)
    return Array.from({ length: Math.max(0, last - first) }, (_, i) => this.at(first + i)!)
  }
  setScope(scope: ConnectionScope) {
    if (sameConnection(this.scope, scope)) return
    this.scope = { bus_id: scope.bus_id, run_id: scope.run_id, session: scope.session, connection_epoch: scope.connection_epoch }
    this.head = this.count = this.records.length = 0
    this.receivedAt = 0
    this.version++
  }
  append(scope: ConnectionScope, batch: Sample[], now: number) {
    this.setScope(scope)
    let accepted = 0
    for (const sample of batch) {
      const latest = this.latest
      if (!sameConnection(scope, sample) || !Number.isSafeInteger(sample.seq) || !Number.isFinite(sample.time_ns) ||
          (latest && (sample.seq <= latest.seq || sample.time_ns < latest.time_ns))) continue
      while (this.count && (this.count === this.capacity || this.at(0)!.time_ns < sample.time_ns - this.windowNs)) {
        this.records[this.head] = undefined
        this.head = (this.head + 1) % this.capacity
        this.count--
      }
      this.records[(this.head + this.count) % this.capacity] = sample
      this.count++
      accepted++
    }
    if (accepted) { this.receivedAt = now; this.version++ }
    return accepted
  }
}
