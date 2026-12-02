import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, expect, it, vi } from 'vitest'
import { renderWithProviders } from '../../test/test-utils'
import { TokenActionButton } from './TokenActionButton'

const catalog = vi.hoisted(() => vi.fn())
vi.mock('../../api/localBilling', () => ({ localBillingVisible: true, tokenCatalog: catalog }))

beforeEach(() => { catalog.mockReset() })

it('displays the catalog price before enabling a charged action', async () => {
  catalog.mockResolvedValue({ action_prices: { run_checks: 8 } })
  const onClick = vi.fn()
  renderWithProviders(<TokenActionButton action="run_checks" onClick={onClick}>Check plan</TokenActionButton>)
  expect(screen.getByRole('button', { name: /Checking token cost/ })).toBeDisabled()
  const button = await screen.findByRole('button', { name: /Check plan.*8 tokens/ })
  await userEvent.click(button)
  expect(onClick).toHaveBeenCalledTimes(1)
})

it('leaves a charged action disabled when its price is unavailable', async () => {
  catalog.mockRejectedValue(new Error('Unavailable'))
  const onClick = vi.fn()
  renderWithProviders(<TokenActionButton action="run_current" onClick={onClick}>Run</TokenActionButton>)
  const button = await screen.findByRole('button', { name: /Token cost unavailable/ })
  await userEvent.click(button)
  expect(button).toBeDisabled()
  expect(onClick).not.toHaveBeenCalled()
})
