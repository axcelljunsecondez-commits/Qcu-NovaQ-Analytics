import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link, useParams } from 'react-router-dom'
import { accountTokens, commitTokens, previewTokens, tokenCatalog, type TokenAction, type TokenEntry, type TokenPreview } from '../api/localBilling'
import { listUsers } from '../api/users'
import { TokenHistoryTable } from '../components/billing/TokenHistoryTable'
import { ApiState } from '../components/ui/ApiState'
import { formatTrashDeadline } from '../lib/format'

interface Review {
  action: TokenAction
  preview: TokenPreview
  requestId: string
}

function failureDetails(error: unknown) {
  const response = (error as { response?: { status: number; data?: { detail?: {
    code?: string; account?: { email: string }; entry?: TokenEntry
  } } } }).response
  const details = response?.data?.detail
  const code = details?.code
  return { ...details, code: code && /^[a-z_]+$/.test(code) ? code : (response?.status === 409 ? 'conflict' : 'failed') }
}

export function AdminTokensPage() {
  const { accountId } = useParams()
  const id = Number(accountId)
  return Number.isSafeInteger(id) && id > 0 ? <AccountTokenEditor key={id} id={id} /> : <ApiState.ErrorState />
}

function AccountTokenEditor({ id }: { id: number }) {
  const { t, i18n } = useTranslation()
  const client = useQueryClient()
  const [issueKind, setIssueKind] = useState<'top_up' | 'gift'>('top_up')
  const [correction, setCorrection] = useState<{ entry: TokenEntry; kind: 'reverse' | 'reassign' } | null>(null)
  const [review, setReview] = useState<Review | null>(null)
  const [acknowledged, setAcknowledged] = useState(false)
  const [message, setMessage] = useState('')
  const reviewHeading = useRef<HTMLHeadingElement>(null)
  const editorHeading = useRef<HTMLHeadingElement>(null)
  const account = useQuery({
    queryKey: ['account-tokens', id], queryFn: () => accountTokens(id), retry: false, gcTime: 0,
  })
  const catalog = useQuery({ queryKey: ['token-catalog'], queryFn: tokenCatalog, retry: false })
  const users = useQuery({ queryKey: ['users'], queryFn: listUsers, enabled: correction?.kind === 'reassign' })
  const preview = useMutation({
    mutationFn: async (action: TokenAction) => ({ action, preview: await previewTokens(action) }),
    onSuccess: (value) => {
      setReview({ ...value, requestId: crypto.randomUUID() })
      setAcknowledged(false)
    },
  })
  const commit = useMutation({
    mutationFn: commitTokens,
    onSuccess: () => {
      setMessage(t('token.saved'))
      setReview(null)
      setCorrection(null)
      preview.reset()
      void client.invalidateQueries({ queryKey: ['account-tokens'] })
      void client.invalidateQueries({ queryKey: ['my-tokens'] })
    },
  })
  const busy = preview.isPending || commit.isPending
  const error = commit.error ?? preview.error
  const failure = error ? failureDetails(error) : null
  const data = account.data
  const topUp = review?.action.kind === 'top_up' ? review.action : null
  const packName = catalog.data?.packs.find((pack) => pack.id === topUp?.pack_id)?.name
  useEffect(() => {
    if (review) reviewHeading.current?.focus()
  }, [review])
  useEffect(() => {
    if (correction) editorHeading.current?.focus()
  }, [correction])

  function resetReview() {
    setReview(null)
    setAcknowledged(false)
    setMessage('')
    preview.reset()
    commit.reset()
  }

  function startCorrection(entry: TokenEntry, kind: 'reverse' | 'reassign') {
    resetReview()
    setCorrection({ entry, kind })
  }

  function submitPreview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = new FormData(event.currentTarget)
    resetReview()
    const input = (name: string) => String(form.get(name) ?? '').trim()
    if (correction) {
      const details = { entry_id: correction.entry.id, reason: input('reason') }
      preview.mutate(correction.kind === 'reverse'
        ? { kind: 'reverse', ...details }
        : { kind: 'reassign', account_id: Number(input('destination')), ...details })
      return
    }
    if (issueKind === 'gift') {
      preview.mutate({
        kind: 'gift', account_id: id, campaign: input('campaign'),
        tokens: Number(input('tokens')), expiry_days: Number(input('expiry')),
      })
      return
    }
    const [whole, fraction = ''] = input('amount').split('.')
    preview.mutate({
      kind: 'top_up', account_id: id, pack_id: input('pack'),
      payment_reference: input('reference'), amount_centavos: Number(whole) * 100 + Number(fraction.padEnd(2, '0')),
      paid_at: new Date(input('paidAt')).toISOString(),
    })
  }

  function submitCommit() {
    if (!review || busy) return
    commit.mutate({
      action: review.action, request_id: review.requestId, confirmation_token: review.preview.confirmation_token,
      acknowledge_repeat: acknowledged,
    })
  }

  return (
    <div className="token-page">
      <Link to="/settings/users">{t('token.back_to_users')}</Link>
      <h1 className="page-title">{t('token.manage')}</h1>
      <p>{t('token.simulation_only')}</p>
      {(account.isPending || catalog.isPending) && <ApiState.Loading />}
      {(account.isError || catalog.isError) && <ApiState.ErrorState />}
      {data && catalog.data && <>
        <p><strong>{data.account.email}</strong> · {t('token.balance', { count: data.balance })}</p>
        <section className="card" aria-labelledby="token-edit-heading">
          <h2 className="card-title" id="token-edit-heading" ref={editorHeading} tabIndex={-1}>{t(correction ? `token.${correction.kind}` : 'token.issue')}</h2>
          {message && <p role="status" className="alert alert-ok">{message}</p>}
          {failure && <div role="alert" className="alert alert-error">
            <p>{t(`token.error_${failure.code}`, { defaultValue: t('token.error_failed') })}</p>
            {failure.code === 'payment_reference_used' && failure.account && failure.entry &&
              <p>{t('token.duplicate_details', {
                email: failure.account.email, date: formatTrashDeadline(failure.entry.created_at, i18n.resolvedLanguage),
                status: t(`token.status_${failure.entry.status}`, { defaultValue: '' }),
              })}</p>}
          </div>}
          <form key={correction ? `${correction.kind}-${correction.entry.id}` : issueKind} onSubmit={submitPreview}>
            <fieldset disabled={busy || Boolean(review)} className="token-fields">
              {correction ? <>
                {correction.kind === 'reassign' && <label className="form-field">
                  {t('token.destination')}
                  <select name="destination" required defaultValue="">
                    <option value="" disabled>{t('token.select_account')}</option>
                    {(users.data?.users ?? []).filter((user) => user.id !== id && user.active && user.email_verified)
                      .map((user) => <option key={user.id} value={user.id}>{user.email}</option>)}
                  </select>
                </label>}
                <label className="form-field">{t('token.reason')}<input name="reason" required maxLength={500} /></label>
              </> : <>
                <label className="form-field">{t('token.entry_type')}
                  <select value={issueKind} onChange={(event) => {
                    resetReview()
                    setIssueKind(event.target.value === 'gift' ? 'gift' : 'top_up')
                  }}>
                    <option value="top_up">{t('token.kind_top_up')}</option>
                    <option value="gift">{t('token.kind_gift')}</option>
                  </select>
                </label>
                {issueKind === 'top_up' ? <>
                  <label className="form-field">{t('token.pack')}
                    <select name="pack" required>
                      {catalog.data.packs.map((pack) => <option key={pack.id} value={pack.id}>
                        {pack.name} · ₱{pack.price_centavos / 100} · {t('token.pack_tokens', { count: pack.tokens })}
                      </option>)}
                    </select>
                  </label>
                  <label className="form-field">{t('token.reference')}
                    <input name="reference" required minLength={3} maxLength={96} autoComplete="off" />
                  </label>
                  <label className="form-field">{t('token.payment_amount')}<input name="amount" required inputMode="decimal" pattern="[0-9]{1,5}(\.[0-9]{1,2})?" /></label>
                  <label className="form-field">{t('token.paid_at')}<input name="paidAt" type="datetime-local" required /></label>
                </> : <>
                  <label className="form-field">{t('token.campaign')}<input name="campaign" required maxLength={100} /></label>
                  <label className="form-field">{t('token.amount')}<input name="tokens" type="number" required min={1} max={100000} defaultValue={data.gift_defaults.tokens} /></label>
                  <label className="form-field">{t('token.expiry_days')}<input name="expiry" type="number" required min={1} max={365} defaultValue={data.gift_defaults.expiry_days} /></label>
                </>}
              </>}
              <div className="form-row">
                <button className="btn-primary" type="submit">{t('token.review')}</button>
                {correction && <button className="btn-ghost" type="button" onClick={() => { resetReview(); setCorrection(null) }}>
                  {t('common.cancel')}
                </button>}
              </div>
            </fieldset>
          </form>
          {review && <section className="token-review" aria-labelledby="token-review-heading" role="region">
            <h3 id="token-review-heading" ref={reviewHeading} tabIndex={-1}>{t('token.review')}</h3>
            <p>{t('token.recipient', { email: review.preview.recipient.email })}</p>
            {review.preview.source && <p>{t('token.source', { email: review.preview.source.email })}</p>}
            {topUp && <p>{t('token.payment_summary', {
              pack: packName, amount: topUp.amount_centavos / 100, reference: topUp.payment_reference,
            })}</p>}
            <p>{t('token.balance', { count: review.preview.balance })} · {t('token.change', { count: review.preview.tokens })}</p>
            {review.preview.expires_at && <p>{t('token.expires', {
              date: formatTrashDeadline(review.preview.expires_at, i18n.resolvedLanguage),
            })}</p>}
            {review.preview.grant && <p>{t('token.grant_summary', review.preview.grant)}</p>}
            {review.preview.warning && <>
              <p role="alert">{t('token.repeat_warning')}</p>
              <TokenHistoryTable entries={review.preview.warning.entries} showPaymentDetails />
              <label className="form-row"><input type="checkbox" checked={acknowledged} disabled={busy}
                onChange={(event) => setAcknowledged(event.target.checked)} /> {t('token.repeat_confirm')}</label>
            </>}
            <div className="form-row">
              <button className="btn-ghost" type="button" onClick={resetReview} disabled={busy}>{t('common.cancel')}</button>
              <button className="btn-primary" type="button"
                disabled={busy || Boolean(review.preview.warning && !acknowledged) || failure?.code === 'confirmation_stale'}
                onClick={submitCommit}>{t('token.confirm')}</button>
            </div>
          </section>}
        </section>
        <section className="card" aria-labelledby="admin-token-history">
          <h2 className="card-title" id="admin-token-history">{t('token.history')}</h2>
          <TokenHistoryTable entries={data.history} renderAction={(entry) =>
            ['top_up', 'reassigned_in'].includes(entry.kind) && entry.status === 'active' && <div className="form-row">
              <button type="button" className="btn-ghost" disabled={busy || Boolean(review)} onClick={() => startCorrection(entry, 'reverse')}>{t('token.reverse')}</button>
              <button type="button" className="btn-ghost" disabled={busy || Boolean(review)} onClick={() => startCorrection(entry, 'reassign')}>{t('token.reassign')}</button>
            </div>
          } />
        </section>
      </>}
    </div>
  )
}
