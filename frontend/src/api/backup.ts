import { apiClient } from './client'
import type { CmdbApp } from './types'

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

/** CMDB context of a Commvault client's server (null = no CMDB match). */
export interface ClientCmdb {
  environment: string | null
  support_group: string | null
  apps: CmdbApp[]
  sox: boolean
  critical: boolean
  decom: boolean
}

export interface SuccessDay {
  date: string
  success_rate: number | null
  completed: number
  cwe: number
  cww: number
  failed: number
  killed: number
  no_run: number
  delayed: number
  committed: number
}

export interface DiskLibrary {
  name: string
  used_tb: number
  total_tb: number | null
  used_pct: number | null
  /** least-squares change of consumed space over the last trend_months months */
  trend_tb_per_month: number | null
  change_12m_tb: number | null
  full_in_months: number | null
  level: 'critical' | 'warning' | 'ok'
  reason: string
  series: { month: string; used_tb: number }[]
}

export interface BackupIncident {
  number: string
  /** ServiceNow link (only service-now.com https links are passed through) */
  url: string | null
  client: string
  agent: string
  instance: string
  backupset: string
  subclient: string
  reason: string
  cmdb: ClientCmdb | null
}

export interface BackupInsights {
  generated_at: string
  success?: {
    series: SuccessDay[]
    last: SuccessDay | null
    avg_30d: number | null
    avg_prev_30d: number | null
    by_year: Record<string, number>
    since: string | null
  }
  libraries?: {
    month: string | null
    items: DiskLibrary[]
    retired: { name: string; last_month: string }[]
    used_tb: number
    total_tb: number
    used_pct: number | null
  }
  failing_3_days?: { client: string; agent: string; subclient: string; cmdb: ClientCmdb | null;
                     incidents: { number: string; url: string | null }[] }[]
  incidents?: BackupIncident[]
  licenses?: { month: string | null; used_tb: number;
               items: { agent: string; used_tb: number; change_12m_tb: number; since: string }[] }
  sources: Record<string, string>
  thresholds: { library_warn_pct: number; library_crit_pct: number; library_full_warn_months: number;
                library_full_crit_months: number; trend_months: number }
}

export const backupApi = {
  coverage: (params: { env: string; days: number }) =>
    apiClient.get<CoverageResponse>('/backup/coverage', { params, timeout: 90_000 }).then((r) => r.data),

  jobs: (params: { window: number; client?: string; status?: string; limit?: number }) =>
    apiClient
      .get<BackupJobsResponse>('/backup/jobs', { params, timeout: 60_000 })
      .then((r) => r.data),

  status: () => apiClient.get<BackupStatusResponse>('/backup/status').then((r) => r.data),

  insights: () => apiClient.get<BackupInsights>('/backup/insights', { timeout: 60_000 }).then((r) => r.data),
}
