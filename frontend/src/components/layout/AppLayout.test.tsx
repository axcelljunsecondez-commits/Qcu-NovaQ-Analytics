import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, act, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Navigate, Route, Routes, useNavigate } from 'react-router-dom'
import { renderWithProviders } from '../../test/test-utils'
import { AppLayout, SIDEBAR_KEY } from './AppLayout'

vi.mock('../../api/auth', () => ({
  me: vi.fn(async () => ({
    user: { id: 1, email: 'a@b.c', role: 'analyst', active: true, created_at: '2026-01-01T00:00:00Z' },
  })),
  login: vi.fn(),
  logout: vi.fn(async () => ({})),
}))
vi.mock('../../api/analyses', () => ({
  listAnalyses: vi.fn(async () => ({ analyses: [] })),
}))

function renderLayout(route = '/analyses') {
  return renderWithProviders(
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="*" element={<p>Page body</p>} />
      </Route>
    </Routes>,
    { route },
  )
}

beforeEach(() => localStorage.clear())
afterEach(() => vi.restoreAllMocks())

describe('AppLayout hide-sidebar (D10)', () => {
  it('hides and shows the sidebar and remembers the choice on this device', async () => {
    const user = userEvent.setup()
    const { container, unmount } = renderLayout()
    await user.click(await screen.findByRole('button', { name: 'Hide sidebar' }))
    const show = screen.getByRole('button', { name: 'Show sidebar' })
    expect(show).toHaveAttribute('aria-expanded', 'false')
    expect(container.querySelector('.sidebar')).toHaveClass('is-collapsed')
    expect(localStorage.getItem(SIDEBAR_KEY)).toBe('hidden')
    unmount()

    const second = renderLayout()
    expect(await screen.findByRole('button', { name: 'Show sidebar' })).toBeInTheDocument()
    expect(second.container.querySelector('.sidebar')).toHaveClass('is-collapsed')
    await user.click(screen.getByRole('button', { name: 'Show sidebar' }))
    expect(localStorage.getItem(SIDEBAR_KEY)).toBe('shown')
    expect(second.container.querySelector('.sidebar')).not.toHaveClass('is-collapsed')
  })

  it('still hides and shows when storage is blocked', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
      throw new Error('blocked')
    })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new Error('blocked')
    })
    const user = userEvent.setup()
    renderLayout()
    await user.click(await screen.findByRole('button', { name: 'Hide sidebar' }))
    expect(screen.getByRole('button', { name: 'Show sidebar' })).toBeInTheDocument()
  })

  it('shows rail names on keyboard focus and hover, and Escape dismisses them', async () => {
    localStorage.setItem(SIDEBAR_KEY, 'hidden')
    const user = userEvent.setup()
    renderLayout()
    const link = await screen.findByRole('link', { name: 'Analysis Results' })
    expect(screen.queryByTestId('tooltip')).not.toBeInTheDocument()
    act(() => link.focus())
    expect(await screen.findByTestId('tooltip')).toHaveTextContent('Analysis Results')
    await user.keyboard('{Escape}')
    expect(screen.queryByTestId('tooltip')).not.toBeInTheDocument()
    await user.hover(screen.getByRole('link', { name: "Quick Calculator" }))
    expect(await screen.findByTestId('tooltip')).toHaveTextContent("Quick Calculator")
    await user.unhover(screen.getByRole('link', { name: "Quick Calculator" }))
    // Allow the short trigger-to-popup crossing grace, but retain the dismissal assertion.
    await waitFor(() => expect(screen.queryByTestId('tooltip')).not.toBeInTheDocument())
  })

  it('does not repeat link names as tooltips while the sidebar is shown', async () => {
    renderLayout()
    const link = await screen.findByRole('link', { name: 'Analysis Results' })
    act(() => link.focus())
    expect(screen.queryByTestId('tooltip')).not.toBeInTheDocument()
  })
})

describe('AppHeader', () => {
  it('shows the breadcrumb without a retired theme control', async () => {
    renderLayout('/settings/files')
    const crumbs = await screen.findByRole('navigation', { name: 'Breadcrumb' })
    expect(crumbs).toHaveTextContent('SettingsUploaded files')
    expect(screen.queryByRole('button', { name: /Dark Mode|Light Mode/ })).not.toBeInTheDocument()
  })
})

function NavigationProbe() {
  const navigate = useNavigate()
  return <>
    <input aria-label="Retained input" defaultValue="initial" />
    <button type="button" onClick={() => navigate('?t=20')}>Clock query</button>
    <button type="button" onClick={() => navigate('?q=filtered')}>Filter query</button>
    <button type="button" onClick={() => navigate('/results')}>New pathname</button>
    <button type="button" onClick={() => navigate('/reports#details')}>Hash destination</button>
    <button type="button" onClick={() => navigate(-1)}>History back</button>
  </>
}

function renderNavigation(route = '/simulation/replay') {
  return renderWithProviders(<Routes><Route element={<AppLayout />}><Route path="*" element={<NavigationProbe />} /></Route></Routes>, { route })
}

describe('pathname-only page context', () => {
  it('retains input identity, scroll and focus context for replay time and filters', async () => {
    const user = userEvent.setup()
    const { container } = renderNavigation()
    const input = screen.getByRole('textbox', { name: 'Retained input' })
    await user.clear(input)
    await user.type(input, 'kept')
    const main = container.querySelector('main')!
    const focus = vi.spyOn(main, 'focus')
    main.scrollTop = 240
    document.documentElement.scrollTop = 180
    await user.click(screen.getByRole('button', { name: 'Clock query' }))
    await user.click(screen.getByRole('button', { name: 'Filter query' }))
    expect(screen.getByRole('textbox', { name: 'Retained input' })).toBe(input)
    expect(input).toHaveValue('kept')
    expect(main.scrollTop).toBe(240)
    expect(document.documentElement.scrollTop).toBe(180)
    expect(focus).not.toHaveBeenCalled()
  })

  it('resets document/main on new pathname and history, while preserving hash destinations', async () => {
    const user = userEvent.setup()
    const { container } = renderNavigation()
    const main = container.querySelector('main')!
    main.scrollTop = 240
    document.documentElement.scrollTop = 180
    await user.click(screen.getByRole('button', { name: 'New pathname' }))
    expect(main.scrollTop).toBe(0)
    expect(document.documentElement.scrollTop).toBe(0)
    expect(main).toHaveFocus()
    main.scrollTop = 140
    document.documentElement.scrollTop = 120
    await user.click(screen.getByRole('button', { name: 'Hash destination' }))
    expect(main.scrollTop).toBe(140)
    expect(document.documentElement.scrollTop).toBe(120)
    await user.click(screen.getByRole('button', { name: 'History back' }))
    expect(main.scrollTop).toBe(0)
    expect(document.documentElement.scrollTop).toBe(0)
    expect(main).toHaveFocus()
  })
})

describe('core workflow motion', () => {
  const originalAnimate = HTMLElement.prototype.animate
  const animate = vi.fn()
  const cancel = vi.fn()
  let reduced = false
  const listeners = new Set<(event: MediaQueryListEvent) => void>()

  beforeEach(() => {
    reduced = false
    listeners.clear()
    cancel.mockReset()
    animate.mockReset().mockReturnValue({ cancel })
    Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate })
    vi.stubGlobal('matchMedia', vi.fn(() => ({
      get matches() { return reduced },
      addEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => listeners.add(listener),
      removeEventListener: (_type: string, listener: (event: MediaQueryListEvent) => void) => listeners.delete(listener),
    })))
  })

  afterEach(() => {
    if (originalAnimate) Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: originalAnimate })
    else Reflect.deleteProperty(HTMLElement.prototype, 'animate')
    vi.unstubAllGlobals()
  })

  function WorkflowProbe() {
    const navigate = useNavigate()
    return <>
      <input aria-label="Workflow input" defaultValue="kept" />
      <button type="button" onClick={() => navigate('/analyses/12/plans')}>Plans</button>
      <button type="button" onClick={() => navigate('/simulation/results?analysis=12')}>Simulation</button>
      <button type="button" onClick={() => navigate('/simulation/replay?analysis=12&t=20')}>Replay</button>
      <button type="button" onClick={() => navigate('?analysis=12&t=30')}>Replay time</button>
      <button type="button" onClick={() => navigate('/analyses/12/reports')}>Reports link</button>
      <button type="button" onClick={() => navigate('/results?analysis=13')}>Different analysis</button>
      <button type="button" onClick={() => navigate('/settings/account')}>Settings page</button>
    </>
  }

  function renderWorkflow() {
    return renderWithProviders(
      <Routes><Route element={<AppLayout />}>
        <Route path="/analyses/12/reports" element={<Navigate to="/reports?analysis=12" replace />} />
        <Route path="*" element={<WorkflowProbe />} />
      </Route></Routes>,
      { route: '/analyses/12/data' },
    )
  }

  it('fades between existing steps for one analysis, including the Reports redirect', async () => {
    const user = userEvent.setup()
    renderWorkflow()
    const input = screen.getByRole('textbox', { name: 'Workflow input' })
    expect(animate).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Plans' }))
    expect(animate).toHaveBeenCalledExactlyOnceWith([{ opacity: 0.9 }, { opacity: 1 }], {
      duration: 400, easing: 'cubic-bezier(.16,1,.3,1)',
    })
    expect(screen.getByRole('textbox', { name: 'Workflow input' })).toBe(input)
    expect(screen.getByRole('main')).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Simulation' }))
    expect(animate).toHaveBeenCalledTimes(2)
    await user.click(screen.getByRole('button', { name: 'Replay' }))
    await user.click(screen.getByRole('button', { name: 'Replay time' }))
    expect(animate).toHaveBeenCalledTimes(2)
    await user.click(screen.getByRole('button', { name: 'Reports link' }))
    expect(animate).toHaveBeenCalledTimes(3)
    expect(animate.mock.calls[2][0]).toEqual([{ opacity: 0.9 }, { opacity: 1 }])
    await user.click(screen.getByRole('button', { name: 'Different analysis' }))
    expect(animate).toHaveBeenCalledTimes(3)
    await user.click(screen.getByRole('button', { name: 'Settings page' }))
    expect(animate.mock.calls[3][0][0]).toEqual({ opacity: 0, transform: 'translateY(6px)' })
  })

  it('skips reduced motion and cancels a running fade when reduced motion is enabled', async () => {
    const user = userEvent.setup()
    reduced = true
    renderWorkflow()
    await user.click(screen.getByRole('button', { name: 'Plans' }))
    expect(animate).not.toHaveBeenCalled()
    reduced = false
    await user.click(screen.getByRole('button', { name: 'Simulation' }))
    expect(animate).toHaveBeenCalledTimes(1)
    act(() => {
      reduced = true
      listeners.forEach((listener) => listener({ matches: true } as MediaQueryListEvent))
    })
    expect(cancel).toHaveBeenCalledTimes(1)
  })
})
