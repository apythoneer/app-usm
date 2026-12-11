import { apiClient } from './client'

/** One Commvault backup job (stormart.cvlt_backupjobsummary). */
export interface BackupJob {
  job_id: number
  client_name: string | null
  workload: string | null
  agent: string | null
  subclient: string | null
  start_time: string | null
  end_time: string | null
  duration_mins: number | null
  /** Bytes — the source column is named *_gb but holds bytes. */
  data_bytes: number | null
  job_status: string | null
  failure_reason: string | null
}

export interface BackupJobsResponse {
  generated_at: string
  window_days: number
  bucket: 'hour' | 'day'
  total: number
  clients: number
  data_bytes: number
  written_bytes: number
  avg_dedup: number | null
  by_status: Record<string, number>
  by_workload: { workload: string | null; n: number; failed: number }[]
  dedup_series: { bucket: string; avg_dedup: number; n: number }[]
  rows: BackupJob[]
}

export interface BackupStatusResponse {
  last_run: {
    started_at: string | null
    finished_at: string | null
    status: string | null
    error: string | null
  } | null
  last_success_at: string | null
  last_loaded_at: string | null
  schedule: string
}

export type CoverageStatus = 'protected' | 'at_risk' | 'not_backed_up'

/** One CMDB server behind ORBITS array hosts, and its Commvault backup state. */
export interface CoverageRow {
  server: string
  environment: string | null
  support_group: string | null
  physical_virtual: string | null
  os: string | null
  apps: string[]
  sox: boolean
  bia: boolean
  critical: boolean
  arrays: string[]
  vendors: string[]
  /** Host names on the arrays that resolve to this server (max 10) */
  array_hosts: string[]
  status: CoverageStatus
  last_success: string | null
  last_job: string | null
  last_job_status: string | null
  jobs_window: number
  failed_window: number
}

export interface CoverageResponse {
  generated_at: string
  environment: string
  days: number
  /** Oldest Commvault job loaded: "no backup" means none since this time */
  data_since: string | null
  summary: {
    servers: number
    protected: number
    at_risk: number
    not_backed_up: number
    sox_gaps: number
    critical_gaps: number
    array_hosts_not_in_cmdb: number
    hypervisors_excluded: number
  }
  /** Servers per CMDB environment (all, before the environment filter) */
  environments: Record<string, number>
  rows: CoverageRow[]
}

export const backupApi = {
  coverage: (params: { env: string; days: number }) =>
    apiClient.get<CoverageResponse>('/backup/coverage', { params, timeout: 90_000 }).then((r) => r.data),

  jobs: (params: { window: number; client?: string; status?: string; limit?: number }) =>
    apiClient
      .get<BackupJobsResponse>('/backup/jobs', { params, timeout: 60_000 })
      .then((r) => r.data),

  status: () => apiClient.get<BackupStatusResponse>('/backup/status').then((r) => r.data),
}
