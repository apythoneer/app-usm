import { apiClient } from './client'

export type InventoryLevel = 'critical' | 'warning' | 'ok' | 'unprobed'
export type ReachVerdict = 'all' | 'some' | 'none' | 'unprobed'

/** One runner's latest probe of an array (daily, from the inventory platform). */
export interface ReachProbe {
  runner: string
  zone: string
  reachable: boolean
  dns_ok: boolean | null
  ports_tested: number[]
  ports_open: number[]
  tls_ok: boolean | null
  http_status: number | null
  latency_ms: number | null
  error: string | null
  best_address: string | null
  collected_at: string | null
}

/** An open difference between the storage inventory sheet and what the array reports. */
export interface DriftItem {
  id: number
  device: string
  target_key: string | null
  category: string
  field: string
  kind: string
  severity: string
  sheet_value: string | null
  observed_value: string | null
  proposed_value: string | null
  needs_human: boolean
  first_seen_at: string | null
  last_seen_at: string | null
  text: string
  vendor?: string | null
}

export interface InventoryItem {
  array_name: string
  vendor: string
  model: string | null
  group: string | null
  /** The collector zone that polls it (aws, azure). */
  zone: string
  target_key: string | null
  health: string | null
  health_reason: string | null
  probes: ReachProbe[]
  verdict: ReachVerdict
  level: InventoryLevel
  reach_level: InventoryLevel
  reason: string
  wrong_zone?: boolean
  suggest_zone?: string
  drift: DriftItem[]
  drift_open: number
  drift_info: number
  /** Offline in ORBITS and no runner reaches it on the network. */
  explains_offline: boolean
  /** Offline in ORBITS although its collector zone reaches it: credentials or collector. */
  offline_reachable: boolean
}

export interface InventoryRunner { id: string; zone: string; targets: number; last_probe: string | null }

export interface InventorySummary {
  generated_at: string
  home_zone: string
  runners: InventoryRunner[]
  counts: Record<InventoryLevel, number>
  reach: Record<ReachVerdict, number>
  unreachable: number
  wrong_zone: number
  offline_explained: number
  offline_reachable: number
  drift: { arrays: number; open: number; info: number; by_field: Record<string, number>; sheet_only: number }
  worst: Pick<InventoryItem, 'array_name' | 'vendor' | 'level' | 'reason' | 'verdict' | 'zone' | 'health'
    | 'explains_offline' | 'drift_open' | 'wrong_zone'>[]
}

export interface InventoryList extends Omit<InventorySummary, 'worst'> {
  total: number
  items: InventoryItem[]
  sheet_only: DriftItem[]
}

export const inventoryApi = {
  summary: () => apiClient.get<InventorySummary>('/inventory/summary', { timeout: 90_000 }).then((r) => r.data),
  /** Every enabled array; the page and the Fleet panel filter it client-side (about a hundred rows). */
  all: () => apiClient.get<InventoryList>('/inventory', { timeout: 90_000, params: { level: 'all' } }).then((r) => r.data),
}

export function zoneLabel(z: string): string {
  return z.length <= 3 ? z.toUpperCase() : z.charAt(0).toUpperCase() + z.slice(1)
}

export const FIELD_LABEL: Record<string, string> = {
  code_level: 'Code level', serial: 'Serial', model: 'Model', alive: 'Not seen', fqdn: 'FQDN',
}
