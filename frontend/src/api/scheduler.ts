import { apiClient } from './client'

/** Last-run status a collector job reports (GET /scheduler/status). Empty until its first run. */
export interface JobStatus {
  last_run?: string | null
  last_success?: string | null
  arrays_total?: number
  arrays_success?: number
  last_errors?: unknown[]
  error?: string | null
}

export interface SchedulerJob {
  id: string
  next_run: string | null
  trigger: string
  status: JobStatus
}

export interface SchedulerStatus {
  running: boolean
  registered_collectors: Record<string, string[]>
  jobs: SchedulerJob[]
}

export const schedulerApi = {
  status: () => apiClient.get<SchedulerStatus>('/scheduler/status').then((r) => r.data),
}

/** Per-vendor metrics reach: arrays that answered the last run / arrays configured. */
export interface CollectorReach {
  vendor: string
  ok: number
  total: number
  lastRun: string | null
}

export function collectorReach(s?: SchedulerStatus): CollectorReach[] {
  if (!s) return []
  return s.jobs
    .filter((j) => j.id.endsWith('_metrics') && j.status && j.status.arrays_total != null)
    .map((j) => ({
      vendor: j.id.replace(/_metrics$/, ''),
      ok: j.status.arrays_success ?? 0,
      total: j.status.arrays_total ?? 0,
      lastRun: j.status.last_run ?? null,
    }))
    .filter((r) => r.total > 0)
}

/** Newest metrics-collection run across vendors (ISO string), or null. */
export function lastCollection(s?: SchedulerStatus): string | null {
  const runs = collectorReach(s).map((r) => r.lastRun).filter((x): x is string => !!x).sort()
  return runs.length ? runs[runs.length - 1] : null
}
