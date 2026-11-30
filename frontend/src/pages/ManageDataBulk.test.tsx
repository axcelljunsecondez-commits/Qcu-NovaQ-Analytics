import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DatasetOut } from '../api/types'
import { renderWithProviders } from '../test/test-utils'
import { DatasetsPage } from './DatasetsPage'

const requests = vi.hoisted(() => ({
  list: vi.fn(),
  delete: vi.fn(),
  analyses: vi.fn(),
  deleteAnalysis: vi.fn(),
}))
vi.mock('../api/datasets', () => ({
  listDatasets: requests.list,
  deleteDatasets: requests.delete,
  uploadDataset: vi.fn(),
}))
vi.mock('../api/analyses', () => ({
  listAnalysisFiles: requests.analyses,
  deleteAnalysis: requests.deleteAnalysis,
}))

function file(id: number, name: string, canDelete: boolean): DatasetOut {
  return {
    id,
    generation: id.toString(16).padStart(32, '0'),
    analysis_id: 1,
    name,
    source_filename: name,
    source_format: 'csv',
    row_count: 1,
    validation: { ok: true, message: 'Valid' },
    created_at: '2026-11-29T00:00:00Z',
    normalized: null,
    can_delete: canDelete,
  }
}

describe('Manage Data', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    requests.analyses.mockResolvedValue({ analyses: [] })
  })

  it('confirms deletion of an archived analysis and refreshes its uploaded data', async () => {
    requests.list.mockResolvedValue({ datasets: [file(1, 'planning.csv', false)] })
    const generation = 'a'.repeat(32)
    requests.analyses.mockResolvedValue({
      analyses: [{ id: 1, name: 'Duplicate analysis', generation, trash_version: 2, archived_at: '2026-11-29' }],
    })
    requests.deleteAnalysis.mockImplementation(async () => {
      requests.list.mockResolvedValue({ datasets: [] })
      requests.analyses.mockResolvedValue({ analyses: [] })
      return { receipt: 'b'.repeat(32), expires_at: '2026-12-06T01:02:03Z' }
    })
    renderWithProviders(<DatasetsPage />)

    const uploaded = screen.getByRole('region', { name: 'Uploaded Data' })
    expect(await within(uploaded).findByRole('checkbox', { name: 'Select planning.csv' })).toBeDisabled()
    const analyses = screen.getByRole('region', { name: 'My Analysis Files' })
    const trigger = await within(analyses).findByRole('button', { name: 'Move Duplicate analysis to Trash' })
    fireEvent.click(trigger)
    const dialog = screen.getByRole('alertdialog', { name: 'Move Duplicate analysis to Trash?' })
    expect(within(dialog).getByText(/its uploaded data, and its saved results/)).toBeVisible()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(requests.deleteAnalysis).not.toHaveBeenCalled()
    fireEvent.click(trigger)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Move to Trash' }))

    await waitFor(() => expect(requests.deleteAnalysis).toHaveBeenCalledWith(1, generation, 2))
    expect(await within(uploaded).findByText('No datasets yet.')).toBeVisible()
    expect(await within(analyses).findByText('No analysis files yet.')).toBeVisible()
    const savedReceipt = await screen.findByText('b'.repeat(32))
    expect(savedReceipt.closest('li')?.querySelector('time')).toHaveAttribute('datetime', '2026-12-06T01:02:03Z')
  })

  it('protects ineligible uploads and deletes a confirmed selection only', async () => {
    const current = file(1, 'planning.csv', false)
    const first = { ...file(2, 'old.csv', true), trash_version: 0 }
    const second = file(3, 'test.csv', true)
    requests.list.mockResolvedValue({ datasets: [current, first, second] })
    requests.delete.mockImplementation(async () => {
      requests.list.mockResolvedValue({ datasets: [current] })
      return {
        deleted_ids: [2, 3],
        receipts: [
          { receipt: 'c'.repeat(32), name: 'old.csv', expires_at: '2026-12-06T01:02:03Z' },
          { receipt: 'd'.repeat(32), name: 'test.csv', expires_at: '2026-12-06T01:02:03Z' },
        ],
      }
    })
    renderWithProviders(<DatasetsPage />)

    expect(screen.getByRole('link', { name: 'Back to My Analyses' })).toHaveAttribute('href', '/analyses')
    expect(await screen.findByRole('checkbox', { name: 'Select planning.csv' })).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select all available files' }))
    expect(screen.getByText('2 selected')).toBeVisible()
    const deleteButton = screen.getByRole('button', { name: 'Move selected to Trash' })
    fireEvent.click(deleteButton)
    const dialog = screen.getByRole('alertdialog', { name: 'Move 2 uploaded files to Trash?' })
    expect(dialog).toHaveTextContent('old.csv, test.csv')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(requests.delete).not.toHaveBeenCalled()

    fireEvent.click(deleteButton)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Move to Trash' }))
    expect(await screen.findByText('2 uploaded files moved to Trash.')).toBeVisible()
    expect(screen.getByText('c'.repeat(32)).closest('li')).toHaveTextContent('old.csv')
    expect(screen.getByText('d'.repeat(32)).closest('li')).toHaveTextContent('test.csv')
    expect(requests.delete).toHaveBeenCalledExactlyOnceWith([
      { id: 2, generation: first.generation, trash_version: 0 },
      { id: 3, generation: second.generation },
    ])
    await waitFor(() => expect(screen.queryByRole('checkbox', { name: 'Select old.csv' })).not.toBeInTheDocument())
    expect(screen.getByRole('checkbox', { name: 'Select planning.csv' })).toBeDisabled()
  })
})
