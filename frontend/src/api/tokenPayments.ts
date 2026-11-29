import { useQuery } from '@tanstack/react-query'
import { useAuth } from '../auth/useAuth'
import { http } from '../lib/http'
import { tokensUiEnabled } from '../lib/creditProtocol'

export { tokensUiEnabled }

export type PaymentStatus = 'pending' | 'paid' | 'failed' | 'expired' | 'cancelled'
export type PaymentMode = 'simulator' | 'paymongo_test'

export interface TokenOrder {
  id: string
  mode: PaymentMode
  amount_minor: number
  currency: 'PHP'
  credits: number
  status: PaymentStatus
  checkout_url: string | null
  reference: string
  created_at: string
  expires_at?: string | null
}

export interface TokenEntry {
  id: string
  kind: 'trial' | 'top_up' | 'monthly' | 'spend' | 'expiry'
  status: PaymentStatus | 'completed' | 'expired'
  occurred_at: string
  tokens_change: number
  amount_minor: number | null
  currency: 'PHP' | null
  reference: string | null
  order_id: string | null
  expires_at: string | null
}

export function useTokenHistory(cursor: string | null) {
  const { user } = useAuth()
  return useQuery({
    queryKey: ['token-history', user?.id, cursor],
    queryFn: async () => (await http.get<{ entries: TokenEntry[]; next_cursor: string | null }>(
      '/billing/history', { params: { cursor: cursor ?? undefined } },
    )).data,
    enabled: tokensUiEnabled && !!user,
    retry: false,
  })
}

export function useTokenOrder(id: string | null) {
  const { user } = useAuth()
  return useQuery({
    queryKey: ['token-order', user?.id, id],
    queryFn: async () => (await http.get<TokenOrder>(`/billing/orders/${encodeURIComponent(id ?? '')}`)).data,
    enabled: tokensUiEnabled && !!user && id !== null,
    retry: false,
    refetchInterval: (query) => query.state.data?.status === 'pending' ? 4000 : false,
  })
}

export async function createTokenOrder() {
  return (await http.post<TokenOrder>('/billing/orders', {})).data
}

export async function simulateTokenOrder(id: string, outcome: PaymentStatus) {
  return (await http.post<TokenOrder>(`/billing/orders/${encodeURIComponent(id)}/simulate`, { outcome })).data
}

export async function reconcileTokenOrder(id: string) {
  return (await http.post<TokenOrder>(`/billing/orders/${encodeURIComponent(id)}/reconcile`)).data
}
