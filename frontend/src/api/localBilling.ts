import { http } from '../lib/http'

export { localBillingVisible, ownerTokenGrantsVisible, tokenBalanceVisible } from '../lib/localBillingProtocol'

export interface TokenPack {
  id: string
  name: string
  price_centavos: number
  tokens: number
  expiry_days: number
}

export interface TokenEntry {
  id: number
  kind: string
  tokens: number
  created_at: string
  expires_at: string | null
  pack_id: string | null
  campaign?: string | null
  related_entry_id?: number | null
  status: string
  payment_reference?: string
  amount_centavos?: number
  reason?: string
}

interface Account { id: number; email: string }

export interface TokenHistory {
  balance: number
  history: TokenEntry[]
  welcome_credit_pending?: boolean
}

export type TokenAction =
  | { kind: 'top_up'; account_id: number; pack_id: string; payment_reference: string; amount_centavos: number; paid_at: string }
  | { kind: 'gift'; account_id: number; campaign: string; tokens: number; expiry_days: number }
  | { kind: 'reverse'; entry_id: number; reason: string }
  | { kind: 'reassign'; entry_id: number; account_id: number; reason: string }

export interface TokenPreview {
  recipient: Account
  balance: number
  tokens: number
  expires_at: string | null
  confirmation_token: string
  warning: { code: 'similar_top_up'; entries: TokenEntry[] } | null
  grant?: { issued: number; unused: number; spent: number }
  source?: Account
}

export type TokenActionPrice = 'generate_plans' | 'run_current' | 'run_suggested' | 'run_checks'

interface Catalog {
  packs: TokenPack[]
  action_prices: Record<TokenActionPrice, number>
}

export async function tokenCatalog() {
  return (await http.get<Catalog>('/billing/catalog')).data
}

export async function myTokens() {
  return (await http.get<TokenHistory>('/billing/me')).data
}

export interface ManualTokenGrant {
  account_id: number
  tokens: number
  expiry_days: number
}

export async function manualGrantAccount(id: number) {
  return (await http.get<TokenHistory & {
    account: Account
    welcome_credit_eligible: boolean
    welcome_credit_issued: boolean
  }>(`/billing/admin/accounts/${id}`)).data
}

export async function addWelcomeCredit(accountId: number) {
  return (await http.post<{ entry: TokenEntry; balance: number }>(`/billing/admin/accounts/${accountId}/welcome-credit`)).data
}

export async function addManualTokens(payload: ManualTokenGrant & { request_id: string }) {
  return (await http.post<{ entry: TokenEntry; balance: number }>('/billing/admin/manual-grants', payload)).data
}

export async function accountTokens(id: number) {
  return (await http.get<TokenHistory & {
    account: Account
    gift_defaults: { tokens: number; expiry_days: number }
  }>(`/billing/admin/accounts/${id}`)).data
}

export async function previewTokens(action: TokenAction) {
  return (await http.post<TokenPreview>('/billing/admin/preview', action)).data
}

export async function commitTokens(payload: {
  action: TokenAction
  request_id: string
  confirmation_token: string
  acknowledge_repeat: boolean
}) {
  return (await http.post<{ entry: TokenEntry; balance: number }>('/billing/admin/commit', payload)).data
}
