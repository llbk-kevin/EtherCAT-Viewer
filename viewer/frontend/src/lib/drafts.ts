import { reactive, shallowReactive } from 'vue'
import type { ChangeRequest, FieldPath, WireRecord } from '../types'

function clone<T>(value: T): T {
  return value == null ? value : JSON.parse(JSON.stringify(value))
}
export function sameValue(a: unknown, b: unknown): boolean {
  return JSON.stringify(a ?? null) === JSON.stringify(b ?? null)
}
export function valueAt(config: WireRecord, path: FieldPath): any {
  let value: any = config
  for (const [index, part] of path.entries()) {
    const byCardId = index === 2 && path[0] === 'bridge' && path[1] === 'cards'
    if (Array.isArray(value) && (byCardId || !['0', '1'].includes(String(part)))) {
      value = value.find(item => item?.id === part)
    } else value = value?.[part]
  }
  return clone(value ?? null)
}
export type SaveStatus = 'idle' | 'checking' | 'saving' | 'saved' | 'error' | 'unknown'
export interface DraftEntry {
  path: FieldPath
  saved: any
  base: any
  draft: any
  fallback: any
  dirty: boolean
  conflict: boolean
  serial: number
  status: SaveStatus
  error: string
  commandId?: string
}
export class DraftRegistry {
  readonly entries = shallowReactive(new Map<string, DraftEntry>())
  constructor(private config: WireRecord = {}) {}

  entry(path: FieldPath, fallback: any = null): DraftEntry {
    const key = JSON.stringify(path)
    let entry = this.entries.get(key)
    if (!entry) {
      const saved = valueAt(this.config, path)
      entry = reactive<DraftEntry>({ path: [...path], saved, base: clone(saved), draft: clone(saved ?? fallback),
        fallback: clone(fallback), dirty: false, conflict: false, serial: 0, status: 'idle', error: '' })
      this.entries.set(key, entry)
    }
    return entry
  }
  edit(path: FieldPath, value: any) {
    const e = this.entry(path)
    e.draft = clone(value)
    e.dirty = !sameValue(e.draft, e.base)
    e.conflict = e.dirty && !sameValue(e.saved, e.base) && !sameValue(e.saved, e.draft)
    e.serial++
    e.status = 'idle'
    e.error = ''
    e.commandId = undefined
    return e
  }
  sync(config: WireRecord) {
    this.config = config
    for (const [key, e] of this.entries) {
      if (e.path[0] === 'bridge' && e.path[1] === 'cards' && typeof e.path[2] === 'string' &&
          !config.bridge?.cards?.some((card: WireRecord) => card.id === e.path[2])) {
        this.entries.delete(key)
        continue
      }
      e.saved = valueAt(config, e.path)
      if (!e.dirty || sameValue(e.saved, e.draft)) {
        e.base = clone(e.saved)
        e.draft = clone(e.saved ?? e.fallback)
        e.dirty = e.conflict = false
      } else e.conflict = !sameValue(e.saved, e.base)
    }
  }
  accepted(config: WireRecord, changes: ChangeRequest[]) {
    for (const change of changes) {
      const e = this.entries.get(JSON.stringify(change.path))
      if (!e) continue // An immediate switch can be submitted without any draft.
      e.base = valueAt(config, change.path)
      e.dirty = !sameValue(e.draft, change.value) && !sameValue(e.draft, e.base)
      e.status = e.dirty ? 'idle' : 'saved'
      e.error = ''
      e.commandId = undefined
    }
    this.sync(config)
  }
  discard(path: FieldPath) {
    const e = this.entry(path)
    e.base = clone(e.saved)
    this.edit(path, e.saved)
    e.draft = clone(e.saved ?? e.fallback)
  }
  rebase(path: FieldPath) {
    const e = this.entry(path)
    e.base = clone(e.saved)
    this.edit(path, e.draft)
  }
  request(path: FieldPath): ChangeRequest {
    const e = this.entry(path)
    return { path: [...path], base: clone(e.base), value: clone(e.draft) }
  }
  get dirty() { return [...this.entries.values()].some(entry => entry.dirty) }
}
