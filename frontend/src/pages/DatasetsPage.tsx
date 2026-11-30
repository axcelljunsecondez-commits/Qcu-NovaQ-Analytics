import { headingText } from '../lib/headingText'
import { useRef, useState, type ChangeEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Link } from 'react-router-dom'
import { deleteAnalysis, listAnalysisFiles } from '../api/analyses'
import { listDatasets, uploadDataset, deleteDatasets } from '../api/datasets'
import type { TrashReceipt } from '../api/trash'
import type { AnalysisProjectOut, DatasetOut } from '../api/types'
import { ApiState } from '../components/ui/ApiState'
import { ConfirmDialog } from '../components/ui/ConfirmDialog'
import { formatTrashDeadline } from '../lib/format'
import './manageData.css'

const DELETE_BATCH_LIMIT = 100
type DeletableDataset = DatasetOut & { generation: string }
type DeletableAnalysis = Pick<AnalysisProjectOut, 'id' | 'name' | 'trash_version'> & { generation: string }

function selectionKey(dataset: Pick<DatasetOut, 'generation' | 'trash_version'>): string {
  return `${dataset.generation ?? ''}:${dataset.trash_version ?? 0}`
}

export function DatasetsPage() {
  const { t, i18n } = useTranslation()
  const queryClient = useQueryClient()
  const [file, setFile] = useState<File | null>(null)
  const [notice, setNotice] = useState<{ ok: boolean; message: string } | null>(null)
  const [selection, setSelection] = useState<Set<string>>(() => new Set())
  const [confirming, setConfirming] = useState<DeletableDataset[]>([])
  const [deleteNotice, setDeleteNotice] = useState<{ ok: boolean; message: string } | null>(null)
  const [analysisTarget, setAnalysisTarget] = useState<AnalysisProjectOut | null>(null)
  const [analysisNotice, setAnalysisNotice] = useState<{ ok: boolean; message: string } | null>(null)
  const [receipts, setReceipts] = useState<Array<TrashReceipt & { name: string }>>([])
  const deleteButton = useRef<HTMLButtonElement>(null)
  const analysisDeleteButton = useRef<HTMLButtonElement | null>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const analysisHeading = useRef<HTMLHeadingElement>(null)

  const datasetsQuery = useQuery({
    queryKey: ['datasets'],
    queryFn: () => listDatasets(),
  })

  const analysisFilesQuery = useQuery({
    queryKey: ['analyses', 'manage-data'],
    queryFn: listAnalysisFiles,
  })

  const uploadMutation = useMutation({
    mutationFn: (f: File) => uploadDataset(f),
    onSuccess: (data) => {
      setNotice({
        ok: data.dataset.validation.ok,
        message: data.dataset.validation.message,
      })
      void queryClient.invalidateQueries({ queryKey: ['datasets'] })
      void queryClient.invalidateQueries({ queryKey: ['analyses'] })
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

  const deleteAnalysisMutation = useMutation({
    mutationFn: ({ id, generation, trash_version }: DeletableAnalysis) => trash_version === undefined
      ? deleteAnalysis(id, generation)
      : deleteAnalysis(id, generation, trash_version),
    onSuccess: async (receipt, { id, name }) => {
      setAnalysisNotice({ ok: true, message: t('trash.analysis_moved') })
      if (receipt) setReceipts((previous) => [...previous, { ...receipt, name }])
      const analysisCaches = [
        'analysis', 'datasets', 'workflow', 'current', 'scenarios', 'report-preview',
        'continuous-compat', 'continuous-playback', 'continuous-run', 'continuous-runs',
        'closing-policy', 'arrival-cutoff',
      ]
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: ['analyses'] }),
        queryClient.invalidateQueries({ queryKey: ['datasets'], exact: true }),
        queryClient.resetQueries({ queryKey: ['scenarios'], exact: true }),
        ...analysisCaches.map((key) => queryClient.resetQueries({ queryKey: [key, id] })),
      ])
    },
    onError: (error: unknown) => {
      const detail = (error as { response?: { data?: { detail?: { code?: string } } } }).response?.data?.detail
      setAnalysisNotice({
        ok: false,
        message: t(detail?.code === 'analysis_data_in_use' ? 'datasets.analysis_linked' : 'datasets.analysis_delete_error'),
      })
      void queryClient.invalidateQueries({ queryKey: ['analyses'] })
      void queryClient.invalidateQueries({ queryKey: ['datasets'] })
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (targets: Parameters<typeof deleteDatasets>[0]) => deleteDatasets(targets),
    onSuccess: async ({ deleted_ids, receipts: newReceipts }) => {
      setSelection(new Set())
      setDeleteNotice({ ok: true, message: t('trash.files_moved', { count: deleted_ids.length }) })
      if (newReceipts) setReceipts((previous) => [...previous, ...newReceipts])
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
  const analyses = analysisFilesQuery.data?.analyses ?? []
  const analysisNames = new Map(analyses.map(({ id, name }) => [id, name]))
  const eligible = datasets.filter((dataset): dataset is DeletableDataset => dataset.can_delete === true && Boolean(dataset.generation))
  const selected = eligible.filter((dataset) => selection.has(selectionKey(dataset)))
  const selectedKeys = new Set(selected.map(selectionKey))
  const eligibleIds = new Set(eligible.map((dataset) => dataset.id))
  const selectAllCount = Math.min(eligible.length, DELETE_BATCH_LIMIT)
  const allSelected = selectAllCount > 0 && selected.length === selectAllCount
  const disabled = deleteMutation.isPending || deleteAnalysisMutation.isPending

  function toggleFile(key: string, checked: boolean) {
    const next = new Set(selectedKeys)
    if (checked) next.add(key)
    else next.delete(key)
    setSelection(next)
    setDeleteNotice(null)
  }

  return (
    <div className="manage-data-page">
      <div className="page-heading-row">
        <h1 ref={heading} tabIndex={-1} lang="en" className="page-title">{headingText(t, 'datasets.manage_data')}</h1>
        <Link className="button-link btn-ghost" to="/analyses">{t('datasets.back_to_analyses')}</Link>
      </div>
      {receipts.length > 0 && (
        <section className="card trash-receipts" aria-labelledby="trash-receipts-heading" aria-live="polite">
          <h2 id="trash-receipts-heading" lang="en" className="card-title">{headingText(t, 'trash.receipts')}</h2>
          <p className="form-hint">{t('trash.receipts_help')}</p>
          <ul>
            {receipts.map(({ receipt, name, expires_at }) => (
              <li key={receipt}>
                <strong>{name}</strong>{' '}
                <code>{receipt}</code>{' '}
                <time dateTime={expires_at}>
                  {t('trash.deadline', { time: formatTrashDeadline(expires_at, i18n.resolvedLanguage) })}
                </time>
              </li>
            ))}
          </ul>
        </section>
      )}
      <section aria-labelledby="uploaded-data-heading">
        <h2 id="uploaded-data-heading" className="card-title">{t('datasets.uploaded_data')}</h2>
        <p className="page-caption">{t('datasets.upload_hint')}</p>

        <div className="card">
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
                  <p className="form-hint">{t('datasets.protected_help')}</p>
                </div>
                <div className="form-row">
                  <span role="status">{t('datasets.selection_count', { count: selected.length })}</span>
                  <button ref={deleteButton} type="button" className="btn-danger" disabled={disabled || selected.length === 0}
                    onClick={() => setConfirming(selected)}>{t('trash.move_selected')}</button>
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
                          setSelection(new Set(event.target.checked ? eligible.slice(0, DELETE_BATCH_LIMIT).map(selectionKey) : []))
                          setDeleteNotice(null)
                        }} />
                    </th>
                    <th scope="col">{t('datasets.title')}</th>
                    <th scope="col">{t('datasets.file')}</th>
                    <th scope="col">{t('datasets.analysis_file')}</th>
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
                          checked={selectedKeys.has(selectionKey(d))}
                          disabled={disabled || !eligibleIds.has(d.id) || (!selectedKeys.has(selectionKey(d)) && allSelected)}
                          onChange={(event) => toggleFile(selectionKey(d), event.target.checked)} />
                      </td>
                      <th scope="row">{d.name}</th>
                      <td>{d.source_filename}</td>
                      <td>{d.analysis_id == null ? '–' : analysisNames.get(d.analysis_id) ?? '–'}</td>
                      <td>{d.row_count}</td>
                      <td>{new Date(d.created_at).toLocaleDateString()}</td>
                      <td>
                        <span className={`badge ${d.validation.ok ? 'badge-ok' : 'badge-bad'}`}>
                          {d.validation.ok ? t('dashboard.valid') : t('dashboard.invalid')}
                        </span>
                      </td>
                      <td>{t(d.purpose === 'review' ? 'datasets.purpose_review' : d.is_current ? 'datasets.purpose_planning_current' : 'datasets.purpose_planning')}</td>
                      <td>
                        {t(eligibleIds.has(d.id) ? 'trash.can_move' : 'datasets.kept_for_analysis')}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              </div>
            </div>
          ))}
        {confirming.length > 0 && (
          <ConfirmDialog title={headingText(t, 'trash.move_files_title', { count: confirming.length })}
            message={t('trash.move_files_message', { names: confirming.map((dataset) => dataset.source_filename).join(', ') })}
            cancelLabel={t('common.cancel')} confirmLabel={t('trash.move')}
            onCancel={() => { setConfirming([]); deleteButton.current?.focus() }}
            onConfirm={() => {
              setConfirming([])
              heading.current?.focus()
              deleteMutation.mutate(confirming.map(({ id, generation, trash_version }) => (
                trash_version === undefined ? { id, generation } : { id, generation, trash_version }
              )))
            }} />
        )}
      </section>

      <section className="card" aria-labelledby="analysis-files-heading">
        <h2 ref={analysisHeading} tabIndex={-1} id="analysis-files-heading" className="card-title">
          {t('datasets.analysis_files')}
        </h2>
        <p className="form-hint">{t('trash.analysis_help')}</p>
        {analysisFilesQuery.isLoading && <ApiState.Loading />}
        {analysisFilesQuery.isError && <ApiState.ErrorState error={analysisFilesQuery.error} />}
        {analysisNotice && (
          <div role={analysisNotice.ok ? 'status' : 'alert'} className={`alert ${analysisNotice.ok ? 'alert-ok' : 'alert-error'}`}>
            {analysisNotice.message}
          </div>
        )}
        {analysisFilesQuery.isSuccess && (analyses.length === 0 ? (
          <ApiState.Empty message={t('datasets.analysis_files_empty')} />
        ) : (
          <div className="table-scroll" role="region" aria-label={t('datasets.analysis_file')} tabIndex={0}>
            <table>
              <thead>
                <tr>
                  <th scope="col">{t('datasets.analysis_file')}</th>
                  <th scope="col">{t('datasets.status')}</th>
                  <th scope="col"><span className="sr-only">{t('trash.move')}</span></th>
                </tr>
              </thead>
              <tbody>
                {analyses.map((analysis) => (
                  <tr key={analysis.generation ?? analysis.id}>
                    <th scope="row">{analysis.name}</th>
                    <td>{t(analysis.archived_at ? 'datasets.analysis_archived' : 'datasets.analysis_active')}</td>
                    <td>
                      <button type="button" className="btn-danger"
                        aria-label={t('trash.move_analysis_label', { name: analysis.name })}
                        disabled={disabled || !analysis.generation}
                        onClick={(event) => {
                          analysisDeleteButton.current = event.currentTarget
                          setAnalysisNotice(null)
                          setAnalysisTarget(analysis)
                        }}>
                        {t('trash.move')}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ))}
        {analysisTarget?.generation && (
          <ConfirmDialog title={headingText(t, 'trash.move_analysis_title', { name: analysisTarget.name })}
            message={t('trash.move_analysis_message')}
            cancelLabel={t('common.cancel')} confirmLabel={t('trash.move')}
            onCancel={() => { setAnalysisTarget(null); analysisDeleteButton.current?.focus() }}
            onConfirm={() => {
              const { id, generation, name, trash_version } = analysisTarget
              setAnalysisTarget(null)
              analysisHeading.current?.focus()
              if (generation) deleteAnalysisMutation.mutate({ id, generation, name, trash_version })
            }} />
        )}
      </section>
    </div>
  )
}
