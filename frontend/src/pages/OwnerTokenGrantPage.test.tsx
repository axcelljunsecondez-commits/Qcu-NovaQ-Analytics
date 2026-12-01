import { webcrypto } from 'node:crypto'
import { screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { Route, Routes } from 'react-router-dom'
import { renderWithProviders } from '../test/test-utils'
import { OwnerTokenGrantPage } from './OwnerTokenGrantPage'

const api = vi.hoisted(() => ({ manualGrantAccount: vi.fn(), addManualTokens: vi.fn() }))
vi.mock('../api/localBilling', () => api)

beforeEach(() => {
  vi.resetAllMocks()
  vi.stubGlobal('crypto', webcrypto)
  api.manualGrantAccount.mockResolvedValue({ account: { id: 9, email: 'recipient@example.test' }, balance: 0, history: [] })
})

afterEach(() => {
  vi.unstubAllGlobals()
  window.sessionStorage.clear()
})

it('reviews the chosen account, amount, and expiry before adding a manual credit', async () => {
  api.addManualTokens.mockResolvedValue({ balance: 75 })
  renderWithProviders(<Routes>
    <Route path="/settings/users/:accountId/tokens" element={<OwnerTokenGrantPage />} />
  </Routes>, { route: '/settings/users/9/tokens' })
  const user = userEvent.setup()
  await user.type(await screen.findByRole('spinbutton', { name: 'Tokens' }), '75')
  await user.click(screen.getByRole('button', { name: 'Review token change' }))
  const review = screen.getByRole('region', { name: 'Review token change' })
  expect(within(review).getByText('Recipient: recipient@example.test')).toBeVisible()
  expect(within(review).getByText(/Token change: 75.*Valid for 30 days/)).toBeVisible()
  expect(api.addManualTokens).not.toHaveBeenCalled()
  await user.click(within(review).getByRole('button', { name: 'Confirm token change' }))
  expect(await screen.findByText('Token change recorded.')).toBeVisible()
  expect(api.addManualTokens).toHaveBeenCalledWith({
    account_id: 9, tokens: 75, expiry_days: 30, request_id: expect.any(String),
  })
})

it('retries an unconfirmed transport result with the original request ID', async () => {
  api.addManualTokens.mockRejectedValueOnce(new Error('Connection lost')).mockResolvedValue({ balance: 22 })
  renderWithProviders(<Routes>
    <Route path="/settings/users/:accountId/tokens" element={<OwnerTokenGrantPage />} />
  </Routes>, { route: '/settings/users/9/tokens' })
  const user = userEvent.setup()
  await user.type(await screen.findByRole('spinbutton', { name: 'Tokens' }), '22')
  await user.click(screen.getByRole('button', { name: 'Review token change' }))
  const confirm = within(screen.getByRole('region', { name: 'Review token change' }))
    .getByRole('button', { name: 'Confirm token change' })
  await user.click(confirm)
  expect(await screen.findByRole('alert')).toHaveTextContent('The token change could not be recorded')
  await user.click(confirm)
  expect(await screen.findByText('Token change recorded.')).toBeVisible()
  expect(api.addManualTokens.mock.calls).toHaveLength(2)
  expect(api.addManualTokens.mock.calls[1][0]).toEqual(api.addManualTokens.mock.calls[0][0])
})
