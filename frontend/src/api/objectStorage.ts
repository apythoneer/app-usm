import { apiClient } from './client'

export type TenantLevel = 'critical' | 'warning' | 'healthy' | 'unrated'

/** One StorageGRID grid. Capacity in TiB; licence in the vendor's decimal TB. */
export interface Grid {
  key: string
  name: string
  /** The single-site grids are all named "LUMEN": labelled by site instead. */
  label: string
  grid_type: string | null
  version: string
  sites: string[]
  site_count: number | null
  node_count: number | null
  storage_node_count: number | null
  primary_admin_node: string | null
  /** The enabled ORBITS array this grid is collected as; null when ORBITS does not monitor it. */
  monitored_as: string | null
  /** ORBITS inventory entries for the grid's admin nodes (enabled or not). */
  in_inventory: string[]
  total_tb: number | null
  used_tb: number | null
  free_tb: number | null
  used_pct: number | null
  license_tb: number | null
  license_used_pct: number | null
  license_end: string | null
  support_end: string | null
  growth_tb: number | null
  growth_per_day_tb: number | null
  full_in_days: number | null
  full_date: string | null
  ec_scheme: string | null
  metadata_used_pct: number | null
  tenants: number | null
  buckets: number | null
  objects_lost: number | null
  ilm_awaiting: number | null
  collected_at: string | null
  stale: boolean
}

export interface Bucket {
  name: string
  used_tb: number | null
  objects: number
  versioning: 'Enabled' | 'Suspended' | 'Off'
  region: string | null
  growth_tb: number | null
}

export interface Tenant {
  grid_key: string
  grid_label: string
  account_id: string
  name: string
  used_tb: number | null
  quota_tb: number | null
  quota_pct: number | null
  objects: number
  bucket_count: number
  growth_tb: number | null
  growth_per_day_tb: number | null
  full_in_days: number | null
  full_date: string | null
  calculated_at: string | null
  level: TenantLevel
  reason: string
  buckets: Bucket[]
}

export interface ObjectStorageResponse {
  generated_at: string
  as_of: string | null
  thresholds: {
    quota_warn_pct: number
    quota_crit_pct: number
    full_warn_days: number
    full_crit_days: number
    growth_days: number
  }
  counts: Record<TenantLevel, number>
  grids: Grid[]
  tenants: Tenant[]
}

export const objectStorageApi = {
  get: () =>
    apiClient.get<ObjectStorageResponse>('/object-storage', { timeout: 60_000 }).then((r) => r.data),
}
