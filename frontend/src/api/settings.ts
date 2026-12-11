import { apiClient } from './client'
import type { DBTableInfo, ManagedArray, ManagedArrayCreate, ArrayVerifyResult } from './types'

export interface SeverityRule {
  vendor: string
  field: string
  op: string
  value: string
  severity: string
  enabled: boolean
  note: string
}

export interface MuteRule {
  vendor: string
  field: string
  op: string
  value: string
  enabled: boolean
  note: string
}

export interface PagingScope {
  targets: string[]        // "vendor|location", e.g. "pure|Cloud-AZU"
  severities: string[]     // "critical" | "warning"
  mute: MuteRule[]
}

export interface PagingCell { arrays: number; critical: number; warning: number }

export interface PagingScopeResponse {
  saved: boolean
  scope: PagingScope
  matrix: { vendors: string[]; locations: string[]; cells: Record<string, PagingCell> }
}

export const managedArraysApi = {
  list: () =>
    apiClient.get<ManagedArray[]>('/arrays/managed').then((r) => r.data),

  add: (data: ManagedArrayCreate) =>
    apiClient.post<ManagedArray>('/arrays/managed', data).then((r) => r.data),

  update: (name: string, data: { vendor?: string; group_label?: string; cred_key?: string; enabled?: boolean; array_fqdn?: string; mgmt_ip?: string; monitoring_status?: string; phase_out?: boolean }) =>
    apiClient.put<ManagedArray>(`/arrays/managed/${encodeURIComponent(name)}`, data).then((r) => r.data),

  remove: (name: string) =>
    apiClient.delete(`/arrays/managed/${encodeURIComponent(name)}`).then((r) => r.data),

  verify: (name: string) =>
    apiClient.post<ArrayVerifyResult>(`/arrays/managed/${encodeURIComponent(name)}/verify`).then((r) => r.data),
}

export interface DatadogSendError {
  at: string | null
  detail: string
  /** e.g. "page for <array>", "recovery for <array>", "test event" */
  action: string
}

export interface DatadogTestResult {
  ok: boolean
  /** false = never left ORBITS (Datadog off, no API key, not reachable) */
  sent: boolean
  http_status: number | null
  detail: string
  event_id: string
  event_url: string
  sent_at: string
  title: string
  tags: string[]
  /** Datadog's response body, as returned */
  response: unknown
}

export const settingsApi = {
  get: () => apiClient.get('/settings').then((r) => r.data),

  updateNotifications: (url: string) =>
    apiClient.put('/settings/notifications', { teams_webhook_url: url }).then((r) => r.data),

  testNotifications: () =>
    apiClient.post('/settings/notifications/test').then((r) => r.data),

  getDatadogPaging: () =>
    apiClient.get<{
      integration_configured: boolean
      runtime_enabled: boolean
      paging_active: boolean
      since: string | null
      notify_groups: string
      env: string
      events_url: string
      cred_key: string
      /** When Datadog last accepted an event (collector page/recovery or a test). */
      last_ok_at: string | null
      /** The latest failed post: why, and what was being sent. */
      last_error: DatadogSendError | null
    }>('/settings/datadog-paging').then((r) => r.data),

  validateDatadog: () =>
    apiClient.post<{ ok: boolean; detail: string }>('/settings/datadog-validate').then((r) => r.data),

  sendDatadogTest: () =>
    apiClient.post<DatadogTestResult>('/settings/datadog-test', undefined, { timeout: 30_000 }).then((r) => r.data),

  getDatadogScope: () =>
    apiClient.get<PagingScopeResponse>('/settings/datadog-scope').then((r) => r.data),

  setDatadogScope: (scope: PagingScope) =>
    apiClient.put('/settings/datadog-scope', scope).then((r) => r.data),

  setDatadogPaging: (enabled: boolean) =>
    apiClient.post('/settings/datadog-paging', { enabled }).then((r) => r.data),

  getSeverityOverrides: () =>
    apiClient.get<{ rules: SeverityRule[] }>('/settings/severity-overrides').then((r) => r.data),

  setSeverityOverrides: (rules: SeverityRule[]) =>
    apiClient.put('/settings/severity-overrides', rules).then((r) => r.data),

  getDatabaseInfo: () =>
    apiClient.get<DBTableInfo[]>('/settings/database').then((r) => r.data),

  getLogs: (lines = 500) =>
    apiClient.get<{ lines: number; data: string[] }>('/settings/logs', { params: { lines } }).then((r) => r.data),

  updateJobInterval: (jobId: string, seconds: number) =>
    apiClient.put(`/scheduler/jobs/${encodeURIComponent(jobId)}/interval`, { seconds }).then((r) => r.data),

  getKeePassEntries: () =>
    apiClient.get<{ groups: Record<string, string[]>; total_entries: number }>('/settings/keepass-entries').then((r) => r.data),

  triggerInventorySync: () =>
    apiClient.post('/settings/inventory-sync').then((r) => r.data),

  getInventorySummary: () =>
    apiClient.get('/settings/inventory-summary').then((r) => r.data),
}
