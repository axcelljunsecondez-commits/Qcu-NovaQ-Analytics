import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link, useParams } from 'react-router-dom'
import { addManualTokens, manualGrantAccount, type ManualTokenGrant } from '../api/localBilling'
import { useAuth } from '../auth/useAuth'
import { TokenHistoryTable } from '../components/billing/TokenHistoryTable'
import { ApiState } from '../components/ui/ApiState'
import { finishTokenAttempt, tokenAttempt, tokenAttemptSlot } from '../lib/localBillingProtocol'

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
  const [review, setReview] = useState<ManualTokenGrant | null>(null)
  const reviewHeading = useRef<HTMLHeadingElement>(null)
  const amount = useRef<HTMLInputElement>(null)
  const submit = useMutation({
    mutationFn: async (grant: ManualTokenGrant) => {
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
    },
  })
  const data = account.data
  const errorCode = (submit.error as { response?: { data?: { detail?: { code?: string } } } } | null)?.response?.data?.detail?.code

  useEffect(() => {
    if (review) reviewHeading.current?.focus()
  }, [review])

  function reviewAmount(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const fields = new FormData(event.currentTarget)
    submit.reset()
    setReview({ account_id: id, tokens: Number(fields.get('tokens')), expiry_days: Number(fields.get('expiry')) })
  }

  function cancelReview() {
    setReview(null)
    submit.reset()
    requestAnimationFrame(() => amount.current?.focus())
  }

  return <div className="token-page">
    <Link to="/settings/users">{t('token.back_to_users')}</Link>
    <h1 className="page-title">{t('token.manage')}</h1>
    {account.isPending && <ApiState.Loading />}
    {account.isError && <ApiState.ErrorState />}
    {data && <>
      <p><strong>{data.account.email}</strong> · {t('token.balance', { count: data.balance })}</p>
      <section className="card" aria-labelledby="grant-heading">
        <h2 id="grant-heading" className="card-title">{t('token.issue')}</h2>
        {submit.isSuccess && <p className="alert alert-ok" role="status">{t('token.saved')}</p>}
        {submit.isError && <p className="alert alert-error" role="alert">
          {t(errorCode ? `token.error_${errorCode}` : 'token.error_failed', { defaultValue: t('token.error_failed') })}
        </p>}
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
        {review && <section className="token-review" aria-labelledby="grant-review-heading">
          <h3 id="grant-review-heading" ref={reviewHeading} tabIndex={-1}>{t('token.review')}</h3>
          <p>{t('token.recipient', { email: data.account.email })}</p>
          <p>{t('token.change', { count: review.tokens })} · {t('token.valid_days', { count: review.expiry_days })}</p>
          <div className="form-row">
            <button type="button" className="btn-ghost" disabled={submit.isPending} onClick={cancelReview}>{t('common.cancel')}</button>
            <button type="button" className="btn-primary" disabled={submit.isPending}
              onClick={() => submit.mutate(review)}>{t('token.confirm')}</button>
          </div>
        </section>}
      </section>
      <section className="card" aria-labelledby="manual-token-history">
        <h2 id="manual-token-history" className="card-title">{t('token.history')}</h2>
        <TokenHistoryTable entries={data.history} />
      </section>
    </>}
  </div>
}
