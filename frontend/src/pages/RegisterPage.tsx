import { usePageContent } from '../lib/useContentEntrance'
import { headingText } from '../lib/headingText'
import { useEffect, useState, type FormEvent } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { register, resendVerification } from '../api/auth'
import { apiErrorCode } from '../auth/fragmentToken'
import { rememberIntent } from '../auth/intent'
import { TermsCheckbox } from '../auth/TermsCheckbox'
import { TERMS_VERSION } from '../auth/termsVersion'
import { LanguageSelect } from '../components/layout/LanguageSelect'

export function RegisterPage() {
  const contentRef = usePageContent<HTMLDivElement>(undefined, { animate: false })
  const { t } = useTranslation()
  const [params] = useSearchParams()
  const resend = params.get('mode') === 'resend'
  const next = params.get('next')
  // Kept for this browser tab so sign-in after email verification continues to it.
  useEffect(() => rememberIntent(next), [next])
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [confirm, setConfirm] = useState('')
  const [acceptedTerms, setAcceptedTerms] = useState(false)
  const [sent, setSent] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [submitting, setSubmitting] = useState(false)

  async function submit(event: FormEvent) {
    event.preventDefault()
    setError(null)
    if (!resend && password !== confirm) {
      setError(t('account.password_mismatch'))
      return
    }
    if (!resend && !acceptedTerms) {
      setError(t('auth.terms_required'))
      return
    }
    setSubmitting(true)
    try {
      if (resend) await resendVerification(email)
      else await register(email, password, TERMS_VERSION)
      setSent(true)
    } catch (err) {
      const code = apiErrorCode(err)
      setError(t(code === 'terms_version_mismatch' ? 'auth.terms_version_mismatch' : 'auth.registration_failed'))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="login-page" ref={contentRef} tabIndex={-1}><div className="card login-card">
      <LanguageSelect />
      <h1 lang="en" className="login-title">{headingText(t, resend ? 'auth.resend_title' : 'auth.register_title')}</h1>
      {sent ? <div className="alert alert-ok">{t('auth.verification_sent')}</div> : (
        <form onSubmit={submit}>
          <div className="form-field"><label htmlFor="register-email">{t('login.email')}</label><input id="register-email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="email" /></div>
          {!resend && <>
            <div className="form-field"><label htmlFor="register-password">{t('login.password')}</label><input id="register-password" type="password" minLength={8} maxLength={128} value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="new-password" /></div>
            <div className="form-field"><label htmlFor="register-confirm">{t('auth.confirm_password')}</label><input id="register-confirm" type="password" minLength={8} maxLength={128} value={confirm} onChange={(e) => setConfirm(e.target.value)} required autoComplete="new-password" /></div>
            <TermsCheckbox checked={acceptedTerms} onChange={setAcceptedTerms} required />
          </>}
          {error && <div className="alert alert-error" role="alert">{error}</div>}
          <button type="submit" className="btn-primary" aria-busy={submitting} disabled={submitting}>{t(resend ? 'auth.resend' : 'auth.register')}</button>
        </form>
      )}
      {!resend && <nav className="login-auth-links" aria-label={t('policy.site_links')}>
        <Link to="/privacy">{t('policy.privacy')}</Link>
        {sent && <Link to="/terms">{t('policy.terms')}</Link>}
      </nav>}
      <Link to="/login">{t('auth.back_login')}</Link>
    </div></div>
  )
}
