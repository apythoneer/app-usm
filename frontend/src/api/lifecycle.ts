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

export const lifecycleApi = {
  expiring: () => apiClient.get<LifecycleResponse>('/lifecycle/expiring', { timeout: 60_000 }).then((r) => r.data),
}
