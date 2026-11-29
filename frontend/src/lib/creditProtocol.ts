export const localCreditsEnabled = import.meta.env.VITE_NOVAQ_LOCAL_CREDITS === 'true'
export const tokensUiEnabled = localCreditsEnabled && import.meta.env.VITE_NOVAQ_GCASH_TEST === 'true'

const directCreditRoutes = new Set([
  '/optimize',
  '/optimize/batch',
  '/simulation/des',
  '/simulation/des/trace',
  '/simulation/validate',
])

const analysisCreditRoutes = new Set([
  'continuous/runs',
  'shared-named/runs',
  'workflow/optimize/separate',
  'workflow/optimize/separate/breaks',
  'workflow/optimize/separate/supervisor/preview',
  'workflow/simulation/des',
  'workflow/simulation/des/current',
  'workflow/simulation/des/selected',
  'workflow/decision',
  'workflow/decision/selected',
])

export function isPaidAction(method: string | undefined, url: string | undefined) {
  if (method?.toUpperCase() !== 'POST' || !url) return false
  if (directCreditRoutes.has(url)) return true
  const analysisRoute = /^\/analyses\/\d+\/(.+)$/.exec(url)
  return analysisRoute !== null && analysisCreditRoutes.has(analysisRoute[1])
}

export function isCreditMutation(method: string | undefined, url: string | undefined) {
  return isPaidAction(method, url)
    || (method?.toUpperCase() === 'POST' && (url === '/billing/test-grants' || url === '/billing/orders'))
}

// Retain the request key after an ambiguous failure, including across reloads
// of this tab, so a retry can recover the result without a second charge.
const currentAttempts = new Map<string, string>()

export async function creditAttemptSlot(userId: number | undefined, url: string, body: unknown, context?: string) {
  const payload = new TextEncoder().encode(JSON.stringify([userId ?? null, url, body, context]))
  const hash = await crypto.subtle.digest('SHA-256', payload)
  const hex = Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, '0')).join('')
  return `novaq_credit_attempt_${hex}`
}

export function findCreditAttempt(slot: string): string | undefined {
  let existing = currentAttempts.get(slot)
  try {
    existing ??= sessionStorage.getItem(slot) ?? undefined
  } catch {
    // In-memory retries still work if browser storage is unavailable.
  }
  return existing
}

export function getCreditAttempt(slot: string): string {
  const key = findCreditAttempt(slot) ?? crypto.randomUUID()
  currentAttempts.set(slot, key)
  try {
    sessionStorage.setItem(slot, key)
  } catch {
    // Browser storage is optional.
  }
  return key
}

export function clearCreditAttempt(slot: string | undefined, key: unknown) {
  if (!slot || currentAttempts.get(slot) !== key) return
  currentAttempts.delete(slot)
  try {
    sessionStorage.removeItem(slot)
  } catch {
    // Browser storage is optional.
  }
}
