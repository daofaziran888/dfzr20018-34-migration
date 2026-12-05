/** 仓批编号迁移过渡接口封装：解析、凭据、消歧、改号、审计与订单参考档案。 */
import { request } from './client'

async function parse<T>(response: Response): Promise<T> {
  const body = await response.json().catch(() => null)
  if (!response.ok) {
    const detail = body?.detail
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') {
      throw new Error(detail.message)
    }
    if (typeof detail === 'string' && detail) throw new Error(detail)
    throw new Error(`迁移接口返回 ${response.status}`)
  }
  return body as T
}

export function migGet<T>(path: string): Promise<T> {
  return request(path).then(parse<T>)
}

export function migPost<T>(path: string, data: Record<string, unknown> = {}): Promise<T> {
  return request(path, { method: 'POST', body: JSON.stringify(data) }).then(parse<T>)
}

export type AnyRecord = Record<string, any>

export const migrationApi = {
  overview: () => migGet<AnyRecord>('/api/migration/overview'),
  getMode: () => migGet<{ mode: string; modes: string[] }>('/api/migration/mode'),
  setMode: (mode: string, actor = '管理员') =>
    migPost<AnyRecord>('/api/migration/mode', { mode, actor }),
  resolve: (payload: Record<string, unknown>) =>
    migPost<AnyRecord>('/api/migration/resolve', payload),
  previewResolve: (params: Record<string, string | number | undefined>) => {
    const query = new URLSearchParams()
    Object.entries(params).forEach(([k, v]) => {
      if (v !== undefined && v !== '') query.set(k, String(v))
    })
    return migGet<AnyRecord>(`/api/migration/resolve?${query.toString()}`)
  },
  batches: () => migGet<{ items: AnyRecord[]; duplicate_groups: AnyRecord[] }>('/api/migration/batches'),
  credentials: () => migGet<{ items: AnyRecord[]; total: number }>('/api/migration/credentials'),
  createCredential: (payload: Record<string, unknown>) =>
    migPost<AnyRecord>('/api/migration/credentials', payload),
  consumeCredential: (id: string, payload: Record<string, unknown>) =>
    migPost<AnyRecord>(`/api/migration/credentials/${encodeURIComponent(id)}/consume`, payload),
  requests: () => migGet<{ items: AnyRecord[]; total: number }>('/api/migration/requests'),
  resolveRequest: (id: string, payload: Record<string, unknown>) =>
    migPost<AnyRecord>(`/api/migration/requests/${encodeURIComponent(id)}/resolve`, payload),
  cancelRequest: (id: string) =>
    migPost<AnyRecord>(`/api/migration/requests/${encodeURIComponent(id)}/cancel`, {}),
  events: (limit = 200) =>
    migGet<{ items: AnyRecord[]; total: number }>(`/api/migration/events?limit=${limit}`),
  orderReference: (orderId: number | string) =>
    migGet<AnyRecord>(`/api/migration/orders/${orderId}/reference`),
  submitSubmission: (payload: Record<string, unknown>) =>
    migPost<AnyRecord>('/api/migration/submissions', payload),
  issuePurchase: (id: number | string, payload: Record<string, unknown> = {}) =>
    migPost<AnyRecord>(`/api/migration/purchase/${id}/issue`, payload),
  correctNumber: (warehouseId: number | string, payload: Record<string, unknown>) =>
    migPost<AnyRecord>(`/api/migration/warehouse/${warehouseId}/correct-number`, payload),
}
