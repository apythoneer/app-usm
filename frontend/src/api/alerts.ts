import { apiClient } from './client'
import type { Alert, Severity, PaginatedResponse } from './types'

export const alertsApi = {
  list: (params?: {
    array_name?: string
    severity?: Severity
    vendor?: string
    resolved?: boolean
    /** true = only alerts sent to Datadog */
    paged?: boolean
    limit?: number
    offset?: number
    sort_by?: string
    sort_dir?: string
    /** exact event name */
    event?: string
    /** Active view only: 'event' = one row per array + event (component_count on each) */
    group?: 'event'
  }) =>
    apiClient.get<PaginatedResponse<Alert>>('/alerts', { params }).then((r) => r.data),
}
