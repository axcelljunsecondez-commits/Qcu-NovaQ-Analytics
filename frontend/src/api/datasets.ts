import { http } from '../lib/http'
import type { DatasetOut } from './types'

export const listDatasets = async (analysisId?: number): Promise<{ datasets: DatasetOut[] }> => {
  const res = await http.get<{ datasets: DatasetOut[] }>('/datasets', {
    params: analysisId ? { analysis_id: analysisId } : undefined,
  })
  return res.data
}

export const getDataset = async (id: number): Promise<{ dataset: DatasetOut }> => {
  const res = await http.get<{ dataset: DatasetOut }>(`/datasets/${id}`)
  return res.data
}

export const uploadDataset = async (
  file: File,
  name?: string,
): Promise<{ dataset: DatasetOut }> => {
  const formData = new FormData()
  formData.append('file', file)
  if (name) {
    formData.append('name', name)
  }
  const res = await http.post<{ dataset: DatasetOut }>('/datasets', formData)
  return res.data
}

export const deleteDataset = async (id: number): Promise<unknown> => {
  const res = await http.delete(`/datasets/${id}`)
  return res.data
}

export const deleteDatasets = async (datasets: { id: number; generation: string }[]): Promise<{ deleted_ids: number[] }> => {
  const res = await http.post<{ deleted_ids: number[] }>('/datasets/bulk-delete', { datasets })
  return res.data
}
