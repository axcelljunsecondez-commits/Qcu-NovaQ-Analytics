export const ownerTokenGrantsVisible = import.meta.env.VITE_NOVAQ_OWNER_TOKEN_GRANTS_ENABLED === 'true'
export const localBillingVisible = !ownerTokenGrantsVisible && import.meta.env.VITE_NOVAQ_LOCAL_BILLING_ENABLED === 'true'
export const tokenBalanceVisible = ownerTokenGrantsVisible || localBillingVisible

const directRoutes = new Set(['/optimize/batch'])
const workspaceRoutes = new Set([
  'workflow/optimize/separate',
  'workflow/optimize/separate/supervisor/preview',
  'workflow/simulation/des',
  'workflow/simulation/des/current',
  'workflow/simulation/des/selected',
  'continuous/runs',
  'workflow/decision',
  'workflow/decision/selected',
])

export function isTokenAction(method: string | undefined, url: string | undefined) {
  if (method?.toUpperCase() !== 'POST' || !url) return false
  if (directRoutes.has(url)) return true
  const workspace = /^\/analyses\/\d+\/(.+)$/.exec(url)
  return workspace !== null && workspaceRoutes.has(workspace[1])
}

const attempts = new Map<string, string>()

export async function tokenAttemptSlot(userId: number | undefined, url: string, body: unknown) {
  const input = new TextEncoder().encode(JSON.stringify([userId ?? null, url, body]))
  const hash = await crypto.subtle.digest('SHA-256', input)
  const fingerprint = Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, '0')).join('')
  return `novaq_token_attempt_${fingerprint}`
}

export function tokenAttempt(slot: string): string {
  let existing = attempts.get(slot)
  try {
    existing ??= sessionStorage.getItem(slot) ?? undefined
  } catch {
    // The in-memory key still protects retries in this page.
  }
  const key = existing ?? crypto.randomUUID()
  attempts.set(slot, key)
  try {
    sessionStorage.setItem(slot, key)
  } catch {
    // The in-memory key still protects retries in this page.
  }
  return key
}

export function finishTokenAttempt(slot: string | undefined, key: unknown) {
  if (!slot || attempts.get(slot) !== key) return
  attempts.delete(slot)
  try {
    sessionStorage.removeItem(slot)
  } catch {
    // Browser storage is optional.
  }
}
