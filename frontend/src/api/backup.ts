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

export const backupApi = {
  jobs: (params: { window: number; client?: string; status?: string; limit?: number }) =>
    apiClient
      .get<BackupJobsResponse>('/backup/jobs', { params, timeout: 60_000 })
      .then((r) => r.data),

  status: () => apiClient.get<BackupStatusResponse>('/backup/status').then((r) => r.data),
}
