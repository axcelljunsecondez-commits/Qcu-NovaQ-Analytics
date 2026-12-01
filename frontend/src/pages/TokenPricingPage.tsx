import { useQuery } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { useLocation } from 'react-router-dom'
import { tokenCatalog } from '../api/localBilling'
import { ApiState } from '../components/ui/ApiState'
import { ContactPanel } from '../components/billing/ContactPanel'

export function TokenPricingPage() {
  const { t, i18n } = useTranslation()
  const { hash } = useLocation()
  const contact = useRef<HTMLElement>(null)
  const catalog = useQuery({ queryKey: ['token-catalog'], queryFn: tokenCatalog, retry: false })
  const pesos = new Intl.NumberFormat(i18n.resolvedLanguage, { style: 'currency', currency: 'PHP' })
  const analysisCost = catalog.data ? Object.values(catalog.data.action_prices).reduce((sum, price) => sum + price, 0) : 0
  useEffect(() => {
    if (hash === '#contact') contact.current?.focus()
  }, [hash])

  return (
    <div className="token-page">
      <h1 className="page-title">{t('token.pricing')}</h1>
      <p>{t('token.simulation_only')}</p>
      {catalog.isPending && <ApiState.Loading />}
      {catalog.isError && <ApiState.ErrorState />}
      {catalog.data && <div className="card-grid">
        {catalog.data.packs.map((pack) => <section className="card" key={pack.id}>
          <h2 className="card-title">{pack.name}</h2>
          <p><strong>{pesos.format(pack.price_centavos / 100)}</strong> · {t('token.one_time')}</p>
          <p>{t('token.pack_tokens', { count: pack.tokens })}</p>
          {analysisCost > 0 && <p>{t(pack.tokens % analysisCost ? 'token.pack_analyses_left' : 'token.pack_analyses', {
            count: Math.floor(pack.tokens / analysisCost), remaining: pack.tokens % analysisCost,
          })}</p>}
          <p>{t('token.pack_expiry', { count: pack.expiry_days })}</p>
        </section>)}
      </div>}
      {analysisCost > 0 && <p>{t('token.analysis_estimate_basis', { tokens: analysisCost })}</p>}
      <section id="contact" className="card" ref={contact} tabIndex={-1}>
        <h2 className="card-title">{t('token.contact')}</h2>
        <ContactPanel />
      </section>
    </div>
  )
}
