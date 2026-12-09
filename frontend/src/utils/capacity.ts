// ── Capacity policy: one definition for every page ──────────────────────────
// Mirrors backend app/services/capacity_policy.py (CAPACITY_RESERVE_PCT,
// CAPACITY_WARN_PCT, CAPACITY_CRIT_PCT).
//
//  * Effective usable = the vendor's usable capacity less an operating reserve
//    (25% by default): 1 PB usable counts as 750 TB effective usable.
//  * Utilisation % and its colours are measured against effective usable
//    (used / effective usable). It can exceed 100% — shown as is, red.
//  * Amber at >= 65%, red at >= 75% (of effective usable).
//
// The reserve % comes from the API (useCapacityPolicy / `capacity_reserve_pct`
// on the capacity responses) so labels show the configured value.

import { useQuery } from '@tanstack/react-query'
import { arraysApi } from '@/api/arrays'
import type { CapacityPolicy } from '@/api/types'

export const CAPACITY_WARN_PCT = 65
export const CAPACITY_CRIT_PCT = 75
export const DEFAULT_CAPACITY_RESERVE_PCT = 25

export type CapacityLevel = 'ok' | 'warning' | 'critical' | 'unknown'

export function capacityLevel(pct?: number | null): CapacityLevel {
  if (pct == null || !Number.isFinite(pct)) return 'unknown'
  if (pct >= CAPACITY_CRIT_PCT) return 'critical'
  if (pct >= CAPACITY_WARN_PCT) return 'warning'
  return 'ok'
}

/** Fill class for a utilisation bar. */
export function capacityBarClass(pct?: number | null): string {
  switch (capacityLevel(pct)) {
    case 'critical': return 'bg-red-500'
    case 'warning':  return 'bg-amber-500'
    case 'ok':       return 'bg-brand-500'
    default:         return 'bg-gray-600'
  }
}

/** Text class for a utilisation figure. */
export function capacityTextClass(pct?: number | null): string {
  switch (capacityLevel(pct)) {
    case 'critical': return 'text-red-400 font-medium'
    case 'warning':  return 'text-amber-400'
    default:         return 'text-gray-300'
  }
}

/** Hex colour (charts / inline styles). */
export function capacityHex(pct?: number | null): string {
  switch (capacityLevel(pct)) {
    case 'critical': return '#ef4444'
    case 'warning':  return '#f59e0b'
    default:         return '#3b82f6'
  }
}

/** Vendor usable -> effective usable (same unit). */
export function effectiveUsable(usable: number, reservePct = DEFAULT_CAPACITY_RESERVE_PCT): number {
  return usable * (1 - reservePct / 100)
}

/** used / effective usable * 100; null when there is no usable figure. */
export function effectiveUtilPct(
  used?: number | null, usable?: number | null, reservePct = DEFAULT_CAPACITY_RESERVE_PCT,
): number | null {
  if (used == null || usable == null) return null
  const eff = effectiveUsable(usable, reservePct)
  return eff > 0 ? (used / eff) * 100 : null
}

/** "Effective usable (−25%)" */
export function effectiveUsableLabel(reservePct = DEFAULT_CAPACITY_RESERVE_PCT): string {
  return `Effective usable (−${reservePct}%)`
}

/** The info tooltip shown next to effective figures. */
export function reserveTooltip(reservePct = DEFAULT_CAPACITY_RESERVE_PCT): string {
  return `Effective usable reserves ${reservePct}% of the vendor's usable capacity as operating overhead; ` +
    'utilisation is measured against it.'
}

/** The server's capacity policy (GET /analytics/capacity-policy); defaults until
 *  it loads (or if it fails), so labels never block on it. */
export function useCapacityPolicy(): CapacityPolicy {
  const { data } = useQuery<CapacityPolicy>({
    queryKey: ['capacity-policy'],
    queryFn: () => arraysApi.capacityPolicy(),
    staleTime: Infinity,
    retry: 1,
  })
  return data ?? {
    capacity_reserve_pct: DEFAULT_CAPACITY_RESERVE_PCT,
    capacity_warn_pct: CAPACITY_WARN_PCT,
    capacity_crit_pct: CAPACITY_CRIT_PCT,
  }
}
