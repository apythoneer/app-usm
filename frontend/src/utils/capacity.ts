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
export function effectiveUsable(
  usable: number, reservePct = DEFAULT_CAPACITY_RESERVE_PCT, exempt = 0,
): number {
  // exempt = end-of-life arrays' used capacity inside `usable`: counted in full, no
  // reserve (backend services/array_lifecycle + capacity_policy.effective_usable)
  const ex = Math.min(Math.max(exempt, 0), Math.max(usable, 0))
  return (usable - ex) * (1 - reservePct / 100) + ex
}

/** used / effective usable * 100; null when there is no usable figure. */
export function effectiveUtilPct(
  used?: number | null, usable?: number | null, reservePct = DEFAULT_CAPACITY_RESERVE_PCT, exempt = 0,
): number | null {
  if (used == null || usable == null) return null
  const eff = effectiveUsable(usable, reservePct, exempt)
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

// ── Reserve in the capacity bars ─────────────────────────────────────────────
// Vendor usable split into three stacked parts that sum to it:
//   used     — what is consumed (may run past effective usable, into the reserve)
//   free     — effective free: effective usable − used (0 once used passes it)
//   reserve  — the untouched part of the reserve: usable − max(used, effective)
// `reserveInUse` is how much of the reserve is already consumed (0 normally).
// Colours validated together on the dark card surface (#111827): blue vs magenta
// pass CVD/normal-vision separation; free stays the neutral "leftover" gray.
export const CAPACITY_COLORS = {
  used: '#2A78D6',     // brand blue
  free: '#4b5563',     // neutral gray (effective free)
  reserve: '#e24d8b',  // magenta — the operating reserve, highlighted
} as const

export interface CapacitySplit {
  used: number
  free: number
  reserve: number
  reserveInUse: number
  effective: number
  usable: number
}

export function splitCapacity(
  used: number, usable: number, reservePct = DEFAULT_CAPACITY_RESERVE_PCT, exempt = 0,
): CapacitySplit {
  const u = Math.max(used, 0), total = Math.max(usable, 0)
  const effective = effectiveUsable(total, reservePct, exempt)
  return {
    used: u,
    free: Math.max(effective - u, 0),
    reserve: Math.max(total - Math.max(u, effective), 0),
    reserveInUse: Math.max(Math.min(u, total) - effective, 0),
    effective,
    usable: total,
  }
}


/** End-of-life rule labels (backend services/array_lifecycle.LABELS). */
export const EOL_LABELS: Record<string, string> = {
  eosl: 'Past EOSL (on-prem)',
  phase_out: 'Phasing out',
}
export const EOL_HELP =
  'End-of-life arrays (on-prem and past their EOSL date, or marked "Phasing out" in Settings → Arrays) ' +
  "can't take new data, so capacity totals count only their used capacity: their free space and reserve are left out."
