import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { clearCreditAttempt, creditAttemptSlot, getCreditAttempt, isCreditMutation } from './creditProtocol'

beforeEach(() => vi.stubGlobal('crypto', webcrypto))
afterEach(() => {
  sessionStorage.clear()
  vi.unstubAllGlobals()
})

describe('local credit requests', () => {
  it('distinguishes paid operations from passive checks and saved results', () => {
    expect(isCreditMutation('post', '/optimize/batch')).toBe(true)
    expect(isCreditMutation('post', '/analyses/3/continuous/runs')).toBe(true)
    expect(isCreditMutation('post', '/analyses/3/workflow/decision')).toBe(true)
    expect(isCreditMutation('post', '/billing/test-grants')).toBe(true)
    expect(isCreditMutation('post', '/billing/orders')).toBe(true)
    expect(isCreditMutation('get', '/analyses/3/continuous/runs')).toBe(false)
    expect(isCreditMutation('get', '/analyses/3/reports/full.pdf')).toBe(false)
    expect(isCreditMutation('post', '/public/calculator/mm1')).toBe(false)
    expect(isCreditMutation('post', '/analyses/3/continuous/compatibility')).toBe(false)
    expect(isCreditMutation('post', '/analyses/3/workflow/simulation/mc/selected')).toBe(false)
  })

  it('retains keys for identical retries and separates accounts and input changes', async () => {
    const path = '/analyses/3/continuous/runs'
    const current = { plan: 'current', seed: 9 }
    const slot = await creditAttemptSlot(1, path, current)
    const key = getCreditAttempt(slot)
    expect(sessionStorage.getItem(slot)).toBe(key)
    expect(getCreditAttempt(await creditAttemptSlot(1, path, { ...current }))).toBe(key)
    expect(await creditAttemptSlot(2, path, current)).not.toBe(slot)
    expect(await creditAttemptSlot(1, path, { ...current, plan: 'suggested' })).not.toBe(slot)

    clearCreditAttempt(slot, 'different-key')
    expect(getCreditAttempt(slot)).toBe(key)
    clearCreditAttempt(slot, key)
    expect(sessionStorage.getItem(slot)).toBeNull()
    expect(getCreditAttempt(slot)).not.toBe(key)
  })
})
