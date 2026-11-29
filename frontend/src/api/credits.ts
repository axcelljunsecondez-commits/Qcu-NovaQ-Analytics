import { useQuery } from '@tanstack/react-query'
import { useAuth } from '../auth/useAuth'
import { http } from '../lib/http'

import { localCreditsEnabled } from '../lib/creditProtocol'

export { localCreditsEnabled }

export type TestGrantKind = 'top_up' | 'monthly'

export interface CreditSnapshot {
  enabled: boolean
  available_credits: number
  prices: {
    generate_plans: number
    run_current: number
    run_suggested: number
    run_checks: number
  }
  grants: {
    id: number | null
    kind: 'trial' | TestGrantKind
    remaining: number
    expires_at: string | null
  }[]
}

export function useCredits() {
  const { user } = useAuth()
  return useQuery({
    queryKey: ['credits', user?.id],
    queryFn: async () => (await http.get<CreditSnapshot>('/billing/credits')).data,
    enabled: localCreditsEnabled && user !== null && user !== undefined,
    retry: false,
  })
}

export async function addTestGrant(kind: TestGrantKind) {
  const response = await http.post<CreditSnapshot>('/billing/test-grants', { kind })
  return response.data
}
