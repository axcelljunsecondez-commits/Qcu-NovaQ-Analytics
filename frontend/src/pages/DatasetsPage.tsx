import { headingText } from '../lib/headingText'
import { useRef, useState, type ChangeEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { listDatasets, uploadDataset, deleteDatasets } from '../api/datasets'
import type { DatasetOut } from '../api/types'
import { ApiState } from '../components/ui/ApiState'
import { ConfirmDialog } from '../components/ui/ConfirmDialog'
import './manageData.css'

const DELETE_BATCH_LIMIT = 100
type DeletableDataset = DatasetOut & { generation: string }

export function DatasetsPage() {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const [file, setFile] = useState<File | null>(null)
  const [notice, setNotice] = useState<{ ok: boolean; message: string } | null>(null)
  const [selection, setSelection] = useState<Set<string>>(() => new Set())
  const [confirming, setConfirming] = useState<DeletableDataset[]>([])
  const [deleteNotice, setDeleteNotice] = useState<{ ok: boolean; message: string } | null>(null)
  const deleteButton = useRef<HTMLButtonElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)

  const datasetsQuery = useQuery({
    queryKey: ['datasets'],
    queryFn: () => listDatasets(),
  })

  const uploadMutation = useMutation({
    mutationFn: (f: File) => uploadDataset(f),
    onSuccess: (data) => {
      setNotice({
        ok: data.dataset.validation.ok,
        message: data.dataset.validation.message,
      })
      void queryClient.invalidateQueries({ queryKey: ['datasets'] })
    },
    onError: (error: unknown) => {
      const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
      let message = t('errors.upload')
      if (typeof detail === 'string') {
        message = detail
      } else if (Array.isArray(detail)) {
        const first = detail[0] as { msg?: string } | undefined
        if (first?.msg) {
          message = first.msg
        }
      }
      setNotice({ ok: false, message })
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (targets: Parameters<typeof deleteDatasets>[0]) => deleteDatasets(targets),
    onSuccess: async ({ deleted_ids }) => {
      setSelection(new Set())
      setDeleteNotice({ ok: true, message: t('datasets.delete_done', { count: deleted_ids.length }) })
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['datasets'] }),
        queryClient.invalidateQueries({ queryKey: ['current'] }),
        queryClient.resetQueries({ queryKey: ['workflow'] }),
        queryClient.resetQueries({ queryKey: ['scenarios'] }),
      ])
    },
    onError: () => {
      setDeleteNotice({ ok: false, message: t('datasets.delete_error') })
      void queryClient.invalidateQueries({ queryKey: ['datasets'] })
    },
  })

  function handleFileChange(event: ChangeEvent<HTMLInputElement>) {
    setFile(event.target.files?.[0] ?? null)
    setNotice(null)
  }

  function handleUpload() {
    if (file) {
      uploadMutation.mutate(file)
    }
  }

  const datasets = datasetsQuery.data?.datasets ?? []
  const eligible = datasets.filter((dataset): dataset is DeletableDataset => dataset.can_delete === true && Boolean(dataset.generation))
  const selected = eligible.filter((dataset) => selection.has(dataset.generation))
  const selectedGenerations = new Set(selected.map((dataset) => dataset.generation))
  const eligibleIds = new Set(eligible.map((dataset) => dataset.id))
  const selectAllCount = Math.min(eligible.length, DELETE_BATCH_LIMIT)
  const allSelected = selectAllCount > 0 && selected.length === selectAllCount
  const disabled = deleteMutation.isPending

  function toggleFile(generation: string, checked: boolean) {
    const next = new Set(selectedGenerations)
    if (checked) next.add(generation)
    else next.delete(generation)
    setSelection(next)
    setDeleteNotice(null)
  }

  return (
    <div className="manage-data-page">
      <div className="page-heading-row">
        <h1 ref={heading} tabIndex={-1} lang="en" className="page-title">{headingText(t, 'datasets.manage_data')}</h1>
        <Link className="button-link btn-ghost" to="/analyses">{t('datasets.back_to_analyses')}</Link>
      </div>
      <p className="page-caption">{t('datasets.upload_hint')}</p>

      <div className="card">
        <h2 lang="en" className="card-title">{headingText(t, 'datasets.upload')}</h2>
        <div className="form-row">
          <div className="form-field">
            <label htmlFor="dataset-file">{t('datasets.upload')}</label>
            <input
              id="dataset-file"
              aria-label={t('datasets.file')}
              type="file"
              accept=".csv,.xlsx"
              onChange={handleFileChange}
            />
          </div>
          <button type="button" className="btn-primary" aria-busy={uploadMutation.isPending} onClick={handleUpload} disabled={!file || uploadMutation.isPending}>
            {t('datasets.upload')}
          </button>
        </div>
        {notice && (
          <div role={notice.ok ? 'status' : 'alert'} className={`alert ${notice.ok ? 'alert-ok' : 'alert-error'}`}>
            {notice.ok ? t('datasets.valid_ok') : `${t('datasets.valid_fail')} ${notice.message}`}
          </div>
        )}
        {uploadMutation.isPending && <ApiState.Loading />}
      </div>

      {datasetsQuery.isLoading && <ApiState.Loading />}
      {datasetsQuery.isError && <ApiState.ErrorState error={datasetsQuery.error} />}
      {deleteNotice && <div role={deleteNotice.ok ? 'status' : 'alert'} className={`alert ${deleteNotice.ok ? 'alert-ok' : 'alert-error'}`}>{deleteNotice.message}</div>}

      {datasetsQuery.isSuccess &&
        (datasets.length === 0 ? (
          <ApiState.Empty message={t('datasets.empty')} />
        ) : (
          <div className="card">
            <div className="form-row manage-data-toolbar">
              <div>
                <h2 className="card-title">{t('datasets.title')}</h2>
                <p className="form-hint">{t('datasets.protected_help')}</p>
              </div>
              <div className="form-row">
                <span role="status">{t('datasets.selection_count', { count: selected.length })}</span>
                <button ref={deleteButton} type="button" className="btn-danger" disabled={disabled || selected.length === 0}
                  onClick={() => setConfirming(selected)}>{t('datasets.delete_selected')}</button>
              </div>
            </div>
            <div className="table-scroll" role="region" aria-label={t('datasets.table_caption')} tabIndex={0}>
            <table>
              <caption className="sr-only">{t('datasets.table_caption')}</caption>
              <thead>
                <tr>
                  <th scope="col">
                    <input type="checkbox" className="manage-data-select"
                      aria-label={t(eligible.length > DELETE_BATCH_LIMIT ? 'datasets.select_up_to' : 'datasets.select_all_available', { count: DELETE_BATCH_LIMIT })}
                      checked={allSelected}
                      ref={(input) => { if (input) input.indeterminate = selected.length > 0 && !allSelected }}
                      disabled={disabled || eligible.length === 0}
                      onChange={(event) => {
                        setSelection(new Set(event.target.checked ? eligible.slice(0, DELETE_BATCH_LIMIT).map((dataset) => dataset.generation) : []))
                        setDeleteNotice(null)
                      }} />
                  </th>
                  <th scope="col">{t('datasets.title')}</th>
                  <th scope="col">{t('datasets.file')}</th>
                  <th scope="col">{t('datasets.rows')}</th>
                  <th scope="col">{t('dashboard.last_upload')}</th>
                  <th scope="col">{t('datasets.status')}</th>
                  <th scope="col">{t('datasets.purpose')}</th>
                  <th scope="col">{t('datasets.file_protection')}</th>
                </tr>
              </thead>
              <tbody>
                {datasets.map((d) => (
                  <tr key={d.id}>
                    <td>
                      <input type="checkbox" className="manage-data-select"
                        aria-label={t('datasets.select_file', { name: d.source_filename })}
                        checked={Boolean(d.generation && selectedGenerations.has(d.generation))}
                        disabled={disabled || !eligibleIds.has(d.id) || (!selection.has(d.generation ?? '') && allSelected)}
                        onChange={(event) => { if (d.generation) toggleFile(d.generation, event.target.checked) }} />
                    </td>
                    <th scope="row">{d.name}</th>
                    <td>{d.source_filename}</td>
                    <td>{d.row_count}</td>
                    <td>{new Date(d.created_at).toLocaleDateString()}</td>
                    <td>
                      <span className={`badge ${d.validation.ok ? 'badge-ok' : 'badge-bad'}`}>
                        {d.validation.ok ? t('dashboard.valid') : t('dashboard.invalid')}
                      </span>
                    </td>
                    <td>{t(d.purpose === 'review' ? 'datasets.purpose_review' : d.is_current ? 'datasets.purpose_planning_current' : 'datasets.purpose_planning')}</td>
                    <td>
                      {t(eligibleIds.has(d.id) ? 'datasets.available_to_delete' : 'datasets.kept_for_analysis')}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            </div>
          </div>
        ))}
      {confirming.length > 0 && (
        <ConfirmDialog title={t('datasets.delete_files_title', { count: confirming.length })}
          message={t('datasets.delete_files_message', { names: confirming.map((dataset) => dataset.source_filename).join(', ') })}
          cancelLabel={t('common.cancel')} confirmLabel={t('datasets.delete_selected')}
          onCancel={() => { setConfirming([]); deleteButton.current?.focus() }}
          onConfirm={() => {
            setConfirming([])
            heading.current?.focus()
            deleteMutation.mutate(confirming.map(({ id, generation }) => ({ id, generation })))
          }} />
      )}
    </div>
  )
}
