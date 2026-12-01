import { fireEvent, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, expect, it, vi } from 'vitest'
import { Route, Routes } from 'react-router-dom'
import { renderWithProviders } from '../test/test-utils'
import { AdminTokensPage } from './AdminTokensPage'

const api = vi.hoisted(() => ({ accountTokens: vi.fn(), tokenCatalog: vi.fn(), previewTokens: vi.fn(), commitTokens: vi.fn() }))
vi.mock('../api/localBilling', () => api)

const account = { id: 2, email: 'pilot@example.test' }
const payment = {
  id: 5, kind: 'top_up', tokens: 50, created_at: '2026-11-30T04:00:00Z', expires_at: '2026-12-30T04:00:00Z',
  pack_id: 'starter', status: 'active', payment_reference: 'PILOT-OLD',
}

function renderEditor() {
  return renderWithProviders(<Routes>
    <Route path="/settings/users/:accountId/tokens" element={<AdminTokensPage />} />
  </Routes>, { route: '/settings/users/2/tokens' })
}

beforeEach(() => {
  vi.resetAllMocks()
  api.accountTokens.mockResolvedValue({ account, balance: 50, history: [payment], gift_defaults: { tokens: 40, expiry_days: 30 } })
  api.tokenCatalog.mockResolvedValue({
    packs: [{ id: 'starter', name: 'Starter', price_centavos: 4900, tokens: 50, expiry_days: 30 }],
  })
})

it('requires confirmation of a separate payment after a recent similar top-up warning', async () => {
  api.previewTokens.mockResolvedValue({
    recipient: account, balance: 50, tokens: 50, expires_at: payment.expires_at, confirmation_token: 'preview-token',
    warning: { code: 'similar_top_up', entries: [payment] },
  })
  api.commitTokens.mockResolvedValue({ entry: payment, balance: 100 })
  renderEditor()
  const user = userEvent.setup()
  await user.type(await screen.findByLabelText('Simulated payment reference'), 'PILOT-NEW')
  await user.type(screen.getByLabelText('Payment amount (PHP)'), '49.00')
  fireEvent.change(screen.getByLabelText('Payment time (your local time)'), { target: { value: '2026-11-30T12:00' } })
  await user.click(screen.getByRole('button', { name: 'Review token change' }))
  const review = await screen.findByRole('region', { name: 'Review token change' })
  const confirm = within(review).getByRole('button', { name: 'Confirm token change' })
  expect(within(review).getByText('Recipient: pilot@example.test')).toBeVisible()
  expect(within(review).getByText('PILOT-OLD')).toBeVisible()
  expect(confirm).toBeDisabled()
  expect(api.commitTokens).not.toHaveBeenCalled()
  await user.click(within(review).getByRole('checkbox'))
  await user.click(confirm)
  expect(await screen.findByText('Token change recorded.')).toBeVisible()
  expect(api.commitTokens.mock.calls[0]?.[0]).toEqual({
    action: expect.objectContaining({ kind: 'top_up', account_id: 2, amount_centavos: 4900, payment_reference: 'PILOT-NEW' }),
    request_id: expect.any(String), confirmation_token: 'preview-token', acknowledge_repeat: true,
  })
})

it('keeps the original recipient and correction amounts in the reversal review', async () => {
  api.previewTokens.mockResolvedValue({
    recipient: account, balance: 42, tokens: -42, expires_at: payment.expires_at,
    confirmation_token: 'reversal-preview', warning: null, grant: { issued: 50, unused: 42, spent: 8 },
  })
  renderEditor()
  const user = userEvent.setup()
  await user.click(await screen.findByRole('button', { name: 'Reverse top-up' }))
  await user.type(screen.getByLabelText('Reason for correction'), 'Wrong pack')
  await user.click(screen.getByRole('button', { name: 'Review token change' }))
  const review = await screen.findByRole('region', { name: 'Review token change' })
  expect(within(review).getByText('Issued: 50 · Unused: 42 · Spent: 8')).toBeVisible()
  expect(api.previewTokens).toHaveBeenCalledWith({ kind: 'reverse', entry_id: 5, reason: 'Wrong pack' })
  expect(api.commitTokens).not.toHaveBeenCalled()
})
