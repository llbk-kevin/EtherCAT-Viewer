import { expect, it } from 'vitest'
import { DraftRegistry } from '../../viewer/frontend/src/lib/drafts'

it('重复同步、独立字段变化及迟到回执均不覆盖本地草稿', () => {
  const data = { hardware: { period_ms: 1, receive_timeout_us: 2000 }, bridge: { cards: [{ id: 'stable', start_on_boot: false }] } }
  const drafts = new DraftRegistry(data)
  const period = ['hardware', 'period_ms']
  const boot = ['bridge', 'cards', 'stable', 'start_on_boot']
  drafts.edit(period, 2)
  for (let repetition = 0; repetition < 20; repetition++) drafts.sync(structuredClone(data))
  expect(drafts.entry(period)).toMatchObject({ draft: 2, conflict: false })

  const other = { ...data, hardware: { ...data.hardware, receive_timeout_us: 3000 } }
  drafts.sync(other)
  expect(drafts.request(period)).toEqual({ path: period, base: 1, value: 2 })
  const conflict = { ...other, hardware: { ...other.hardware, period_ms: 5 } }
  drafts.sync(conflict)
  expect(drafts.entry(period)).toMatchObject({ draft: 2, conflict: true })
  drafts.rebase(period)
  const submitted = drafts.request(period)
  expect(submitted.base).toBe(5)

  drafts.edit(period, 3)
  const accepted = { ...conflict, hardware: { ...conflict.hardware, period_ms: 2 } }
  drafts.accepted(accepted, [submitted])
  expect(drafts.entry(period)).toMatchObject({ draft: 3, dirty: true, conflict: false })
  drafts.discard(period)
  expect(drafts.entry(period).draft).toBe(2)
  expect(drafts.dirty).toBe(false)
  drafts.edit(boot, true)
  expect(drafts.request(boot)).toEqual({ path: boot, base: false, value: true })
})
