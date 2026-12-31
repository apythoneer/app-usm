import { apiClient } from './client'
import type { CmdbSummary, Host, PaginatedResponse } from './types'

export interface HostListParams {
  array_name?: string; search?: string; vendor?: string
  /** CMDB environment (PRODUCTION, TEST, ...); 'none' = no CMDB match */
  environment?: string
  sox?: boolean
  owner?: string
  decom?: boolean
  limit?: number; offset?: number; sort_by?: string; sort_dir?: string
}

export const hostsApi = {
  list: (params?: HostListParams) =>
    apiClient.get<PaginatedResponse<Host> & { cmdb_available?: boolean }>('/hosts', { params }).then((r) => r.data),

  groups: (array_name?: string) =>
    apiClient.get('/hosts/groups', { params: array_name ? { array_name } : {} }).then((r) => r.data),

  cmdbSummary: (params?: { array_name?: string; vendor?: string }) =>
    apiClient.get<CmdbSummary>('/hosts/cmdb-summary', { params }).then((r) => r.data),
}
