import { apiClient } from './client'
import type { CmdbApp } from './types'

export type PathLevel = 'critical' | 'warning' | 'not_connected'
export type PathFilter = 'problems' | 'critical' | 'warning' | 'not_connected' | 'all'

export interface PathCmdb {
  environment: string | null
  support_group: string | null
  apps: CmdbApp[]
  sox: boolean
  bia: boolean
  critical: boolean
  decom: boolean
}

export interface PathItem {
  vendor: 'pure' | 'hitachi'
  key: string
  array_name: string
  host_name: string
  level: PathLevel
  issue: 'no_paths' | 'single_controller' | 'single_port' | 'uneven' | 'unused_port' | 'partial' | 'other'
  reason: string
  volumes: number
  protocol?: string | null
  host_group?: string | null
  pure_status?: string | null
  pure_details?: string | null
  wwns?: number
  logged_in?: number
  ports?: number
  ports_logged_in?: number
  port_ids?: string[]
  collected_at?: string | null
  /** null = no CMDB match; absent = CMDB not read */
  cmdb?: PathCmdb | null
}

export interface HitachiPool {
  key: string
  array_name: string
  pool_id: number
  label: string | null
  status: string | null
  capacity_tb: number | null
  used_tb: number | null
  used_pct: number | null
  logical_capacity_tb: number | null
  subscribed_tb: number | null
  /** provisioned / logical (after data reduction) capacity, % */
  subscription_pct: number | null
  /** provisioned / physical capacity, % */
  physical_subscription_pct: number | null
  subscription_change_30d: number | null
  data_reduction: number | null
  threshold_warning_pct: number | null
  threshold_critical_pct: number | null
  subscription_limit_pct: number | null
  level: 'critical' | 'warning' | 'healthy'
  reason: string
  snapshot_date: string | null
}

export interface PathCounts { critical: number; warning: number; not_connected: number; healthy: number; no_volumes: number }
type Tally = { critical: number; warning: number; not_connected: number }

export interface PathThresholds { pool_sub_warn_pct: number; pool_sub_crit_pct: number }

export interface PathsSummary {
  available: boolean
  thresholds?: PathThresholds
  generated_at?: string
  counts: PathCounts
  sox_at_risk: number
  by_vendor: Record<string, Tally>
  arrays: (Tally & { array_name: string; vendor: string })[]
  pools: HitachiPool[]
  sources: Record<string, string>
  collected_at: Record<string, string | null>
}

export interface PathsList {
  available: boolean
  generated_at?: string
  thresholds?: PathThresholds
  total: number
  items: PathItem[]
  pools: HitachiPool[]
  counts: PathCounts
  sources: Record<string, string>
}

export const pathsApi = {
  summary: () => apiClient.get<PathsSummary>('/paths/summary').then((r) => r.data),
  list: (level: PathFilter = 'problems') =>
    apiClient.get<PathsList>('/paths', { params: { level } }).then((r) => r.data),
}

/** Path problems on one ORBITS array (case-insensitive). */
export function pathsFor(s: PathsSummary | undefined, array: string) {
  return s?.arrays.find((a) => a.array_name.toLowerCase() === array.toLowerCase())
}
