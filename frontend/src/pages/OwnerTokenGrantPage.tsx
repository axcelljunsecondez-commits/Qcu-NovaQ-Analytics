import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link, useParams } from 'react-router-dom'
import { addManualTokens, addWelcomeCredit, manualGrantAccount, type ManualTokenGrant } from '../api/localBilling'
import { useAuth } from '../auth/useAuth'
import { TokenHistoryTable } from '../components/billing/TokenHistoryTable'
import { ApiState } from '../components/ui/ApiState'
import { finishTokenAttempt, tokenAttempt, tokenAttemptSlot } from '../lib/localBillingProtocol'

type GrantReview = { kind: 'welcome' } | { kind: 'manual'; grant: ManualTokenGrant }

export function OwnerTokenGrantPage() {
  const { accountId } = useParams()
  const id = Number(accountId)
  return Number.isSafeInteger(id) && id > 0 ? <GrantEditor key={id} id={id} /> : <ApiState.ErrorState />
}

function GrantEditor({ id }: { id: number }) {
  const { t } = useTranslation()
  const { user } = useAuth()
  const queryClient = useQueryClient()
  const accountKey = ['manual-token-account', id]
  const account = useQuery({ queryKey: accountKey, queryFn: () => manualGrantAccount(id), retry: false, gcTime: 0 })
  const [review, setReview] = useState<GrantReview | null>(null)
  const reviewHeading = useRef<HTMLHeadingElement>(null)
  const amount = useRef<HTMLInputElement>(null)
  const welcomeButton = useRef<HTMLButtonElement>(null)
  const submit = useMutation({
    mutationFn: async (change: GrantReview) => {
      if (change.kind === 'welcome') return addWelcomeCredit(id)
      const { grant } = change
      const slot = await tokenAttemptSlot(user?.id, '/billing/admin/manual-grants', grant)
      const requestId = tokenAttempt(slot)
      try {
        const result = await addManualTokens({ ...grant, request_id: requestId })
        finishTokenAttempt(slot, requestId)
        return result
      } catch (error) {
        const response = (error as { response?: { status: number; data?: { detail?: { code?: string } } } }).response
        if (response && [404, 422].includes(response.status)) finishTokenAttempt(slot, requestId)
        throw error
      }
    },
    onSuccess: () => {
      setReview(null)
      void queryClient.invalidateQueries({ queryKey: accountKey })
      void queryClient.invalidateQueries({ queryKey: ['my-tokens'] })
      void queryClient.invalidateQueries({ queryKey: ['users'] })
    },
  })
  const data = account.data
  const welcomeIssued = data?.welcome_credit_issued || submit.data?.entry?.kind === 'welcome_credit'
  const errorCode = (submit.error as { response?: { data?: { detail?: { code?: string } } } } | null)?.response?.data?.detail?.code

  useEffect(() => {
    if (review) reviewHeading.current?.focus()
  }, [review])

  function reviewAmount(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    submit.reset()
    setReview({ kind: 'manual', grant: { account_id: id, tokens: Number(fields.get('tokens')), expiry_days: Number(fields.get('expiry')) } })
  }

  function cancelReview() {
    const trigger = review?.kind === 'welcome' ? welcomeButton : amount
    setReview(null)
    submit.reset()
    requestAnimationFrame(() => trigger.current?.focus())
  }

  return <div className="token-page">
    <Link to="/settings/users">{t('token.back_to_users')}</Link>
    <h1 className="page-title">{t('token.manage')}</h1>
    {account.isPending && <ApiState.Loading />}
    {account.isError && <ApiState.ErrorState />}
    {data && <>
      <p><strong>{data.account.email}</strong> · {t('token.balance', { count: data.balance })}</p>
      {submit.isSuccess && <p className="alert alert-ok" role="status">{t('token.saved')}</p>}
      {submit.isError && <p className="alert alert-error" role="alert">
        {t(errorCode ? `token.error_${errorCode}` : 'token.error_failed', { defaultValue: t('token.error_failed') })}
      </p>}
      {(data.welcome_credit_eligible || welcomeIssued) && <section className="card" aria-labelledby="welcome-credit-heading">
        <h2 id="welcome-credit-heading" className="card-title">{t('token.kind_welcome_credit')}</h2>
        {welcomeIssued ? <p>{t('token.welcome_issued')}</p> : <>
          {data.welcome_credit_pending && <p>{t('token.welcome_pending')}</p>}
          <p>{t('token.welcome_terms')}</p>
          <button type="button" ref={welcomeButton} className="btn-ghost" disabled={Boolean(review) || submit.isPending}
            onClick={() => { submit.reset(); setReview({ kind: 'welcome' }) }}>
            {t('token.welcome_review')}
          </button>
        </>}
      </section>}
      <section className="card" aria-labelledby="grant-heading">
        <h2 id="grant-heading" className="card-title">{t('token.issue')}</h2>
        <form onSubmit={reviewAmount}>
          <fieldset className="token-fields" disabled={Boolean(review) || submit.isPending}>
            <label className="form-field">{t('token.amount')}
              <input ref={amount} name="tokens" type="number" required min={1} max={100000} step={1} />
            </label>
            <label className="form-field">{t('token.expiry_days')}
              <input name="expiry" type="number" required min={1} max={365} step={1} defaultValue={30} />
            </label>
            <div className="form-row">
              <button type="submit" className="btn-primary">{t('token.review')}</button>
            </div>
          </fieldset>
        </form>
      </section>
      {review && <section className="token-review card" aria-labelledby="grant-review-heading">
        <h3 id="grant-review-heading" ref={reviewHeading} tabIndex={-1}>{t('token.review')}</h3>
        <p>{t('token.recipient', { email: data.account.email })}</p>
        <p>{review.kind === 'welcome' ? t('token.welcome_terms') : <>
          {t('token.change', { count: review.grant.tokens })} · {t('token.valid_days', { count: review.grant.expiry_days })}
        </>}</p>
        <div className="form-row">
          <button type="button" className="btn-ghost" disabled={submit.isPending} onClick={cancelReview}>{t('common.cancel')}</button>
          <button type="button" className="btn-primary" disabled={submit.isPending}
            onClick={() => submit.mutate(review)}>{t('token.confirm')}</button>
        </div>
      </section>}
      <section className="card" aria-labelledby="manual-token-history">
        <h2 id="manual-token-history" className="card-title">{t('token.history')}</h2>
        <TokenHistoryTable entries={data.history} />
      </section>
    </>}
  </div>
}
