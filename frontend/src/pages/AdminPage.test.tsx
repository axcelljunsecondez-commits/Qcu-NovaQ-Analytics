import { afterEach, describe, it, expect, vi, beforeEach } from 'vitest'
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

const pagedUsers = [
  users.users[0],
  ...Array.from({ length: 12 }, (_, index) => ({
    ...users.users[1],
    id: index + 2,
    email: `member${index + 1}@example.com`,
    active: index % 2 === 0,
  })),
]

const originalAnimate = HTMLElement.prototype.animate

function mockTableAnimation() {
  const cancel = vi.fn()
  const animate = vi.fn().mockReturnValue({ cancel })
  Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate })
  return { animate, cancel }
}

afterEach(() => {
  if (originalAnimate) Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: originalAnimate })
  else Reflect.deleteProperty(HTMLElement.prototype, 'animate')
  vi.unstubAllGlobals()
})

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
  it('filters the user list to accounts awaiting welcome credit review', async () => {
    meMock.mockResolvedValue({ user: users.users[0] })
    listUsersMock.mockResolvedValue({ users: [users.users[0], { ...users.users[1], welcome_credit_pending: true }] })
    renderAdmin()
    const user = userEvent.setup()
    const table = await screen.findByRole('table')
    expect(within(table).getByText('Welcome credit pending')).toBeVisible()
    await user.selectOptions(screen.getByRole('combobox', { name: 'Status' }), 'welcome-pending')
    expect(within(table).getByRole('rowheader', { name: 'c@d.e' })).toBeVisible()
    expect(within(table).queryByRole('rowheader', { name: 'a@b.c' })).not.toBeInTheDocument()
  })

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

  it('shows five accounts per page with numbered, next and previous controls', async () => {
    const user = userEvent.setup()
    meMock.mockResolvedValue({ user: users.users[0] })
    listUsersMock.mockResolvedValue({ users: pagedUsers })
    renderAdmin()

    const table = within(await screen.findByRole('table'))
    expect(table.getAllByRole('rowheader')).toHaveLength(5)
    expect(screen.getByRole('button', { name: 'Page 1' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('button', { name: 'Previous' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Next' }))
    expect(table.getAllByRole('rowheader')).toHaveLength(5)
    expect(table.getByRole('rowheader', { name: 'member5@example.com' })).toBeVisible()

    await user.click(screen.getByRole('button', { name: 'Page 3' }))
    expect(table.getAllByRole('rowheader')).toHaveLength(3)
    expect(screen.getByRole('button', { name: 'Page 3' })).toHaveAttribute('aria-current', 'page')
    expect(screen.getByRole('button', { name: 'Next' })).toBeDisabled()

    await user.click(screen.getByRole('button', { name: 'Previous' }))
    expect(screen.getByText('Page 2 of 3')).toBeVisible()
  })

  it('fades only the existing table body when an admin explicitly changes pages', async () => {
    const user = userEvent.setup()
    const { animate, cancel } = mockTableAnimation()
    meMock.mockResolvedValue({ user: users.users[0] })
    listUsersMock.mockResolvedValue({ users: pagedUsers })
    renderAdmin()

    const table = await screen.findByRole('table')
    const body = table.querySelector('tbody')
    const next = screen.getByRole('button', { name: 'Next' })
    expect(body).not.toBeNull()
    expect(animate).not.toHaveBeenCalled()

    await user.click(next)
    expect(animate).toHaveBeenCalledExactlyOnceWith([{ opacity: 0.9 }, { opacity: 1 }], {
      duration: 400, easing: 'cubic-bezier(.16,1,.3,1)',
    })
    expect(animate.mock.contexts[0]).toBe(body)
    expect(screen.getByRole('table').querySelector('tbody')).toBe(body)
    expect(next).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Page 2' }))
    expect(animate).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: 'Page 3' }))
    await user.click(screen.getByRole('button', { name: 'Previous' }))
    expect(animate).toHaveBeenCalledTimes(3)

    const search = screen.getByRole('combobox', { name: 'Search by email' })
    await user.type(search, 'member')
    expect(screen.getByRole('button', { name: 'Page 1' })).toHaveAttribute('aria-current', 'page')
    expect(animate).toHaveBeenCalledTimes(3)

    await user.click(next)
    await user.click(screen.getByRole('button', { name: 'Previous' }))
    expect(animate).toHaveBeenCalledTimes(5)
    const cancelled = cancel.mock.calls.length
    await user.type(search, '1')
    expect(animate).toHaveBeenCalledTimes(5)
    expect(cancel).toHaveBeenCalledTimes(cancelled + 1)

    await user.clear(search)
    await user.selectOptions(screen.getByRole('combobox', { name: 'Status' }), 'blocked')
    expect(animate).toHaveBeenCalledTimes(5)
    vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: true })))
    await user.click(screen.getByRole('button', { name: 'Next' }))
    expect(screen.getByText('Page 2 of 2')).toBeVisible()
    expect(animate).toHaveBeenCalledTimes(5)
  })

  it('finds matching emails from the first character and selects a suggestion with the keyboard', async () => {
    const user = userEvent.setup()
    meMock.mockResolvedValue({ user: users.users[0] })
    listUsersMock.mockResolvedValue({ users: pagedUsers })
    renderAdmin()

    const search = await screen.findByRole('combobox', { name: 'Search by email' })
    await user.click(screen.getByRole('button', { name: 'Page 3' }))
    await user.type(search, 'M')
    const suggestions = within(screen.getByRole('listbox', { name: 'Matching email addresses' }))
    expect(suggestions.getAllByRole('option')).toHaveLength(5)
    expect(suggestions.getByRole('option', { name: 'member1@example.com' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Page 1' })).toHaveAttribute('aria-current', 'page')

    await user.keyboard('{ArrowDown}{ArrowDown}{Enter}')
    expect(search).toHaveValue('member2@example.com')
    expect(search).toHaveFocus()
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()
    const table = within(screen.getByRole('table'))
    expect(table.getAllByRole('rowheader')).toHaveLength(1)
    expect(table.getByRole('rowheader', { name: 'member2@example.com' })).toBeVisible()
  })

  it('limits suggestions to blocked accounts and handles a last page disappearing after unblock', async () => {
    const user = userEvent.setup()
    const { animate } = mockTableAnimation()
    meMock.mockResolvedValue({ user: users.users[0] })
    listUsersMock.mockResolvedValue({ users: pagedUsers })
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderAdmin()

    const status = await screen.findByRole('combobox', { name: 'Status' })
    await user.selectOptions(status, 'blocked')
    const search = screen.getByRole('combobox', { name: 'Search by email' })
    await user.type(search, 'member1')
    const suggestions = within(screen.getByRole('listbox'))
    expect(suggestions.getAllByRole('option').map((option) => option.textContent)).toEqual([
      'member10@example.com', 'member12@example.com',
    ])
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('listbox')).not.toBeInTheDocument()

    await user.clear(search)
    await user.click(screen.getByRole('button', { name: 'Next' }))
    expect(animate).toHaveBeenCalledTimes(1)
    const table = within(screen.getByRole('table'))
    expect(table.getAllByRole('rowheader')).toHaveLength(1)
    expect(table.getByRole('rowheader', { name: 'member12@example.com' })).toBeVisible()
    listUsersMock.mockResolvedValue({ users: pagedUsers.map((account) => account.id === 13 ? { ...account, active: true } : account) })
    await user.click(table.getByRole('button', { name: 'Unblock account' }))
    await waitFor(() => expect(table.getAllByRole('rowheader')).toHaveLength(5))
    expect(animate).toHaveBeenCalledTimes(1)
    expect(status).toHaveFocus()
    expect(table.queryByRole('rowheader', { name: 'member12@example.com' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Next' })).not.toBeInTheDocument()

    await user.type(search, 'no-such-account')
    expect(screen.getByText('No accounts match your search or filter.')).toBeVisible()
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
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
