import { useTranslation } from 'react-i18next'
import { formatTrashDeadline } from '../../lib/format'
import type { TokenEntry } from '../../api/localBilling'

export function TokenHistoryTable({ entries, renderAction, showPaymentDetails = Boolean(renderAction) }: {
  entries: TokenEntry[]
  renderAction?: (entry: TokenEntry) => React.ReactNode
  showPaymentDetails?: boolean
}) {
  const { t, i18n } = useTranslation()
  if (entries.length === 0) return <p>{t('token.no_history')}</p>
  return (
    <div className="token-table">
      <table className="table">
        <thead><tr>
          <th scope="col">{t('token.activity')}</th>
          <th scope="col">{t('token.amount')}</th>
          <th scope="col">{t('token.date')}</th>
          <th scope="col">{t('token.expiry')}</th>
          {renderAction && <th scope="col">{t('token.correction')}</th>}
        </tr></thead>
        <tbody>{entries.map((entry) => (
          <tr key={entry.id}>
            <td>
              {t(`token.kind_${entry.kind === 'gift' && !showPaymentDetails ? 'credit' : entry.kind}`, { defaultValue: t('token.adjustment') })}
              {entry.status && <small className="text-secondary"> · {t(`token.status_${entry.status}`, { defaultValue: '' })}</small>}
              {showPaymentDetails && entry.campaign && <div>{entry.campaign}</div>}
              {showPaymentDetails && entry.payment_reference && <div>{entry.payment_reference}</div>}
              {showPaymentDetails && entry.reason && <div>{entry.reason}</div>}
            </td>
            <td>{entry.tokens > 0 ? '+' : ''}{entry.tokens}</td>
            <td><time dateTime={entry.created_at}>{formatTrashDeadline(entry.created_at, i18n.resolvedLanguage)}</time></td>
            <td>{entry.expires_at
              ? <time dateTime={entry.expires_at}>{formatTrashDeadline(entry.expires_at, i18n.resolvedLanguage)}</time>
              : entry.kind === 'welcome_credit' ? t('token.no_expiration') : '—'}</td>
            {renderAction && <td>{renderAction(entry)}</td>}
          </tr>
        ))}</tbody>
      </table>
    </div>
  )
}
