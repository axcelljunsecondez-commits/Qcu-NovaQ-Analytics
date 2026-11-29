import { useMutation } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { addTestGrant, useCredits, type TestGrantKind } from '../../api/credits'

export function CreditPanel() {
  const { t, i18n } = useTranslation()
  const { data, isError, isPending } = useCredits()
  const grant = useMutation({ mutationFn: addTestGrant })
  const grantError = (grant.error as { response?: { data?: { detail?: { code?: string } } } } | null)
    ?.response?.data?.detail?.code

  function requestGrant(kind: TestGrantKind) {
    if (grant.isPending) return
    grant.mutate(kind)
  }

  const date = new Intl.DateTimeFormat(i18n.language === 'tl' ? 'fil-PH' : 'en-PH', {
    dateStyle: 'medium',
    timeStyle: 'short',
  })

  return (
    <section id="credits" className="card" aria-labelledby="credits-title">
      <h2 id="credits-title" className="page-title">{t('credits.title')}</h2>
      {isPending && <p role="status">{t('credits.loading')}</p>}
      {isError && <p role="alert">{t('credits.load_error')}</p>}
      {data?.enabled && <>
        <p role="status"><strong>{t('credits.balance', { count: data.available_credits })}</strong></p>
        <p>{t('credits.local_only')}</p>
        <p>{t('credits.task_prices', data.prices)}</p>
        {data.grants.some((item) => item.remaining > 0) && (
          <ul>
            {data.grants.filter((item) => item.remaining > 0).map((item) => (
              <li key={item.id ?? item.kind}>
                {t(item.expires_at ? 'credits.expiring_grant' : 'credits.grant', {
                  kind: t(`credits.kind.${item.kind}`),
                  count: item.remaining,
                  date: item.expires_at ? date.format(new Date(item.expires_at)) : undefined,
                })}
              </li>
            ))}
          </ul>
        )}
        <div className="action-row">
          <button type="button" className="btn-secondary" disabled={grant.isPending}
            onClick={() => requestGrant('top_up')}>{t('credits.test_top_up')}</button>
          <button type="button" className="btn-secondary" disabled={grant.isPending}
            onClick={() => requestGrant('monthly')}>{t('credits.test_monthly')}</button>
        </div>
        {grant.isPending && <p role="status">{t('credits.adding')}</p>}
        {grant.isError && <p role="alert">{t(grantError === 'monthly_grant_already_active'
          ? 'credits.monthly_active' : 'credits.grant_error')}</p>}
      </>}
    </section>
  )
}
