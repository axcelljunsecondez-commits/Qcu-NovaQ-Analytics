import { useTranslation } from 'react-i18next'
import { ContactPanel } from '../components/billing/ContactPanel'

export function ContactPage() {
  const { t } = useTranslation()
  return <div className="token-page">
    <h1 className="page-title">{t('token.contact')}</h1>
    <div className="card"><ContactPanel /></div>
  </div>
}
