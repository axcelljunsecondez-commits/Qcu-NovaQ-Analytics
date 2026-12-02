import axios from 'axios'
import i18n from 'i18next'
import { queryClient } from './queryClient'
import { getCsrfToken } from './csrf'
import { finishTokenAttempt, isTokenAction, localBillingVisible, tokenAttempt, tokenAttemptSlot } from './localBillingProtocol'

declare module 'axios' {
  interface AxiosRequestConfig {
    tokenAttemptSlot?: string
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
  if (localBillingVisible && config.url && isTokenAction(method, config.url) && !config.headers.has('Idempotency-Key')) {
    const account = queryClient.getQueryData<{ id: number }>(['me'])
    config.tokenAttemptSlot = await tokenAttemptSlot(account?.id, config.url, config.data)
    config.headers.set('Idempotency-Key', tokenAttempt(config.tokenAttemptSlot))
  }
  return config
})

http.interceptors.response.use(
  (response) => {
    if (localBillingVisible && isTokenAction(response.config.method, response.config.url)) {
      finishTokenAttempt(response.config.tokenAttemptSlot, response.config.headers.get('Idempotency-Key'))
      void queryClient.invalidateQueries({ queryKey: ['my-tokens'] })
    }
    return response
  },
  (error: unknown) => {
    const status = (error as { response?: { status?: number } }).response?.status
    const url = (error as { config?: { url?: string } }).config?.url ?? ''
    if (status === 401 && !url.includes('/auth/me')) {
      void queryClient.invalidateQueries({ queryKey: ['me'] })
    }
    if (localBillingVisible && axios.isAxiosError<{
      detail?: string | { code?: string; available_credits?: number; required_credits?: number }
    }>(error) && isTokenAction(error.config?.method, url)) {
      const data = error.response?.data
      const detail = typeof data?.detail === 'object' ? data.detail : undefined
      const retryable = status == null || status >= 500 || [401, 403, 408, 425, 429].includes(status)
        || detail?.code === 'billing_write_conflict'
      if (!retryable) {
        finishTokenAttempt(error.config?.tokenAttemptSlot, error.config?.headers.get('Idempotency-Key'))
      }
      if (data && detail?.code === 'insufficient_credits') {
        void queryClient.invalidateQueries({ queryKey: ['my-tokens'] })
        data.detail = i18n.t('token.insufficient', { available: detail.available_credits, required: detail.required_credits })
      } else if (data && detail?.code === 'billing_write_conflict') {
        data.detail = i18n.t('token.error_billing_write_conflict')
      } else if (data && detail?.code === 'credit_idempotency_conflict') {
        data.detail = i18n.t('token.error_credit_idempotency_conflict')
      } else if (data && detail?.code === 'credit_already_settled') {
        void queryClient.invalidateQueries({ queryKey: ['my-tokens'] })
        data.detail = i18n.t('token.error_credit_already_settled')
      }
    }
    return Promise.reject(error)
  },
)
