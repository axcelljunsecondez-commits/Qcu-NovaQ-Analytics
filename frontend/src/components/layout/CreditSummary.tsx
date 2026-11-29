import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useCredits } from '../../api/credits'
import { tokensUiEnabled } from '../../api/tokenPayments'

export function CreditSummary() {
  const { t } = useTranslation()
  const { data } = useCredits()
  if (!data?.enabled) return null

  return (
    <aside className="card" aria-label={t('credits.title')}>
      {!tokensUiEnabled && (
        <Link to="/settings/account#credits">
          <strong aria-live="polite">{t('credits.balance', { count: data.available_credits })}</strong>
        </Link>
      )}
      <p className="form-hint">{t('credits.task_prices', data.prices)}</p>
    </aside>
  )
}
