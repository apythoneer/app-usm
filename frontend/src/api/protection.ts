import { apiClient } from './client'
import type { CmdbContext } from './types'

export type ProtectionLevel = 'critical' | 'warning' | 'none' | 'ok'
export type ProtectionFilter = 'problems' | ProtectionLevel | 'all'

export interface ProtectionItem {
  vendor: 'pure' | 'netapp' | 'hpe' | 'hitachi' | 'oracle' | 'dell'
  key: string
  array_name: string
  volume: string
  level: ProtectionLevel
  reason: string
  last_snapshot: string | null
  age_hours: number | null
  snapshots: number
  /** protection groups + schedule (Pure), snapshot policy (ONTAP), remote copy group (HPE) */
  policy: string | null
  size_tb: number | null
  anti_ransomware?: string | null
  /** null = no CMDB match (or a healthy volume, which is not looked up) */
  cmdb: CmdbContext | null
}

type Tally = Record<ProtectionLevel, number> & { total: number; coverage_pct: number | null }

export interface ProtectionSummary {
  available: boolean
  generated_at?: string
  total: number
  counts: Record<ProtectionLevel, number>
  coverage_pct: number | null
  sox: Record<Exclude<ProtectionLevel, 'ok'>, number>
  cmdb_available: boolean
  by_vendor: Record<string, Tally>
  arrays: (Tally & { array_name: string; vendor: string })[]
  worst: ProtectionItem[]
  sources: Record<string, string>
  thresholds: { stale_hours: number; history_days: number }
}

export interface ProtectionList {
  available: boolean
  generated_at?: string
  total: number
  items: ProtectionItem[]
}

export interface ProtectionQuery {
  level?: ProtectionFilter
  vendor?: string
  array?: string
  sox?: boolean
  q?: string
  limit?: number
}

export const protectionApi = {
  summary: () => apiClient.get<ProtectionSummary>('/protection/summary').then((r) => r.data),
  list: (p: ProtectionQuery) =>
    apiClient.get<ProtectionList>('/protection', {
      params: { level: p.level ?? 'problems', vendor: p.vendor || undefined, array: p.array || undefined,
                sox: p.sox || undefined, q: p.q || undefined, limit: p.limit ?? 100 },
    }).then((r) => r.data),
}

/** Snapshot coverage of one ORBITS array (case-insensitive). */
export function protectionFor(s: ProtectionSummary | undefined, array: string) {
  return s?.arrays.find((a) => a.array_name.toLowerCase() === array.toLowerCase())
}

export function ageText(hours: number | null): string {
  if (hours == null) return '—'
  return hours < 48 ? `${Math.max(Math.round(hours), 1)} h ago` : `${Math.round(hours / 24).toLocaleString()} d ago`
}
