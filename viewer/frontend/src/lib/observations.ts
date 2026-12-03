import type { BusStatus } from '../types'
import { sameConnection } from './samples'

export function pageRevision(status?: BusStatus): number {
  const value = status?.page_revision
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 ? value : 0
}

// Snapshots reflect manager observation time. Network delivery order may differ
// across HTTP, WebSocket and the stored command ledger. Keep only the latest
// partial observation of each field since the latest complete snapshot.
export class PageObservations {
  latest = 0
  private full = 0
  private fields = new Map<string, number>()

  merge(previous: BusStatus, incoming: BusStatus, complete: boolean): BusStatus | undefined {
    const revision = pageRevision(incoming)
    const same = sameConnection(previous, incoming) && previous.config_revision === incoming.config_revision
    if (!revision || revision <= this.full) return
    if (revision <= this.latest && !(complete && same)) return
    if (!same) {
      this.fields.clear()
      this.full = 0
    }
    let result: BusStatus
    if (complete) {
      result = { ...incoming }
      for (const [field, observed] of this.fields) {
        if (observed > revision) result[field] = previous[field]
        else this.fields.delete(field)
      }
      this.full = revision
    } else {
      // The smallest frame can omit these fields. Grants and confirmed outputs
      // cannot be inferred from an earlier snapshot.
      const partial = { output_owners: undefined, output_confirmation: undefined, ...incoming }
      result = { ...(same ? previous : {}), ...partial }
      for (const field of Object.keys(partial)) this.fields.set(field, revision)
    }
    this.latest = Math.max(this.latest, revision)
    result.page_revision = this.latest
    result.status_pending = !this.full
    return result
  }
}
