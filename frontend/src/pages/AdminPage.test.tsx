import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Route, Routes } from 'react-router-dom'
import { renderWithProviders } from '../test/test-utils'
import { AdminPage } from './AdminPage'
import { RequireRole } from '../auth/RequireRole'

const listUsersMock = vi.fn()
const createUserMock = vi.fn()
const updateUserMock = vi.fn()
const trashRequests = vi.hoisted(() => ({ find: vi.fn(), restore: vi.fn() }))
vi.mock('../api/trash', () => ({
  findTrashItem: trashRequests.find,
  restoreTrashItem: trashRequests.restore,
}))

vi.mock('../api/users', () => ({
  listUsers: (...args: unknown[]) => listUsersMock(...args),
  createUser: (...args: unknown[]) => createUserMock(...args),
  updateUser: (...args: unknown[]) => updateUserMock(...args),
}))

const meMock = vi.fn()

vi.mock('../api/auth', () => ({
  me: (...args: unknown[]) => meMock(...args),
  login: vi.fn(async () => ({ user: null })),
  logout: vi.fn(async () => ({})),
}))

const users = {
  users: [
    {
      id: 1,
      email: 'a@b.c',
      role: 'admin',
      active: true,
      created_at: '2026-01-01T00:00:00Z',
    },
    {
      id: 2,
      email: 'c@d.e',
      role: 'analyst',
      active: true,
      created_at: '2026-02-01T00:00:00Z',
    },
  ],
}

beforeEach(() => {
  vi.restoreAllMocks()
  listUsersMock.mockReset()
  createUserMock.mockReset()
  updateUserMock.mockReset()
  meMock.mockReset()
  trashRequests.find.mockReset()
  trashRequests.restore.mockReset()
  listUsersMock.mockResolvedValue(users)
  createUserMock.mockResolvedValue({ user: { ...users.users[0] } })
  updateUserMock.mockResolvedValue({ user: { ...users.users[0] } })
})

function renderAdmin() {
  return renderWithProviders(
    <Routes>
      <Route path="/admin" element={<RequireRole role="admin" />}>
        <Route index element={<AdminPage />} />
      </Route>
    </Routes>,
    { route: '/admin' },
  )
}

describe('AdminPage', () => {
  it('restores the exact receipt to its original account after confirmation', async () => {
    meMock.mockResolvedValue({ user: users.users[0] })
    const receipt = 'ab'.repeat(16)
    trashRequests.find.mockResolvedValue({
      receipt, kind: 'analysis', name: 'Checkout report', owner_email: 'c@d.e',
      expires_at: '2026-12-06T01:02:03Z', dataset_count: 4, scenario_count: 2, job_count: 3,
    })
    trashRequests.restore.mockResolvedValue(undefined)
    renderAdmin()
    const trash = await screen.findByRole('region', { name: 'Trash' })
    const field = within(trash).getByLabelText('Deletion receipt')
    fireEvent.change(field, { target: { value: 'partial' } })
    fireEvent.click(within(trash).getByRole('button', { name: 'Find receipt' }))
    expect(within(trash).getByRole('alert')).toHaveTextContent('Enter the full deletion receipt.')
    expect(trashRequests.find).not.toHaveBeenCalled()
    fireEvent.change(field, { target: { value: ` ${receipt.toUpperCase()} ` } })
    fireEvent.click(within(trash).getByRole('button', { name: 'Find receipt' }))
    expect(await within(trash).findByText('Original account: c@d.e')).toBeVisible()
    expect(trashRequests.find.mock.calls.map(([id]) => id)).toEqual([receipt])
    expect(within(trash).getByText(/Uploaded files: 4/)).toHaveTextContent('Saved scenarios: 2')
    fireEvent.click(within(trash).getByRole('button', { name: 'Restore' }))
    const modal = within(trash).getByRole('alertdialog')
    expect(modal).toHaveTextContent('Restore Checkout report to the original account, c@d.e?')
    fireEvent.click(within(modal).getByRole('button', { name: 'Cancel' }))
    expect(trashRequests.restore).not.toHaveBeenCalled()
    fireEvent.click(within(trash).getByRole('button', { name: 'Restore' }))
    fireEvent.click(within(within(trash).getByRole('alertdialog')).getByRole('button', { name: 'Restore' }))
    expect(await within(trash).findByText('Item restored to its original account.')).toBeVisible()
    expect(trashRequests.restore.mock.calls.map(([id]) => id)).toEqual([receipt])
    expect(within(trash).queryByText('Original account: c@d.e')).not.toBeInTheDocument()
  })

  it('shows the expired deadline without offering restore', async () => {
    meMock.mockResolvedValue({ user: users.users[0] })
    trashRequests.find.mockRejectedValue({ response: { status: 410 } })
    renderAdmin()
    const trash = await screen.findByRole('region', { name: 'Trash' })
    fireEvent.change(within(trash).getByLabelText('Deletion receipt'), { target: { value: 'a'.repeat(32) } })
    fireEvent.click(within(trash).getByRole('button', { name: 'Find receipt' }))
    expect(await within(trash).findByRole('alert')).toHaveTextContent('The restore deadline has passed.')
    expect(within(trash).queryByRole('button', { name: 'Restore' })).not.toBeInTheDocument()
  })

  it('shows the Forbidden component for a non-admin user', async () => {
    meMock.mockResolvedValue({
      user: { id: 1, email: 'a@b.c', role: 'analyst', active: true, created_at: '2026-01-01T00:00:00Z' },
    })
    renderAdmin()
    expect(await screen.findByText('You do not have permission to view this page.')).toBeInTheDocument()
    expect(listUsersMock).not.toHaveBeenCalled()
    expect(screen.queryByLabelText('Deletion receipt')).not.toBeInTheDocument()
  })

  it('renders the users table for an admin', async () => {
    meMock.mockResolvedValue({
      user: { id: 1, email: 'a@b.c', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
    })
    renderAdmin()
    expect(await screen.findByText('c@d.e')).toBeInTheDocument()
    const table = within(screen.getByRole('table'))
    expect(table.getByText('Owner')).toBeInTheDocument()
    expect(table.getByText('Analyst')).toBeInTheDocument()
    const ownerRow = table.getByRole('row', { name: /a@b\.c/ })
    expect(within(ownerRow).queryByRole('button')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Role')).not.toBeInTheDocument()
  })

  it('creates a user from the form', async () => {
    const user = userEvent.setup()
    meMock.mockResolvedValue({
      user: { id: 1, email: 'a@b.c', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
    })
    renderAdmin()
    await screen.findByText('c@d.e')
    await user.type(screen.getByLabelText('Email'), 'new@user.io')
    await user.type(screen.getByLabelText('Password'), 'pw12345')
    await user.click(screen.getByRole('button', { name: 'Create user' }))
    await waitFor(() => {
      expect(createUserMock).toHaveBeenCalledWith(
        { email: 'new@user.io', password: 'pw12345', role: 'analyst' },
        expect.anything(),
      )
    })
  })

  it('blocks an analyst after confirmation', async () => {
    const user = userEvent.setup()
    meMock.mockResolvedValue({
      user: { id: 1, email: 'a@b.c', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
    })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderAdmin()
    await screen.findByText('a@b.c')
    await user.click(screen.getByRole('button', { name: 'Block account' }))
    await waitFor(() => {
      expect(updateUserMock).toHaveBeenCalledWith(2, { active: false })
    })
  })

  it('shows a translated banner when the email already exists', async () => {
    const user = userEvent.setup()
    meMock.mockResolvedValue({
      user: { id: 1, email: 'a@b.c', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
    })
    createUserMock.mockRejectedValue({
      response: { status: 409, data: { detail: 'Email already registered.' } },
    })
    renderAdmin()
    await screen.findByText('c@d.e')
    await user.type(screen.getByLabelText('Email'), 'dup@user.io')
    await user.type(screen.getByLabelText('Password'), 'pw12345')
    await user.click(screen.getByRole('button', { name: 'Create user' }))
    expect(await screen.findByText('A user with this email already exists.')).toBeInTheDocument()
  })
})
