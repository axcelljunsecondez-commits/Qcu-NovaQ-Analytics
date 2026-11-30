import { http } from '../lib/http'

export interface TrashReceipt {
  receipt: string
  expires_at: string
}

export interface TrashItem extends TrashReceipt {
  kind: 'analysis' | 'dataset'
  name: string
  owner_email: string
  dataset_count: number
  scenario_count: number
  job_count: number
}

export async function findTrashItem(receipt: string): Promise<TrashItem> {
  const { data } = await http.post<TrashItem>('/admin/trash/lookup', { receipt })
  if (data.receipt !== receipt) throw new Error('Unexpected Trash receipt')
  return data
}

export async function restoreTrashItem(receipt: string): Promise<void> {
  await http.post('/admin/trash/restore', { receipt })
}
