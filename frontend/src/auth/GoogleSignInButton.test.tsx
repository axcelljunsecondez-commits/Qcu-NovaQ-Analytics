import { act, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '../test/test-utils'
import { GoogleSignInButton } from './GoogleSignInButton'

const mocks = vi.hoisted(() => ({
  authConfig: vi.fn(),
  googleNonce: vi.fn(),
  googleLogin: vi.fn(),
  initialize: vi.fn(),
  renderButton: vi.fn(),
}))

vi.mock('../api/auth', () => ({
  me: vi.fn(async () => ({ user: null })),
  login: vi.fn(),
  logout: vi.fn(),
  authConfig: (...args: unknown[]) => mocks.authConfig(...args),
  googleNonce: (...args: unknown[]) => mocks.googleNonce(...args),
  googleLogin: (...args: unknown[]) => mocks.googleLogin(...args),
}))

beforeEach(() => {
  mocks.authConfig.mockReset()
  mocks.googleNonce.mockReset().mockResolvedValue({ nonce: 'server-nonce' })
  mocks.googleLogin.mockReset().mockResolvedValue({
    user: { id: 1, email: 'a@gmail.com', role: 'analyst', active: true, created_at: '2026-01-01T00:00:00Z' },
  })
  mocks.initialize.mockReset()
  mocks.renderButton.mockReset()
  window.google = {
    accounts: {
      id: {
        initialize: mocks.initialize,
        renderButton: mocks.renderButton,
        disableAutoSelect: vi.fn(),
      },
    },
  }
})

afterEach(() => {
  delete window.google
})

describe('GoogleSignInButton', () => {
  it('stays hidden when Google is disabled', async () => {
    mocks.authConfig.mockResolvedValue({ google_sign_in_enabled: false, google_client_id: null })
    renderWithProviders(<GoogleSignInButton />)
    await waitFor(() => expect(mocks.authConfig).toHaveBeenCalled())
    expect(screen.queryByLabelText('Continue with Google')).not.toBeInTheDocument()
  })

  it('initializes GIS with a server nonce and enters the normal auth session', async () => {
    mocks.authConfig.mockResolvedValue({
      google_sign_in_enabled: true,
      google_client_id: 'client.apps.googleusercontent.com',
    })
    renderWithProviders(<GoogleSignInButton />)
    await waitFor(() => expect(mocks.initialize).toHaveBeenCalled())
    const options = mocks.initialize.mock.calls[0][0] as {
      nonce: string
      callback: (response: { credential: string }) => Promise<void>
    }
    expect(options.nonce).toBe('server-nonce')
    expect(mocks.renderButton).toHaveBeenCalled()
    await act(() => options.callback({ credential: 'complete-google-id-token' }))
    expect(mocks.googleLogin).toHaveBeenCalledWith('complete-google-id-token')
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
  })

  it('requires a fresh Google credential and nonce after a new user accepts the Terms', async () => {
    const user = userEvent.setup()
    const onSuccess = vi.fn()
    mocks.authConfig.mockResolvedValue({
      google_sign_in_enabled: true,
      google_client_id: 'client.apps.googleusercontent.com',
    })
    mocks.googleNonce
      .mockResolvedValueOnce({ nonce: 'first-server-nonce' })
      .mockResolvedValueOnce({ nonce: 'fresh-server-nonce' })
    mocks.googleLogin.mockRejectedValueOnce({ response: { data: { code: 'terms_acceptance_required' } } })
    const { queryClient } = renderWithProviders(<GoogleSignInButton onSuccess={onSuccess} />)
    await waitFor(() => expect(mocks.initialize).toHaveBeenCalledTimes(1))
    const first = mocks.initialize.mock.calls[0][0] as {
      nonce: string
      callback: (response: { credential: string }) => Promise<void>
    }
    expect(first.nonce).toBe('first-server-nonce')
    await act(() => first.callback({ credential: 'first-google-id-token' }))
    expect(onSuccess).not.toHaveBeenCalled()
    expect(queryClient.getMutationCache().getAll()).toHaveLength(0)
    expect(mocks.googleLogin).toHaveBeenCalledExactlyOnceWith('first-google-id-token')
    const consent = screen.getByRole('checkbox', { name: 'I agree to the Terms of Service' })
    expect(consent).not.toBeChecked()
    expect(consent).toHaveFocus()
    expect(screen.getByRole('link', { name: 'Terms of Service' })).toHaveAttribute('href', '/terms')
    expect(screen.queryByLabelText('Continue with Google')).not.toBeInTheDocument()
    expect(mocks.googleNonce).toHaveBeenCalledTimes(1)
    await user.click(consent)
    await waitFor(() => expect(mocks.initialize).toHaveBeenCalledTimes(2))
    const second = mocks.initialize.mock.calls[1][0] as typeof first
    expect(second.nonce).toBe('fresh-server-nonce')
    await act(() => first.callback({ credential: 'obsolete-google-id-token' }))
    expect(mocks.googleLogin).toHaveBeenCalledTimes(1)
    await act(() => second.callback({ credential: 'fresh-google-id-token' }))
    expect(mocks.googleLogin).toHaveBeenNthCalledWith(2, 'fresh-google-id-token', '2026-12-03')
    expect(onSuccess).toHaveBeenCalledOnce()
  })

  it('does not show the signup checkbox when the account settings button links Google', async () => {
    mocks.authConfig.mockResolvedValue({
      google_sign_in_enabled: true,
      google_client_id: 'client.apps.googleusercontent.com',
    })
    const onCredential = vi.fn(async () => {})
    renderWithProviders(<GoogleSignInButton onCredential={onCredential} />)
    await waitFor(() => expect(mocks.initialize).toHaveBeenCalledTimes(1))
    const options = mocks.initialize.mock.calls[0][0] as {
      callback: (response: { credential: string }) => Promise<void>
    }
    await act(() => options.callback({ credential: 'link-google-id-token' }))
    expect(onCredential).toHaveBeenCalledExactlyOnceWith('link-google-id-token')
    expect(mocks.googleLogin).not.toHaveBeenCalled()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
  })
})
