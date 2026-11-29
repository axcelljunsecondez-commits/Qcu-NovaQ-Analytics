import { Link } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useCredits } from '../../api/credits'

export function TokenBalanceLink() {
  const { t } = useTranslation()
  const balance = useCredits()
  const text = balance.data?.enabled
    ? t('tokens.balance', { count: balance.data.available_credits })
    : t(balance.isError ? 'tokens.balance_unavailable' : 'tokens.balance_loading')

  return (
    <Link className="token-balance-link" to="/tokens">
      <TokenIcon />
      <span aria-live="polite">{text}</span>
    </Link>
  )
}

export function TokenIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
      <ellipse cx="12" cy="5.5" rx="7" ry="3" />
      <path d="M5 5.5v4c0 1.7 3.1 3 7 3s7-1.3 7-3v-4M5 9.5v4c0 1.7 3.1 3 7 3s7-1.3 7-3v-4M5 13.5v4c0 1.7 3.1 3 7 3s7-1.3 7-3v-4" />
    </svg>
  )
}
