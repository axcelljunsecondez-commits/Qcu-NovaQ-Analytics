import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { DatasetOut } from '../api/types'
import { renderWithProviders } from '../test/test-utils'
import { DatasetsPage } from './DatasetsPage'

const requests = vi.hoisted(() => ({
  list: vi.fn(),
  delete: vi.fn(),
}))
vi.mock('../api/datasets', () => ({
  listDatasets: requests.list,
  deleteDatasets: requests.delete,
  uploadDataset: vi.fn(),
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
  })

  it('protects ineligible uploads and deletes a confirmed selection only', async () => {
    const current = file(1, 'planning.csv', false)
    const first = file(2, 'old.csv', true)
    const second = file(3, 'test.csv', true)
    requests.list.mockResolvedValue({ datasets: [current, first, second] })
    requests.delete.mockImplementation(async () => {
      requests.list.mockResolvedValue({ datasets: [current] })
      return { deleted_ids: [2, 3] }
    })
    renderWithProviders(<DatasetsPage />)

    expect(screen.getByRole('link', { name: 'Back to My Analyses' })).toHaveAttribute('href', '/analyses')
    expect(await screen.findByRole('checkbox', { name: 'Select planning.csv' })).toBeDisabled()
    fireEvent.click(screen.getByRole('checkbox', { name: 'Select all available files' }))
    expect(screen.getByText('2 selected')).toBeVisible()
    const deleteButton = screen.getByRole('button', { name: 'Delete selected' })
    fireEvent.click(deleteButton)
    const dialog = screen.getByRole('alertdialog', { name: 'Delete 2 uploaded files?' })
    expect(dialog).toHaveTextContent('old.csv, test.csv')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(requests.delete).not.toHaveBeenCalled()

    fireEvent.click(deleteButton)
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete selected' }))
    expect(await screen.findByText('2 uploaded files deleted.')).toBeVisible()
    expect(requests.delete).toHaveBeenCalledExactlyOnceWith([
      { id: 2, generation: first.generation },
      { id: 3, generation: second.generation },
    ])
    await waitFor(() => expect(screen.queryByRole('checkbox', { name: 'Select old.csv' })).not.toBeInTheDocument())
    expect(screen.getByRole('checkbox', { name: 'Select planning.csv' })).toBeDisabled()
  })
})
