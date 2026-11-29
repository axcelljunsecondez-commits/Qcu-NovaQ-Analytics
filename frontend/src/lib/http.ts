import axios from 'axios'
import i18n from 'i18next'
import { queryClient } from './queryClient'
import { getCsrfToken } from './csrf'
import { clearCreditAttempt, creditAttemptSlot, getCreditAttempt, isCreditMutation, localCreditsEnabled, tokensUiEnabled } from './creditProtocol'

declare module 'axios' {
  interface AxiosRequestConfig {
    creditAttemptSlot?: string
    creditContext?: string
  }
}

export const http = axios.create({
  baseURL: '/api',
  withCredentials: true,
})

http.interceptors.request.use(async (config) => {
  const method = (config.method ?? 'get').toUpperCase()
  if (method !== 'GET') {
    const csrf = getCsrfToken()
    if (csrf) {
      config.headers['X-CSRF-Token'] = csrf
    }
  }
  if (localCreditsEnabled && config.url && isCreditMutation(method, config.url) && !config.headers.has('Idempotency-Key')) {
    const account = queryClient.getQueryData<{ id: number }>(['me'])
    const slot = await creditAttemptSlot(account?.id, config.url, config.data, config.creditContext)
    config.creditAttemptSlot = slot
    config.headers.set('Idempotency-Key', getCreditAttempt(slot))
  }
  return config
})

http.interceptors.response.use(
  (response) => {
    if (localCreditsEnabled && isCreditMutation(response.config.method, response.config.url)) {
      clearCreditAttempt(response.config.creditAttemptSlot, response.config.headers.get('Idempotency-Key'))
      void queryClient.invalidateQueries({ queryKey: ['credits'] })
    }
    return response
  },
  (error: unknown) => {
    const status = (error as { response?: { status?: number } }).response?.status
    const url = (error as { config?: { url?: string } }).config?.url ?? ''
    if (status === 401 && !url.includes('/auth/me')) {
      void queryClient.invalidateQueries({ queryKey: ['me'] })
    }
    if (localCreditsEnabled && axios.isAxiosError<{
      detail?: string | { code?: string; available_credits?: number; required_credits?: number }
    }>(error) && isCreditMutation(error.config?.method, url)) {
      const data = error.response?.data
      const detail = typeof data?.detail === 'object' ? data.detail : undefined
      const responseCouldNotSettle = status === undefined || status >= 500
        || [401, 403, 408, 425, 429].includes(status) || detail?.code === 'credit_request_in_progress'
      if (!responseCouldNotSettle) {
        clearCreditAttempt(error.config?.creditAttemptSlot, error.config?.headers.get('Idempotency-Key'))
      }
      if (!data) return Promise.reject(error)
      if (detail?.code === 'insufficient_credits') {
        void queryClient.invalidateQueries({ queryKey: ['credits'] })
        data.detail = i18n.t(tokensUiEnabled ? 'tokens.insufficient' : 'credits.insufficient', {
          available: detail.available_credits,
          required: detail.required_credits,
        })
      } else if (detail?.code === 'credit_request_in_progress') {
        data.detail = i18n.t('credits.in_progress')
      } else if (detail?.code === 'credit_idempotency_conflict') {
        data.detail = i18n.t('credits.conflict')
      } else if (detail?.code === 'verified_email_required') {
        data.detail = i18n.t('credits.verify_email')
      }
    }
    return Promise.reject(error)
  },
)
