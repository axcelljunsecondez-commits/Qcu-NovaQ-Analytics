import { useEffect, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useCredits } from '../api/credits'
import {
  createTokenOrder, reconcileTokenOrder, simulateTokenOrder, useTokenHistory, useTokenOrder,
  type PaymentStatus, type TokenOrder,
} from '../api/tokenPayments'
import { useAuth } from '../auth/useAuth'
import { ConfirmDialog } from '../components/ui/ConfirmDialog'

const SIMULATED_OUTCOMES = ['paid', 'pending', 'cancelled'] as const
const ORDER_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function hostedCheckoutUrl(rawUrl: string | null) {
  if (!rawUrl) return null
  try {
    const url = new URL(rawUrl)
    return url.origin === 'https://checkout.paymongo.com' && !url.username && !url.password ? url.href : null
  } catch {
    return null
  }
}

export function TokensPage() {
  const { user } = useAuth()
  return <TokenWallet key={user?.id ?? 'signed-out'} accountId={user?.id} />
}

function TokenWallet({ accountId }: { accountId: number | undefined }) {
  const { t, i18n } = useTranslation()
  const client = useQueryClient()
  const [params, setParams] = useSearchParams()
  const [outcome, setOutcome] = useState<PaymentStatus>('paid')
  const [confirm, setConfirm] = useState(false)
  const topup = useRef<HTMLButtonElement>(null)
  const [cursorStack, setCursorStack] = useState<(string | null)[]>([null])
  const cursor = cursorStack[cursorStack.length - 1]
  const balance = useCredits()
  const history = useTokenHistory(cursor)
  const selected = params.get('order')
  const orderId = selected && ORDER_ID.test(selected) ? selected : null
  const orderQuery = useTokenOrder(orderId)
  const order = orderQuery.data
  const status = order?.status
  const formatterLocale = i18n.language === 'tl' ? 'fil-PH' : 'en-PH'
  const date = new Intl.DateTimeFormat(formatterLocale, { dateStyle: 'medium', timeStyle: 'short' })
  const price = new Intl.NumberFormat(formatterLocale, { style: 'currency', currency: 'PHP' })

  useEffect(() => {
    if (!orderId || !status || status === 'pending') return
    void client.invalidateQueries({ queryKey: ['credits', accountId] })
    void client.invalidateQueries({ queryKey: ['token-history', accountId] })
  }, [accountId, client, orderId, status])

  function acceptOrder(next: TokenOrder) {
    if (client.getQueryData<{ id: number }>(['me'])?.id !== accountId) return false
    client.setQueryData(['token-order', accountId, next.id], next)
    void client.invalidateQueries({ queryKey: ['token-history', accountId] })
    setCursorStack([null])
    setParams({ order: next.id })
    return true
  }

  const checkout = useMutation({
    mutationFn: createTokenOrder,
    onSuccess: (next) => {
      if (!acceptOrder(next)) return
      const redirect = next.status === 'pending' && next.mode === 'paymongo_test'
        ? hostedCheckoutUrl(next.checkout_url) : null
      if (redirect) window.location.assign(redirect)
    },
  })
  const update = useMutation({
    mutationFn: ({ id, mode, result }: { id: string; mode: TokenOrder['mode']; result: PaymentStatus }) =>
      mode === 'simulator' ? simulateTokenOrder(id, result) : reconcileTokenOrder(id),
    onSuccess: acceptOrder,
  })
  const redirect = order?.mode === 'paymongo_test' ? hostedCheckoutUrl(order.checkout_url) : null

  function openOrder(id: string) {
    checkout.reset()
    update.reset()
    setParams({ order: id })
  }

  function closeConfirm() {
    setConfirm(false)
    requestAnimationFrame(() => topup.current?.focus())
  }

  return (
    <div className="page-stack token-wallet">
      <h1 className="page-title">{t('tokens.title')}</h1>
      <section className="card token-topup" aria-labelledby="tokens-topup">
        <div>
          <h2 id="tokens-topup" className="section-title">{t('tokens.top_up')}</h2>
          <p>{t('tokens.package')}</p>
          <p className="form-hint">{t('tokens.test_mode')}</p>
        </div>
        <button ref={topup} type="button" className="btn-primary"
          disabled={checkout.isPending || (!!orderId && orderQuery.isPending) || order?.status === 'pending'}
          aria-busy={checkout.isPending}
          onClick={() => setConfirm(true)}>
          {t(checkout.isPending ? 'tokens.opening' : 'tokens.pay_gcash')}
        </button>
      </section>
      {confirm && <ConfirmDialog
        title={t('tokens.top_up')}
        message={t('tokens.package')}
        confirmLabel={t('tokens.continue_checkout')}
        cancelLabel={t('common.cancel')}
        onCancel={closeConfirm}
        onConfirm={() => { closeConfirm(); update.reset(); checkout.mutate() }}
      />}
      {checkout.isError && <p className="alert alert-error" role="alert">{t('tokens.checkout_error')}</p>}
      {(selected && (!orderId || orderQuery.isError)) && (
        <div className="alert alert-error token-order-actions">
          <p role="alert">{t('tokens.order_load_error')}</p>
          {orderId && <button className="btn-secondary" type="button" onClick={() => void orderQuery.refetch()}>{t('tokens.retry')}</button>}
        </div>
      )}
      {orderId && orderQuery.isPending && <p role="status">{t('tokens.loading_order')}</p>}
      {order && (
        <section className="card page-stack" aria-label={t('tokens.current_order')}>
          <div className="token-order-title" role="status">
            <h2 className="section-title">{t(`tokens.status.${order.status}`)}</h2>
            <span>{price.format(order.amount_minor / 100)}</span>
          </div>
          <p className="form-hint">{t('tokens.reference', { reference: order.reference })}</p>
          {order.status === 'paid' && <p>{t('tokens.paid_tokens', { count: order.credits })}</p>}
          {order.status === 'pending' && (
            <div className="token-order-actions">
              {order.mode === 'simulator' ? (
                <label className="form-field">{t('tokens.test_result')}
                  <select value={outcome} onChange={(event) => setOutcome(event.target.value as PaymentStatus)}>
                    {SIMULATED_OUTCOMES.map((value) => (
                      <option key={value} value={value}>{t(`tokens.simulation.${value}`)}</option>
                    ))}
                  </select>
                </label>
              ) : redirect ? <a className="btn-secondary" href={redirect}>{t('tokens.resume_checkout')}</a> : null}
              <button type="button" className="btn-secondary" disabled={update.isPending}
                aria-busy={update.isPending} onClick={() => update.mutate({ id: order.id, mode: order.mode, result: outcome })}>
                {t(order.mode === 'simulator' ? 'tokens.simulate_payment' : 'tokens.check_payment')}
              </button>
            </div>
          )}
          {order.status === 'pending' && order.mode === 'paymongo_test' && !redirect && (
            <p className="form-hint">{t('tokens.checkout_recovery')}</p>
          )}
          {update.isError && <p role="alert" className="alert alert-error">{t('tokens.update_error')}</p>}
        </section>
      )}
      <section className="card" aria-labelledby="tokens-history">
        <h2 id="tokens-history" className="section-title">{t('tokens.history')}</h2>
        {!balance.data && balance.isError && <p role="alert">{t('tokens.balance_unavailable')}</p>}
        {history.isPending && <p role="status">{t('tokens.history_loading')}</p>}
        {history.isError && (
          <div className="token-order-actions">
            <p role="alert">{t('tokens.history_error')}</p>
            <button type="button" className="btn-secondary" onClick={() => void history.refetch()}>{t('tokens.retry')}</button>
          </div>
        )}
        {history.data && (history.data.entries.length ? (
          <ul className="token-history">
            {history.data.entries.map((entry) => (
              <li key={entry.id} className="token-history-row">
                <div>
                  <strong>{t(`tokens.kind.${entry.kind}`)}</strong>
                  <p className="form-hint">{date.format(new Date(entry.occurred_at))}
                    {entry.amount_minor !== null && ` · ${price.format(entry.amount_minor / 100)}`}
                  </p>
                  {entry.expires_at && <p className="form-hint">{t('tokens.expiry', { date: date.format(new Date(entry.expires_at)) })}</p>}
                  {entry.reference && <p className="form-hint">{t('tokens.reference', { reference: entry.reference })}</p>}
                  {entry.order_id && entry.status === 'pending' && (
                    <button className="btn-ghost" type="button" onClick={() => openOrder(entry.order_id!)}>{t('tokens.view_order')}</button>
                  )}
                </div>
                <div className="token-history-amount">
                  <strong>{t('tokens.change', { value: entry.tokens_change > 0 ? `+${entry.tokens_change}` : entry.tokens_change })}</strong>
                  <p className="form-hint">{t(`tokens.status.${entry.status}`)}</p>
                </div>
              </li>
            ))}
          </ul>
        ) : <p>{t('tokens.history_empty')}</p>)}
        {(cursor !== null || history.data?.next_cursor) && (
          <div className="token-order-actions">
            <button type="button" className="btn-secondary" disabled={cursor === null}
              onClick={() => setCursorStack((stack) => stack.slice(0, -1))}>{t('tokens.previous_page')}</button>
            <button type="button" className="btn-secondary" disabled={!history.data?.next_cursor}
              onClick={() => { const next = history.data?.next_cursor; if (next) setCursorStack((stack) => [...stack, next]) }}>
              {t('tokens.next_page')}
            </button>
          </div>
        )}
      </section>
    </div>
  )
}
