import { apiClient } from './client'

export type QuotaLevel = 'critical' | 'warning' | 'healthy' | 'soft'

/** One tree quota (ONTAP qtree or Unity tree). Capacity in TiB. */
export interface Quota {
  id: string
  system: string
  system_key: string
  vendor: 'netapp' | 'dell'
  orbits_array: string | null
  /** qtree name (ONTAP) or tree path (Unity). */
  name: string
  /** "svm / volume" (ONTAP) or the file system (Unity). */
  container: string | null
  used_tb: number | null
  hard_tb: number | null
  soft_tb: number | null
  files_used: number | null
  files_hard: number | null
  growth_tb: number | null
  growth_per_day_tb: number | null
  growth_days: number | null
  level: QuotaLevel
  reason: string
  pct: number | null
  soft_pct: number | null
  files_pct?: number | null
  full_in_days: number | null
  full_date: string | null
}

export interface QuotaSystem {
  key: string
  name: string
  vendor: 'netapp' | 'dell'
  orbits_array: string | null
  orbits_arrays: string[]
  quotas: number
  critical: number
  warning: number
  soft_over: number
  not_listed: number
  collected_at: string | null
}

export interface QuotaThresholds {
  warn_pct: number
  crit_pct: number
  full_warn_days: number
  full_crit_days: number
  growth_days: number
}

export interface QuotaSummary {
  generated_at: string
  thresholds: QuotaThresholds
  counts: Record<QuotaLevel | 'soft_over' | 'not_listed', number>
  systems: QuotaSystem[]
  worst: Quota[]
  /** The quota that fills soonest at its 30-day rate (not already full). */
  soonest: Quota | null
}

export interface QuotaPage {
  generated_at: string
  thresholds: QuotaThresholds
  total: number
  offset: number
  items: Quota[]
}

export type QuotaFilter = 'problems' | 'limited' | 'soft' | 'all'

export const quotasApi = {
  summary: () => apiClient.get<QuotaSummary>('/quotas/summary', { timeout: 60_000 }).then((r) => r.data),
  list: (p: { level?: QuotaFilter; system?: string | null; q?: string; limit?: number; offset?: number }) =>
    apiClient
      .get<QuotaPage>('/quotas', {
        timeout: 60_000,
        params: {
          level: p.level && p.level !== 'all' ? p.level : undefined,
          system: p.system || undefined,
          q: p.q || undefined,
          limit: p.limit ?? 200,
          offset: p.offset ?? 0,
        },
      })
      .then((r) => r.data),
}

/** Systems whose quotas belong to this ORBITS array (A400 clusters have two node entries). */
export function systemsFor(summary: QuotaSummary | undefined, arrayName: string): QuotaSystem[] {
  const n = arrayName.toLowerCase()
  return (summary?.systems ?? []).filter((s) => s.orbits_arrays.some((a) => a.toLowerCase() === n))
}
