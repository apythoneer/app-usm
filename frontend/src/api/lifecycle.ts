import { apiClient } from './client'

export type LifecycleKind = 'certificate' | 'license' | 'support' | 'maintenance' | 'eosl'
export type LifecycleLevel = 'expired' | 'critical' | 'warning'

/** Something that has expired or expires soon (GET /lifecycle/expiring). */
export interface LifecycleItem {
  kind: LifecycleKind
  vendor: string
  /** Name of the system as the source knows it */
  system: string
  /** ORBITS array name, when the system is a monitored array */
  array_name: string | null
  item: string
  detail: string
  expires_at: string
  /** Negative once expired */
  days_left: number
  level: LifecycleLevel
}

export interface LifecycleResponse {
  generated_at: string
  horizon_days: Record<LifecycleKind, number>
  critical_days: number
  counts: Record<LifecycleLevel, number>
  /** Per source: "ok" or "failed: <reason>" */
  sources: Record<string, string>
  items: LifecycleItem[]
}

/** One Pure1 Evergreen subscription licence (GET /lifecycle/pure1). Capacity is EFFECTIVE
 *  (after data reduction), not the physical used capacity shown elsewhere. */
export interface Pure1Licence {
  name: string
  subscription: string | null
  service_tier: string | null
  start_date: string | null
  expiration_date: string | null
  days_left: number | null
  reserved_tib: number | null
  effective_used_tib: number | null
  used_pct: number | null
  on_demand_avg_tib: number | null
  data_reduction: number | null
  array_count: number
  arrays: string[]
}

export interface Pure1Subscription {
  name: string
  service: string | null
  status: string | null
  start_date: string | null
  expiration_date: string | null
  term_months: number | null
  days_left: number | null
}

export interface Pure1Array {
  name: string
  array_name: string | null
  model: string | null
  license_name: string | null
  subscription_name: string | null
  activation_date: string | null
  support_start: string | null
  support_end: string | null
  support_days_left: number | null
}

export interface Pure1Response {
  collected_at: string | null
  licenses: Pure1Licence[]
  subscriptions: Pure1Subscription[]
  arrays: Pure1Array[]
  note: string
}

/** One Cloud Volumes ONTAP system (GET /lifecycle/cvo). The licence term is read from
 *  ONTAP by the collector; licensed capacity isn't in ONTAP, so capacity is the CVO's own. */
export interface CvoLicence {
  array_name: string
  site: string | null
  enabled: boolean
  licence: {
    expires_at: string | null
    days_left: number | null
    level: 'expired' | 'critical' | 'warning' | 'ok' | null
    nodes: number | null
    evaluation: boolean
    state: string | null
    features: string[]
    seen_at: string | null
  } | null
  usable_tib: number | null
  used_tib: number | null
  provisioned_tib: number | null
  used_pct: number | null
  provisioned_pct: number | null
  reporting: boolean
  checked_at: string | null
}

export interface CvoResponse {
  generated_at: string
  critical_days: number
  warn_days: number
  counts: { expired: number; critical: number; warning: number; ok: number; unknown: number }
  totals: { usable_tib: number; used_tib: number; provisioned_tib: number }
  sources: Record<string, string>
  items: CvoLicence[]
}

export const lifecycleApi = {
  expiring: () => apiClient.get<LifecycleResponse>('/lifecycle/expiring', { timeout: 60_000 }).then((r) => r.data),
  pure1: () => apiClient.get<Pure1Response>('/lifecycle/pure1').then((r) => r.data),
  cvo: () => apiClient.get<CvoResponse>('/lifecycle/cvo').then((r) => r.data),
}
