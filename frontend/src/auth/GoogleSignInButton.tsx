import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { authConfig, googleNonce } from '../api/auth'
import { useAuth } from './useAuth'
import { apiErrorCode } from './fragmentToken'
import { TermsCheckbox } from './TermsCheckbox'
import { TERMS_VERSION } from './termsVersion'

type GoogleCredentialResponse = { credential?: string }
type GoogleAccounts = {
  id: {
    initialize: (options: Record<string, unknown>) => void
    renderButton: (element: HTMLElement, options: Record<string, unknown>) => void
    disableAutoSelect: () => void
  }
}

declare global {
  interface Window {
    google?: { accounts: GoogleAccounts }
  }
}

let googleScript: Promise<void> | null = null

function loadGoogleScript(): Promise<void> {
  if (window.google) return Promise.resolve()
  if (googleScript) return googleScript
  googleScript = new Promise((resolve, reject) => {
    const script = document.createElement('script')
    script.src = 'https://accounts.google.com/gsi/client'
    script.async = true
    script.defer = true
    script.onload = () => resolve()
    script.onerror = () => reject(new Error('Google Identity Services script failed'))
    document.head.appendChild(script)
  })
  return googleScript
}

export function GoogleSignInButton({
  onSuccess,
  onCredential,
}: {
  onSuccess?: () => void
  onCredential?: (credential: string) => Promise<void>
}) {
  const { t } = useTranslation()
  const { loginWithGoogle } = useAuth()
  const container = useRef<HTMLDivElement>(null)
  const submitting = useRef(false)
  const successRef = useRef(onSuccess)
  const credentialRef = useRef(onCredential)
  const loginRef = useRef(loginWithGoogle)
  successRef.current = onSuccess
  credentialRef.current = onCredential
  loginRef.current = loginWithGoogle
  const [error, setError] = useState<string | null>(null)
  const [termsState, setTermsState] = useState<'initial' | 'required' | 'accepted' | 'stale'>('initial')
  const canContinue = termsState === 'initial' || termsState === 'accepted'
  const config = useQuery({ queryKey: ['auth-config'], queryFn: authConfig, retry: false })

  useEffect(() => {
    let cancelled = false
    if (!canContinue || !config.data?.google_sign_in_enabled || !config.data.google_client_id) return
    void (async () => {
      try {
        const { nonce } = await googleNonce()
        await loadGoogleScript()
        if (cancelled || !container.current || !window.google) return
        window.google.accounts.id.initialize({
          client_id: config.data.google_client_id,
          nonce,
          callback: async (response: GoogleCredentialResponse) => {
            if (cancelled || !response.credential || submitting.current) return
            submitting.current = true
            setError(null)
            try {
              if (credentialRef.current) await credentialRef.current(response.credential)
              else if (termsState === 'accepted') await loginRef.current(response.credential, TERMS_VERSION)
              else await loginRef.current(response.credential)
              successRef.current?.()
            } catch (err) {
              if (cancelled) return
              const code = apiErrorCode(err)
              if (!credentialRef.current && code === 'terms_acceptance_required') {
                setTermsState('required')
              } else if (!credentialRef.current && code === 'terms_version_mismatch') {
                setTermsState('stale')
                setError(t('auth.terms_version_mismatch'))
              } else {
                setError(t(code === 'account_link_required' ? 'auth.google_link_required' : 'auth.google_failed'))
              }
            } finally {
              submitting.current = false
            }
          },
        })
        container.current.replaceChildren()
        window.google.accounts.id.renderButton(container.current, {
          theme: 'outline',
          size: 'large',
          width: Math.min(container.current.clientWidth || 320, 320),
          text: 'continue_with',
        })
      } catch {
        if (!cancelled) setError(t('auth.google_failed'))
      }
    })()
    return () => {
      cancelled = true
    }
  }, [canContinue, config.data, t, termsState])

  if (!config.data?.google_sign_in_enabled) return null
  return (
    <div className="google-sign-in">
      {(termsState === 'required' || termsState === 'accepted') && (
        <div className="google-terms-consent">
          {termsState === 'required' && <p role="status">{t('auth.terms_required')}</p>}
          <TermsCheckbox
            checked={termsState === 'accepted'}
            onChange={(accepted) => setTermsState(accepted ? 'accepted' : 'required')}
            focusOnMount
          />
        </div>
      )}
      {canContinue && <div ref={container} aria-label={t('auth.continue_google')} />}
      {error && <div className="alert alert-error" role="alert">{error}</div>}
    </div>
  )
}
