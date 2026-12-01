import { useQuery } from '@tanstack/react-query'
import type { ComponentPropsWithoutRef } from 'react'
import { useTranslation } from 'react-i18next'
import { localBillingVisible, tokenCatalog, type TokenActionPrice } from '../../api/localBilling'

type Props = ComponentPropsWithoutRef<'button'> & { action: TokenActionPrice }

export function TokenActionButton({ action, ...props }: Props) {
  if (!localBillingVisible) return <button {...props} />
  return <PricedButton action={action} {...props} />
}

function PricedButton({ action, disabled, children, ...props }: Props) {
  const { t } = useTranslation()
  const catalog = useQuery({ queryKey: ['token-catalog'], queryFn: tokenCatalog, staleTime: 60000, retry: false })
  const price = catalog.data?.action_prices[action]
  const detail = price === undefined
    ? t(catalog.isError ? 'token.action_unavailable' : 'token.action_loading')
    : t('token.pack_tokens', { count: price })
  return <button {...props} disabled={disabled || price === undefined}>{children} · {detail}</button>
}
