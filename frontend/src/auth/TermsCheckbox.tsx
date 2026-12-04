import { useEffect, useId, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'

export function TermsCheckbox({
  checked,
  onChange,
  required,
  focusOnMount,
}: {
  checked: boolean
  onChange: (checked: boolean) => void
  required?: boolean
  focusOnMount?: boolean
}) {
  const { t } = useTranslation()
  const newTabHint = useId()
  const input = useRef<HTMLInputElement>(null)
  useEffect(() => {
    if (focusOnMount) input.current?.focus()
  }, [focusOnMount])

  return (
    <div className="terms-consent">
      <div>
        <Link to="/terms" target="_blank" rel="noopener noreferrer" aria-describedby={newTabHint}>
          {t('policy.terms')}
        </Link>{' '}
        <span id={newTabHint}>({t('auth.terms_new_tab')})</span>
      </div>
      <label className="terms-consent-label">
        <input
          ref={input}
          type="checkbox"
          checked={checked}
          onChange={(event) => onChange(event.target.checked)}
          required={required}
        />
        <span>{t('auth.terms_agree')}</span>
      </label>
    </div>
  )
}
