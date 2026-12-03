import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { useAuth } from '../auth/useAuth'

export function NotFoundPage() {
  const { t } = useTranslation()
  const { user } = useAuth()

  return (
    <div className="page-stack">
      <header className="page-header">
        <div>
          <h1 className="page-title">{t('not_found.title')}</h1>
          <p>{t('not_found.description')}</p>
        </div>
      </header>
      <div className="btnrow">
        {user && <Link className="btn-primary" to="/analyses">{t('home.go_to_analyses')}</Link>}
        <Link className={user ? 'btn-ghost' : 'btn-primary'} to="/">{t('not_found.home')}</Link>
        {!user && <Link className="btn-ghost" to="/help">{t('not_found.help')}</Link>}
      </div>
    </div>
  )
}
