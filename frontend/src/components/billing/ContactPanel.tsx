import { useTranslation } from 'react-i18next'

export function ContactPanel() {
  const { t } = useTranslation()
  return <>
    <p>{t('token.contact_support')}</p>
    <div className="form-row">
      <a className="btn-ghost" href="mailto:billing@novaq.site">billing@novaq.site</a>
      <a className="btn-ghost" href="https://www.facebook.com/novaq.site">{t('token.contact_facebook')}</a>
    </div>
  </>
}
