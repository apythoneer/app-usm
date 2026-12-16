import { apiClient } from './client'

export type ReplicationLevel = 'critical' | 'warning' | 'healthy'

/** One replication relationship (ZFS project, Pure pod replica link, HPE Remote Copy group or link). */
export interface ReplicationItem {
  vendor: 'oracle' | 'pure' | 'hpe'
  kind: string
  source: string | null
  /** true / false: the array is enabled / disabled in ORBITS; null: not an ORBITS array. */
  source_monitored: boolean | null
  target: string | null
  target_monitored: boolean | null
  name: string | null
  target_name: string | null
  mode: string | null
  state: string | null
  level: ReplicationLevel
  reason: string
  lag_seconds: number | null
  last_sync: string | null
  volumes: number | null
  collected_at: string | null
}

export interface ReplicationResponse {
  generated_at: string
  thresholds: { warn_hours: number; crit_hours: number }
  sources: Record<string, string>
  as_of: Record<string, string>
  counts: Record<ReplicationLevel, number>
  items: ReplicationItem[]
}

export const replicationApi = {
  list: () => apiClient.get<ReplicationResponse>('/replication', { timeout: 60_000 }).then((r) => r.data),
}

/** 2 -> "2 s", 550 -> "9 min", 7944 -> "2.2 h", 3582565 -> "41.5 days" (same as the API's reasons). */
export function fmtLag(s: number | null | undefined): string {
  if (s == null) return '—'
  const v = Math.max(0, s)
  if (v < 90) return `${v.toFixed(0)} s`
  if (v < 5400) return `${(v / 60).toFixed(0)} min`
  if (v < 172800) return `${(v / 3600).toFixed(1)} h`
  return `${(v / 86400).toFixed(1)} days`
}
