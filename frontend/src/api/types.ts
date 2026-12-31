// Vendor-agnostic API types — mirror backend Pydantic schemas

export type Vendor = 'pure' | 'netapp' | 'hpe' | 'oracle' | 'hitachi' | 'commvault' | 'dell' | 'veeam' | 'nimble' | 'unknown'
export type Severity = 'critical' | 'warning' | 'info' | 'unknown'

export interface ArraySummary {
  array_name: string
  vendor: Vendor
  model?: string
  group?: string               // cloud/site label from arrays.txt (aws | azure | gcp | on-prem | etc.)
  capacity_total_bytes?: number
  capacity_used_pct?: number
  effective_usable_bytes?: number | null   // usable less the capacity reserve (utils/capacity.ts)
  effective_util_pct?: number | null       // used / effective usable — may exceed 100
  data_reduction?: number
  total_iops?: number
  read_latency_us?: number
  write_latency_us?: number
  health?: string              // canonical: healthy | warning | critical | offline
  health_reason?: string       // short why, for the status tooltip
  array_status?: string        // raw vendor string (fallback/reference)
  collected_at?: string
  data_status?: DataStatus
}

// Fleet-scope freshness of an array's metrics (backend services/fleet_scope.py):
// reporting = counted in fleet totals; stale = last collected longer ago than the
// freshness window (listed, not counted); never = enabled but never collected.
export type DataStatus = 'reporting' | 'stale' | 'never'

export interface ArrayMetrics extends ArraySummary {
  firmware_version?: string
  read_iops?: number
  write_iops?: number
  read_bandwidth_bytes?: number
  write_bandwidth_bytes?: number
  capacity_used_bytes?: number
  total_reduction?: number
  shared_space_bytes?: number
  snapshot_space_bytes?: number
  volume_space_bytes?: number
  controller_status?: string
  uptime_seconds?: number
  uptime_str?: string
  metadata?: Record<string, unknown>
}

export interface ArrayTableRow {
  array_name: string
  vendor: Vendor
  model?: string
  group?: string
  health?: string              // canonical: healthy | warning | critical | offline
  health_reason?: string
  array_status?: string        // raw vendor string (fallback/reference)
  active_alert_count: number
  capacity_used_bytes?: number
  capacity_total_bytes?: number   // usable (presented) capacity
  snapshot_space_bytes?: number
  capacity_used_pct?: number
  effective_usable_bytes?: number | null   // usable less the capacity reserve (utils/capacity.ts)
  effective_util_pct?: number | null       // used / effective usable — may exceed 100
  data_reduction?: number
  total_volumes: number
  total_hosts: number
  collected_at?: string
  data_status?: DataStatus
}

// ── Hardware inventory (array wireframe) ─────────────────────────────────────
export type HwStatus = 'healthy' | 'warning' | 'critical' | 'inactive' | 'unknown'

export interface HardwareComponent {
  type: string                 // controller | node | drive | port | psu | fan | battery | memory | cpu | module | sensor
  name: string
  status: HwStatus
  raw?: string                 // the vendor's own status value
  slot?: number | string
  detail?: string
  attrs?: Record<string, unknown>
}

export interface HardwareGroup {
  id: string
  label: string
  kind: string                 // chassis | controller | node | shelf | cage | drive_box | dpe | dae | head | site | virtual
  status: HwStatus
  model?: string
  components: HardwareComponent[]
}

export interface HardwareInventory {
  array_name: string
  vendor?: string
  collected_at?: string
  groups: HardwareGroup[]
  summary: Record<string, Partial<Record<HwStatus | 'total', number>>>
}

export interface FleetStats {
  total_arrays: number              // enabled, de-duplicated identities (incl. stale / never collected)
  reporting_arrays?: number         // counted in capacity / performance totals
  stale_arrays?: number
  never_collected_arrays?: number
  duplicate_identities?: number
  stale_array_names?: string[]
  never_collected_array_names?: string[]
  freshness_hours?: number
  total_capacity_tb?: number        // TiB
  total_used_tb?: number            // TiB
  utilization_pct?: number | null   // used / usable (capacity-weighted)
  avg_utilization_pct?: number | null // same value, kept for older clients
  effective_usable_tb?: number | null       // usable less the capacity reserve
  effective_utilization_pct?: number | null // used / effective usable — what the UI shows
  capacity_reserve_pct?: number
  // end-of-life arrays count used only in the totals above (backend array_lifecycle)
  vendor_capacity_tb?: number       // usable before that rule
  eol_arrays?: number
  eol_excluded_tb?: number          // their free space left out of total_capacity_tb
  eol_array_names?: string[]
  total_iops?: number
  avg_read_latency_us?: number | null
  avg_write_latency_us?: number | null
  avg_data_reduction?: number | null
  active_alerts: number
  critical_alerts?: number
  warning_alerts?: number
  info_alerts?: number
  total_volumes: number
  total_hosts: number
}

export interface Volume {
  array_name: string
  vendor: Vendor
  volume_name: string
  size_bytes?: number
  used_bytes?: number
  data_reduction?: number
  total_reduction?: number
  thin_provisioning?: number
  snapshots?: number
  created?: string
  serial?: string
  hosts?: string[]
  host_groups?: string[]
  protection_groups?: string[]
  notes?: string
  last_updated?: string
  /** Merged CMDB context of the servers this volume maps to; null = none match, absent = CMDB not read */
  cmdb?: CmdbContext | null
}

/** Several servers' CMDB profiles combined (a volume mapped to many hosts). */
export interface CmdbContext {
  servers: number
  environments: string[]
  owners: string[]
  apps: CmdbApp[]
  sox: boolean
  bia: boolean
  critical: boolean
  decom: boolean
  /** 'hosts' = from the mapped hosts; 'volume group' = from the Pure volume-group name */
  via?: 'hosts' | 'volume group'
}

/** Who depends on a set of hosts (fleet, vendor or one array), from the CMDB. */
export interface CmdbSummary {
  available: boolean
  array_name?: string | null
  hosts?: number
  servers?: number
  hypervisors?: number
  matched?: number
  unmatched?: number
  match_pct?: number | null
  sox_servers?: number
  critical_servers?: number
  decom_servers?: number
  environments?: { environment: string; servers: number }[]
  owners?: { team: string; servers: number; sox_servers: number }[]
  apps_total?: number
  apps?: (Omit<CmdbApp, 'tier'> & { tier?: string | null; servers: number; arrays: string[]; environments: string[] })[]
  generated_at?: string
}

export interface Host {
  array_name: string
  vendor: Vendor
  host_name: string
  iqn?: string
  wwn?: string
  nqn?: string
  host_group?: string
  volumes?: string[]
  last_updated?: string
  /** CMDB record of the server behind this host; null = not found, absent = CMDB not read */
  cmdb?: CmdbProfile | null
}

/** An application linked to a server in the CMDB (no people fields). */
export interface CmdbApp {
  acronym: string
  name: string
  sox: boolean
  bia: boolean
  critical: boolean
  tier: string | null
}

/** CMDB context for a server (stormart CMSHost + application links). */
export interface CmdbProfile {
  cmdb_name: string | null
  /** CMDB status: PRODUCTION, TEST, DEVELOPMENT, ... */
  environment: string | null
  /** Owning support team */
  support_group: string | null
  physical_virtual: string | null
  os: string | null
  server_function: string | null
  apps: CmdbApp[]
  sox: boolean
  sox_in_scope: boolean
  bia: boolean
  critical: boolean
}

export interface Alert {
  id?: number
  array_name: string
  vendor: Vendor
  message_id?: number
  event?: string
  severity: Severity
  component_type?: string
  component_name?: string
  opened?: string
  closed?: string
  expected?: string
  actual?: string
  teams_notified?: string
  snow_ticket?: string
  datadog_notified?: string
  datadog_event_id?: string
  datadog_event_url?: string
  /** When the Datadog recovery event was sent (absent while the event is open). */
  datadog_resolved?: string
  /** Sent to Datadog at some point (older recovered alerts have no datadog_notified). */
  datadog_paged?: boolean
  occurrence_count?: number
  event_occurrences?: number
  /** group=event only: open component-level problems this row stands for */
  component_count?: number | null
  first_seen?: string
  last_seen?: string
  suppressed: boolean
  resolved: boolean
  collected_at?: string
}

export interface MetricsHistoryPoint {
  array_name: string
  collected_at: string
  read_iops?: number
  write_iops?: number
  read_latency_us?: number
  write_latency_us?: number
  read_bandwidth?: number
  write_bandwidth?: number
  controller_load?: number
  queue_depth?: number
  nic_util_pct?: number
  san_latency_us?: number
  queue_latency_us?: number
  capacity_used_pct?: number
}

export interface FleetHistoryResponse {
  hours: number
  arrays: string[]
  data_points: number
  data: MetricsHistoryPoint[]
}

// One AVG-aggregated point per array per time bucket (server-bucketed).
export interface TrendPoint {
  array_name: string
  bucket: string
  read_iops?: number | null
  write_iops?: number | null
  read_latency_us?: number | null
  write_latency_us?: number | null
  read_bandwidth?: number | null
  write_bandwidth?: number | null
  controller_load?: number | null
  nic_util_pct?: number | null
  san_latency_us?: number | null
  queue_latency_us?: number | null
  capacity_used_pct?: number | null
}

export interface FleetTrendResponse {
  hours: number
  bucket_min: number
  arrays: string[]
  metrics: string[]
  data_points: number
  data: TrendPoint[]
}

export interface DBTableInfo {
  table_name: string
  row_count: number | null
  last_updated: string | null
  error?: string
}

export interface ManagedArray {
  id?: number
  array_name: string
  vendor: Vendor
  group_label?: string
  cred_key?: string
  enabled: boolean
  // DimStorageFinance fields
  array_fqdn?: string
  array_serial?: string
  model?: string
  site?: string
  technology?: string
  category?: string
  usage_label?: string
  disposition?: string
  oem?: string
  support_provider?: string
  install_date?: string
  eosl_date?: string
  maint_end_date?: string
  mgmt_ip?: string
  monitoring_status?: string
  phase_out?: boolean               // "Phasing out": totals count used only
  eol?: EolReason | null            // resulting end-of-life reason
  dim_sync_at?: string
  created_at?: string
  updated_at?: string
}

/** Why an array is end-of-life: on-prem past EOSL, or marked "Phasing out". */
export type EolReason = 'eosl' | 'phase_out'

export interface ManagedArrayCreate {
  array_name: string
  vendor: Vendor
  group_label?: string
  cred_key?: string
}

export interface ArrayVerifyResult {
  array_name: string
  keepass_ok: boolean
  connectivity_ok: boolean
  version?: string
  error?: string
}

export interface PaginatedResponse<T> {
  total: number
  limit: number
  offset: number
  data: T[]
}

// ── Capacity breakdown (usable/used/allocated by vendor & cloud) ──────────────

export interface CapacityBucket {
  arrays: number
  usable_tb: number
  used_tb: number
  free_tb: number
  allocated_tb: number
  utilization_pct: number              // used / vendor usable
  effective_usable_tb?: number         // usable less the capacity reserve
  effective_free_tb?: number
  effective_utilization_pct?: number   // used / effective usable — may exceed 100
  eol_arrays?: number                  // end-of-life arrays here (count used only)
  eol_excluded_tb?: number             // their free space left out of usable_tb
  eol_used_tb?: number                 // their used capacity (inside usable_tb, no reserve)
}

export interface VendorBucket extends CapacityBucket { vendor: string }
export interface CloudBucket extends CapacityBucket { cloud: string }
export interface VendorCloudBucket extends CapacityBucket { vendor: string; cloud: string }

export interface CapacityBreakdown {
  fleet: CapacityBucket & {
    stale_arrays?: number            // left out of the totals (older than freshness_hours)
    never_collected_arrays?: number
    freshness_hours?: number
    capacity_reserve_pct?: number
    eol_array_names?: string[]
  }
  by_vendor: VendorBucket[]
  by_cloud: CloudBucket[]
  by_vendor_cloud: VendorCloudBucket[]
}

// ── Per-array YTD / trailing growth ───────────────────────────────────────────

export interface GrowthTrendPoint {
  date: string
  usable_tb: number
  effective_usable_tb?: number
  used_tb: number
  used_pct?: number
  effective_util_pct?: number | null
}

export interface ArrayGrowth {
  array_name: string
  months: number
  current: {
    usable_tb?: number
    used_tb?: number
    used_pct?: number
    effective_usable_tb?: number | null
    effective_util_pct?: number | null
    collected_at?: string
  }
  capacity_reserve_pct?: number
  ytd: {
    start_date: string
    start_used_tb: number
    current_used_tb: number
    growth_tb: number
    growth_pct?: number
  } | null
  trend: GrowthTrendPoint[]
}

// ── Capacity forecast ("how full will X be by <date>") ────────────────────────

export interface CapacityForecast {
  scope: string
  array_name: string | null
  window_days: number
  data_points: number
  current_used_tb: number
  usable_tb: number
  current_pct: number | null
  rate_tb_per_day: number
  trend: 'growing' | 'declining' | 'stable'
  days_to_full: number | null
  projected_full_date: string | null
  target_date: string | null
  projected_used_tb: number | null
  projected_pct: number | null
  projected_change_tb: number | null
  caveat: string | null
  error: string | null
  // the same forecast against effective usable (usable less the reserve)
  capacity_reserve_pct?: number
  effective_usable_tb?: number
  effective_current_pct?: number | null
  effective_headroom_tb?: number | null
  effective_days_to_full?: number | null
  effective_projected_full_date?: string | null
  effective_projected_pct?: number | null
}

// ── Fleet capacity daily trend (backed by daily_stats) ────────────────────────

export interface DailyTrendPoint {
  date: string
  total_capacity_tb: number
  total_used_tb: number
  avg_utilization_pct: number
  avg_data_reduction: number
  total_arrays: number
  effective_capacity_tb?: number
  effective_utilization_pct?: number | null
}

export interface DailyTrendProjection {
  span_days: number
  window_days?: number   // trailing window the forward projection is fit over
  net_change_tb: number
  net_change_pct: number | null
  avg_rate_tb_per_day: number
  headroom_tb: number
  usable_tb: number
  days_to_full: number | null
  projected_full_date: string | null
  trend: 'growing' | 'declining' | 'stable'
  // headroom / time-to-full against effective usable (usable less the reserve)
  capacity_reserve_pct?: number
  effective_usable_tb?: number
  effective_headroom_tb?: number
  effective_days_to_full?: number | null
  effective_projected_full_date?: string | null
  eol_excluded_tb?: number   // end-of-life arrays' free space left out of usable_tb
  eol_used_tb?: number
}

export interface DailyTrendResponse {
  days: number
  data_points: number
  data: DailyTrendPoint[]
  last_collected?: string | null
  projection?: DailyTrendProjection
}

// ── Top growers / shrinkers (ranked by capacity-used delta) ───────────────────

export interface TopGrower {
  array_name: string
  vendor: string
  start_date: string
  start_used_tb: number
  current_used_tb: number
  delta_tb: number
  delta_pct?: number | null
  utilization_pct?: number | null
  effective_util_pct?: number | null
}

export interface CapacityHistoryArray {
  array_name: string
  vendor: string
  group: string
  model: string
  eol?: EolReason | null   // its points carry total_tb = used_tb (totals count used only)
}
export interface CapacityHistoryPoint {
  d: string        // YYYY-MM-DD
  a: string        // array_name
  used_tb: number
  total_tb: number
  used_pct: number
}
export interface CapacityHistoryResponse {
  days: number
  arrays: CapacityHistoryArray[]
  points: CapacityHistoryPoint[]
  capacity_reserve_pct?: number   // effective usable = total_tb less this %
}

export interface TopGrowersResponse {
  days: number
  count: number
  data: TopGrower[]
}

// ── Per-volume growth (backed by volumes_history) ─────────────────────────────

export interface VolumeHistoryCoverage {
  first_seen: string | null
  last_seen: string | null
  rows_total: number
  distinct_days: number
}

export interface VolumeGrowthPoint {
  date: string
  size_tb: number
  used_tb: number
  data_reduction: number
  snapshots: number
}

export interface VolumeGrowth {
  array_name: string
  volume_name: string
  days: number
  data_points: number
  growth: {
    start_date: string
    start_used_tb: number
    current_used_tb: number
    growth_tb: number
    growth_pct?: number | null
  } | null
  trend: VolumeGrowthPoint[]
}

export interface TopVolumeGrower {
  array_name: string
  vendor: string
  volume_name: string
  start_date: string
  start_used_tb: number
  current_used_tb: number
  delta_tb: number
  delta_pct?: number | null
}

export interface TopVolumeGrowersResponse {
  days: number
  array_name: string | null
  count: number
  data: TopVolumeGrower[]
}

// Fleet dashboard — one row per array with derived CSP/DC/technology.
export interface FleetArray {
  name: string
  status?: DataStatus              // only 'reporting' rows count toward capacity KPIs
  collected_at?: string | null
  vendor: string
  group: string | null
  csp: string
  dc: string
  tech: string
  category: string | null
  model: string | null
  cap_total: number
  cap_used: number
  used_pct: number | null
  cap_effective?: number             // bytes: counted usable less the reserve (EOL: = used)
  cap_counted?: number               // bytes this array adds to capacity totals (EOL: used)
  eol?: EolReason | null
  eosl_date?: string | null
  effective_util_pct?: number | null // used / effective usable — may exceed 100
  dr: number | null
  alerts: number
  vols: number
  hosts: number
}

export interface FleetOverviewResponse {
  count: number
  arrays: FleetArray[]
  capacity_reserve_pct?: number
}

export interface CapacityPolicy {
  capacity_reserve_pct: number   // % of vendor usable held back (effective usable = the rest)
  capacity_warn_pct: number      // amber at >= this % of effective usable
  capacity_crit_pct: number      // red at >= this %
}
