import { headingText } from '../lib/headingText'
import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { listUsers, createUser, updateUser } from '../api/users'
import { tokenBalanceVisible } from '../api/localBilling'
import { findTrashItem, restoreTrashItem, type TrashItem } from '../api/trash'
import { ApiState } from '../components/ui/ApiState'
import { ConfirmDialog } from '../components/ui/ConfirmDialog'
import { Pagination } from '../components/ui/Pagination'
import { formatTrashDeadline } from '../lib/format'
import { useContentEntrance } from '../lib/useContentEntrance'

const usersPerPage = 5

function detailMessages(error: unknown): string[] {
  const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
  if (Array.isArray(detail)) {
    return detail.map((item) => {
      const msg = (item as { msg?: string }).msg
      return msg ?? String(item)
    })
  }
  return detail ? [String(detail)] : []
}

function trashErrorKey(error: unknown, fallback: string): string {
  const status = (error as { response?: { status?: number } }).response?.status
  if (status === 404) return 'trash.receipt_missing'
  if (status === 410) return 'trash.receipt_expired'
  if (status === 409) return 'trash.restore_conflict'
  return fallback
}

function AdminTrash() {
  const { t, i18n } = useTranslation()
  const queryClient = useQueryClient()
  const [receipt, setReceipt] = useState('')
  const [inputError, setInputError] = useState(false)
  const [confirming, setConfirming] = useState<TrashItem | null>(null)
  const input = useRef<HTMLInputElement>(null)
  const restoreButton = useRef<HTMLButtonElement>(null)
  const lookup = useMutation({ mutationFn: findTrashItem, gcTime: 0 })
  const restore = useMutation({
    mutationFn: restoreTrashItem,
    onSuccess: () => {
      setReceipt('')
      lookup.reset()
      input.current?.focus()
      void queryClient.invalidateQueries({ queryKey: ['analyses'] })
      void queryClient.invalidateQueries({ queryKey: ['datasets'] })
      void queryClient.invalidateQueries({ queryKey: ['current'] })
    },
    onError: () => input.current?.focus(),
  })
  const busy = lookup.isPending || restore.isPending
  const item = lookup.data

  function handleLookup(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const normalized = receipt.trim().toLowerCase()
    lookup.reset()
    restore.reset()
    const valid = /^[a-f0-9]{32}$/.test(normalized)
    setInputError(!valid)
    if (valid) lookup.mutate(normalized)
  }

  const lookupError = lookup.isError ? trashErrorKey(lookup.error, 'trash.lookup_error') : null
  const restoreError = restore.isError ? trashErrorKey(restore.error, 'trash.restore_error') : null

  return (
    <section className="card" aria-labelledby="admin-trash-heading">
      <h2 className="card-title" id="admin-trash-heading" lang="en" tabIndex={-1}>{headingText(t, 'trash.title')}</h2>
      <form className="form-row" onSubmit={handleLookup}>
        <div className="form-field">
          <label htmlFor="admin-trash-receipt">{t('trash.receipt')}</label>
          <input ref={input} id="admin-trash-receipt" required maxLength={64} value={receipt}
            autoComplete="off" spellCheck={false} readOnly={busy}
            aria-invalid={inputError || undefined}
            aria-describedby={inputError ? 'trash-receipt-input-error' : undefined}
            onChange={(event) => {
              setReceipt(event.target.value)
              setInputError(false)
              lookup.reset()
              restore.reset()
            }} />
        </div>
        <button type="submit" className="btn-ghost" disabled={busy} aria-busy={lookup.isPending}>
          {t('trash.find_receipt')}
        </button>
      </form>
      {inputError && <p id="trash-receipt-input-error" role="alert">{t('trash.invalid_receipt')}</p>}
      {lookupError && <div className="alert alert-error" role="alert">{t(lookupError)}</div>}
      {restoreError && <div className="alert alert-error" role="alert">{t(restoreError)}</div>}
      {restore.isSuccess && <div className="alert alert-ok" role="status">{t('trash.restored')}</div>}
      {item && (
        <div aria-live="polite">
          <p><strong>{item.name}</strong> · {t(item.kind === 'analysis' ? 'trash.analysis' : 'datasets.file')}</p>
          <p>{t('trash.original_account', { email: item.owner_email })}</p>
          <p><time dateTime={item.expires_at}>{t('trash.deadline', {
            time: formatTrashDeadline(item.expires_at, i18n.resolvedLanguage),
          })}</time></p>
          {item.kind === 'analysis' && <p>{t('trash.contents', {
            files: item.dataset_count, scenarios: item.scenario_count, results: item.job_count,
          })}</p>}
          <button ref={restoreButton} type="button" className="btn-primary" disabled={busy}
            onClick={() => setConfirming(item)}>
            {t('trash.restore')}
          </button>
        </div>
      )}
      {confirming && (
        <ConfirmDialog title={headingText(t, 'trash.restore_title')}
          message={t('trash.restore_message', { name: confirming.name, email: confirming.owner_email })}
          cancelLabel={t('common.cancel')} confirmLabel={t('trash.restore')}
          onCancel={() => { setConfirming(null); restoreButton.current?.focus() }}
          onConfirm={() => { setConfirming(null); restore.mutate(confirming.receipt) }} />
      )}
    </section>
  )
}

export function AdminPage() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [banner, setBanner] = useState<string | null>(null)
  const [inlineErrors, setInlineErrors] = useState<string[]>([])
  const [search, setSearch] = useState({ value: '', exact: false })
  const [userFilter, setUserFilter] = useState('all')
  const [page, setPage] = useState(0)
  const [pageChanges, setPageChanges] = useState(0)
  const [suggestionsOpen, setSuggestionsOpen] = useState(false)
  const [suggestionIndex, setSuggestionIndex] = useState(-1)
  const statusFilter = useRef<HTMLSelectElement>(null)
  const unblockTrigger = useRef<HTMLButtonElement | null>(null)

  const usersQuery = useQuery({
    queryKey: ['users'],
    queryFn: listUsers,
  })

  useEffect(() => {
    const trigger = unblockTrigger.current
    if (!trigger || trigger.isConnected) return
    unblockTrigger.current = null
    if (document.activeElement === document.body) statusFilter.current?.focus()
  }, [usersQuery.data])

  const createMutation = useMutation({
    mutationFn: createUser,
    onSuccess: () => {
      setEmail('')
      setPassword('')
      setBanner(null)
      setInlineErrors([])
      void queryClient.invalidateQueries({ queryKey: ['users'] })
    },
    onError: (error: unknown) => {
      const messages = detailMessages(error)
      if ((error as { response?: { status?: number } }).response?.status === 409) {
        setBanner(t('admin.duplicate'))
        setInlineErrors([])
      } else if (messages.length > 0) {
        setBanner(null)
        setInlineErrors(messages)
      } else {
        setBanner(null)
        setInlineErrors([t('errors.server')])
      }
    },
  })

  const toggleMutation = useMutation({
    mutationFn: ({ id, active }: { id: number; active: boolean }) => updateUser(id, { active }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['users'] })
    },
    onError: () => {
      unblockTrigger.current = null
      setBanner(t('errors.server'))
    },
  })

  function handleCreate(event: FormEvent) {
    event.preventDefault()
    createMutation.mutate({ email, password, role: 'analyst' })
  }

  function handleToggle(id: number, current: boolean, trigger: HTMLButtonElement) {
    const next = !current
    const mayRemoveFocus = userFilter === 'blocked' && next && document.activeElement === trigger
    if (window.confirm(next ? t('admin.confirm_activate') : t('admin.confirm_deactivate'))) {
      unblockTrigger.current = mayRemoveFocus ? trigger : null
      toggleMutation.mutate({ id, active: next })
    }
  }

  const users = usersQuery.data?.users ?? []
  const query = search.value.trim().toLowerCase()
  const matchingUsers = users.filter((user) => {
    const email = user.email.toLowerCase()
    if (userFilter === 'blocked' && user.active) return false
    if (userFilter === 'welcome-pending' && !user.welcome_credit_pending) return false
    return search.exact ? email === query : email.includes(query)
  })
  const pageCount = Math.ceil(matchingUsers.length / usersPerPage)
  const currentPage = Math.min(page, Math.max(0, pageCount - 1))
  const tableBody = useContentEntrance<HTMLTableSectionElement>(String(pageChanges), undefined, {
    animateInitial: false,
    contentKey: JSON.stringify([currentPage, search.value, search.exact, userFilter]),
    fadeOnly: true,
  })
  // A refetch can remove the last page of blocked accounts after an unblock.
  if (currentPage !== page) setPage(currentPage)
  const visibleUsers = matchingUsers.slice(currentPage * usersPerPage, (currentPage + 1) * usersPerPage)
  const suggestions = query ? matchingUsers.slice(0, usersPerPage) : []
  const expanded = suggestionsOpen && suggestions.length > 0
  const activeSuggestion = expanded ? suggestions[suggestionIndex] : undefined

  function changePage(nextPage: number) {
    if (nextPage === currentPage) return
    setPage(nextPage)
    setPageChanges((count) => count + 1)
  }

  function changeSearch(value: string, exact = false) {
    setSearch({ value, exact })
    setPage(0)
    setSuggestionIndex(-1)
  }

  function chooseSuggestion(value: string) {
    changeSearch(value, true)
    setSuggestionsOpen(false)
  }

  function handleSearchKeys(event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === 'Escape' && expanded) {
      event.preventDefault()
      setSuggestionsOpen(false)
      setSuggestionIndex(-1)
    } else if (event.key === 'Enter' && activeSuggestion) {
      event.preventDefault()
      chooseSuggestion(activeSuggestion.email)
    } else if (suggestions.length > 0 && (event.key === 'ArrowDown' || event.key === 'ArrowUp')) {
      event.preventDefault()
      setSuggestionsOpen(true)
      const last = suggestions.length - 1
      setSuggestionIndex(event.key === 'ArrowDown'
        ? Math.min(suggestionIndex + 1, last)
        : suggestionIndex <= 0 ? last : Math.min(suggestionIndex - 1, last))
    }
  }

  return (
    <div>
      <div className="page-heading-row">
        <h1 lang="en" className="page-title">{headingText(t, 'admin.title')}</h1>
        <a href="#admin-trash-heading" className="button-link btn-ghost">{t('trash.title')}</a>
      </div>

      <div className="card">
        <h2 lang="en" className="card-title">{headingText(t, 'admin.create')}</h2>
        <form className="form-row" onSubmit={handleCreate}>
          <div className="form-field">
            <label htmlFor="admin-email">{t('login.email')}</label>
            <input
              id="admin-email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
            />
          </div>
          <div className="form-field">
            <label htmlFor="admin-password">{t('login.password')}</label>
            <input
              id="admin-password"
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
            />
          </div>
          <button type="submit" className="btn-primary" aria-busy={createMutation.isPending} disabled={createMutation.isPending}>
            {t('admin.create')}
          </button>
        </form>
        {banner && <div role="alert" className="alert alert-error">{banner}</div>}
        {inlineErrors.length > 0 && (
          <div role="alert" className="alert alert-error">
            {inlineErrors.map((message) => (
              <div key={message}>{message}</div>
            ))}
          </div>
        )}
      </div>

      {usersQuery.isLoading && <ApiState.Loading />}
      {usersQuery.isError && <ApiState.ErrorState error={usersQuery.error} />}

      {usersQuery.isSuccess &&
        (users.length === 0 ? (
          <ApiState.Empty message={t('admin.no_users')} />
        ) : (
          <div className="card">
            <div className="admin-users-controls">
              <div className="form-field admin-users-search">
                <label htmlFor="admin-users-search">{t('admin.search_email')}</label>
                <input id="admin-users-search" type="search" value={search.value}
                  role="combobox" aria-autocomplete="list" aria-expanded={expanded}
                  aria-controls={expanded ? 'admin-users-suggestions' : undefined}
                  aria-activedescendant={activeSuggestion ? `admin-email-option-${activeSuggestion.id}` : undefined}
                  autoComplete="off" spellCheck={false}
                  onFocus={() => setSuggestionsOpen(true)}
                  onBlur={() => { setSuggestionsOpen(false); setSuggestionIndex(-1) }}
                  onChange={(event) => { changeSearch(event.target.value); setSuggestionsOpen(true) }}
                  onKeyDown={handleSearchKeys} />
                {expanded && (
                  <ul id="admin-users-suggestions" className="admin-users-suggestions" role="listbox"
                    aria-label={t('admin.email_suggestions')}>
                    {suggestions.map((user) => (
                      <li key={user.id} id={`admin-email-option-${user.id}`} role="option"
                        aria-selected={activeSuggestion?.id === user.id}
                        onMouseDown={(event) => event.preventDefault()}
                        onClick={() => chooseSuggestion(user.email)}>
                        {user.email}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              <div className="form-field">
                <label htmlFor="admin-users-status">{t('admin.active')}</label>
                <select id="admin-users-status" ref={statusFilter} value={userFilter}
                  onChange={(event) => { setUserFilter(event.target.value); setPage(0) }}>
                  <option value="all">{t('admin.status_all')}</option>
                  <option value="blocked">{t('admin.status_inactive')}</option>
                  {(userFilter === 'welcome-pending' || users.some((user) => user.welcome_credit_pending)) &&
                    <option value="welcome-pending">{t('token.welcome_pending')}</option>}
                </select>
              </div>
            </div>
            {visibleUsers.length === 0 ? (
              <ApiState.Empty message={t('admin.no_matching_users')} />
            ) : (
            <div className="table-scroll" role="region" aria-label={t('admin.user_table_caption')} tabIndex={0}>
            <table>
              <caption className="sr-only">{t('admin.user_table_caption')}</caption>
              <thead>
                <tr>
                  <th scope="col">{t('account.email')}</th>
                  <th scope="col">{t('admin.role')}</th>
                  <th scope="col">{t('admin.active')}</th>
                  <th scope="col">{t('account.created')}</th>
                  <th scope="col"><span className="sr-only">{t('common.actions')}</span></th>
                </tr>
              </thead>
              <tbody ref={tableBody}>
                {visibleUsers.map((u) => (
                  <tr key={u.id}>
                    <th scope="row">{u.email}</th>
                    <td>{t(u.role === 'admin' ? 'admin.owner' : 'admin.role_analyst')}</td>
                    <td>
                      <span className={`badge ${u.active ? 'badge-ok' : 'badge-bad'}`}>
                        {u.active ? t('admin.status_active') : t('admin.status_inactive')}
                      </span>
                      {u.welcome_credit_pending && <div className="text-secondary">{t('token.welcome_pending')}</div>}
                    </td>
                    <td>{new Date(u.created_at).toLocaleDateString()}</td>
                    <td>
                      {tokenBalanceVisible && <Link className="btn-ghost" to={`/settings/users/${u.id}/tokens`}
                        aria-label={t('token.manage_account', { email: u.email })}>{t('token.title')}</Link>}
                      {u.role === 'analyst' && <button
                        type="button"
                        className="btn-ghost"
                        onClick={(event) => handleToggle(u.id, u.active, event.currentTarget)}
                        disabled={toggleMutation.isPending}
                      >
                        {u.active ? t('admin.deactivate') : t('admin.activate')}
                      </button>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
            )}
            <Pagination page={currentPage} pageCount={pageCount} onPageChange={changePage} numbered />
          </div>
        ))}
      <AdminTrash />
    </div>
  )
}
