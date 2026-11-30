import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { makeQueryClient, renderWithProviders } from '../test/test-utils'
import { DatasetsPage } from './DatasetsPage'

const listDatasetsMock = vi.fn()
const uploadDatasetMock = vi.fn()
const deleteDatasetsMock = vi.fn()

vi.mock('../api/datasets', () => ({
  listDatasets: (...args: unknown[]) => listDatasetsMock(...args),
  uploadDataset: (...args: unknown[]) => uploadDatasetMock(...args),
  deleteDatasets: (...args: unknown[]) => deleteDatasetsMock(...args),
}))

vi.mock('../api/analyses', () => ({
  listAnalysisFiles: vi.fn(async () => ({ analyses: [] })),
}))

vi.mock('../api/auth', () => ({
  me: vi.fn(async () => ({
    user: { id: 1, email: 'a@b.c', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
  })),
  login: vi.fn(async () => ({})),
  logout: vi.fn(async () => ({})),
}))

const dataset = {
  id: 1,
  generation: 'a'.repeat(32),
  can_delete: true,
  name: 'sample',
  source_filename: 'sample.csv',
  source_format: 'csv',
  row_count: 4,
  validation: { ok: true, message: 'Input data is valid.' },
  created_at: '2026-08-01T10:00:00Z',
  normalized: null,
}

const invalidDataset = {
  ...dataset,
  id: 2,
  name: 'bad',
  validation: { ok: false, message: 'Missing column: mu' },
}

beforeEach(() => {
  listDatasetsMock.mockReset()
  uploadDatasetMock.mockReset()
  deleteDatasetsMock.mockReset()
  listDatasetsMock.mockResolvedValue({ datasets: [dataset] })
})

describe('DatasetsPage', () => {
  it('renders the upload zone and dataset list', async () => {
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    expect(await screen.findByText('sample')).toBeInTheDocument()
    expect(screen.getByText('sample.csv')).toBeInTheDocument()
    expect(screen.getByText('4')).toBeInTheDocument()
  })

  it('uploads a file and shows the success banner', async () => {
    uploadDatasetMock.mockResolvedValue({ dataset: dataset })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    const file = new File(['time,lambda,mu,c\n'], 'segments.csv', { type: 'text/csv' })
    const input = screen.getByLabelText('File') as HTMLInputElement
    await user.upload(input, file)
    await user.click(screen.getByRole('button', { name: 'Upload dataset' }))
    await waitFor(() => {
      expect(uploadDatasetMock).toHaveBeenCalled()
    })
    expect(await screen.findByText('Input data is valid.')).toBeInTheDocument()
  })

  it('shows the validation failure message from the server', async () => {
    uploadDatasetMock.mockResolvedValue({ dataset: invalidDataset })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    const file = new File(['nope'], 'bad.csv', { type: 'text/csv' })
    await user.upload(screen.getByLabelText('File'), file)
    await user.click(screen.getByRole('button', { name: 'Upload dataset' }))
    expect(
      await screen.findByText((content) => content.includes('Missing column: mu')),
    ).toBeInTheDocument()
  })

  it('shows a translated upload error when the API rejects', async () => {
    uploadDatasetMock.mockRejectedValue({ response: { status: 422 } })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    const file = new File(['nope'], 'bad.csv', { type: 'text/csv' })
    await user.upload(screen.getByLabelText('File'), file)
    await user.click(screen.getByRole('button', { name: 'Upload dataset' }))
    expect(
      await screen.findByText((content) =>
        content.includes('Upload failed. Please check the file and try again.'),
      ),
    ).toBeInTheDocument()
  })

  it('deletes a dataset and refetches the list', async () => {
    deleteDatasetsMock.mockResolvedValue({ deleted_ids: [1] })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    await user.click(await screen.findByRole('checkbox', { name: 'Select sample.csv' }))
    await user.click(screen.getByRole('button', { name: 'Move selected to Trash' }))
    await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Move to Trash' }))
    await waitFor(() => {
      expect(deleteDatasetsMock).toHaveBeenCalledWith([{ id: 1, generation: dataset.generation }])
    })
  })

  it('drops every cached workflow result and marks current-dataset lookups stale after a delete', async () => {
    deleteDatasetsMock.mockResolvedValue({ deleted_ids: [1] })
    const queryClient = makeQueryClient()
    queryClient.setQueryData(['workflow', 7], { des_current: { params: { dataset_id: 1 } } })
    queryClient.setQueryData(['workflow', 8], { des_current: { params: { dataset_id: 5 } } })
    queryClient.setQueryData(['current', 7], { dataset: { id: 1 } })
    queryClient.setQueryData(['current', 7, 1], { dataset: { id: 1 } })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets', queryClient })
    await user.click(await screen.findByRole('checkbox', { name: 'Select sample.csv' }))
    await user.click(screen.getByRole('button', { name: 'Move selected to Trash' }))
    await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Move to Trash' }))
    await waitFor(() => expect(queryClient.getQueryData(['workflow', 7])).toBeUndefined())
    expect(queryClient.getQueryData(['workflow', 8])).toBeUndefined()
    expect(queryClient.getQueryState(['current', 7])?.isInvalidated).toBe(true)
    expect(queryClient.getQueryState(['current', 7, 1])?.isInvalidated).toBe(true)
  })

  it('drops the cached scenario statuses of every analysis after a delete', async () => {
    deleteDatasetsMock.mockResolvedValue({ deleted_ids: [1] })
    const queryClient = makeQueryClient()
    queryClient.setQueryData(['scenarios', 7], { scenarios: [{ id: 1, evidence_status: 'CURRENT' }] })
    queryClient.setQueryData(['scenarios', 8], { scenarios: [{ id: 2, evidence_status: 'CURRENT' }] })
    const user = userEvent.setup()
    renderWithProviders(<DatasetsPage />, { route: '/datasets', queryClient })
    await user.click(await screen.findByRole('checkbox', { name: 'Select sample.csv' }))
    await user.click(screen.getByRole('button', { name: 'Move selected to Trash' }))
    await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Move to Trash' }))
    await waitFor(() => expect(queryClient.getQueryData(['scenarios', 7])).toBeUndefined())
    expect(queryClient.getQueryData(['scenarios', 8])).toBeUndefined()
  })

  it('shows empty state when there are no datasets', async () => {
    listDatasetsMock.mockResolvedValue({ datasets: [] })
    renderWithProviders(<DatasetsPage />, { route: '/datasets' })
    expect(await screen.findByText('No datasets yet.')).toBeInTheDocument()
  })
})
