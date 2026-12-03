import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { myTokens, ownerTokenGrantsVisible } from '../api/localBilling'
import { useAuth } from '../auth/useAuth'
import { TokenHistoryTable } from '../components/billing/TokenHistoryTable'
import { ApiState } from '../components/ui/ApiState'

export function TokenBalancePage() {
  const { t } = useTranslation()
  const { user } = useAuth()
  const tokens = useQuery({
    queryKey: ['my-tokens', user?.id], queryFn: myTokens, retry: false, gcTime: 0,
  })
  return (
    <div className="token-page">
      <h1 className="page-title">{t('token.title')}</h1>
      {ownerTokenGrantsVisible
        ? <Link to="/contact">{t('token.contact')}</Link>
        : <>
          <p>{t('token.simulation_only')}</p>
          <Link to="/pricing">{t('token.pricing')}</Link>
        </>}
      {tokens.isPending && <ApiState.Loading />}
      {tokens.isError && <ApiState.ErrorState />}
      {tokens.data && <>
        <p role="status"><strong>{t('token.balance', { count: tokens.data.balance })}</strong></p>
        {ownerTokenGrantsVisible && tokens.data.welcome_credit_pending && <p>{t('token.your_welcome_pending')}</p>}
        <section className="card" aria-labelledby="token-history">
          <h2 className="card-title" id="token-history">{t('token.history')}</h2>
          <TokenHistoryTable entries={tokens.data.history} />
        </section>
      </>}
    </div>
  )
}
