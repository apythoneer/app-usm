import { apiClient } from './client'

export type SanLevel = 'critical' | 'warning'
export type SanKind = 'optics' | 'maps' | 'switch_health' | 'hw_event'

export interface SanAlert {
  id: string
  level: SanLevel
  kind: SanKind
  switch: string
  switch_key: string
  switch_vendor: string
  site: string | null
  port: string | null
  port_name: string | null
  title: string
  detail: string
  last_seen: string | null
  /** ORBITS hosts logged in behind the port (or the switch, for switch-wide alerts); first 50. */
  hosts: { array_name: string; host_name: string }[]
  hosts_total: number
  /** "<array> <port>" for array ports logged in behind it. */
  array_ports: string[]
  arrays: string[]
  rule?: string
  isl?: boolean
  first_seen?: string | null
}

export interface SanSummary {
  generated_at: string
  counts: Record<SanLevel, number>
  by_kind: Partial<Record<SanKind, number>>
  switches: { total: number; marginal: number }
  coverage: { host_wwns: number; logged_in: number; hosts: number; hosts_logged_in: number; single_fabric_hosts: number; multi_wwn_hosts: number }
  affected: { hosts: number; arrays: number }
  maps_hours: number
  sources: Record<string, string>
  worst: Omit<SanAlert, 'hosts'>[]
  hardware?: {
    open: Record<HwLevel, number>
    critical: Pick<HwEvent, 'source' | 'system' | 'component' | 'port' | 'title' | 'detail' | 'first_seen' | 'arrays' | 'hosts_total'>[]
  }
}

export type HwLevel = 'critical' | 'warning' | 'info'
export type HwStatus = 'active' | 'resolved' | 'all'

/** A switch or 7-Mode filer hardware event (open, or cleared within the window). */
export interface HwEvent {
  id: string
  source: 'switch' | 'filer'
  level: HwLevel
  system: string
  system_key: string
  vendor: string | null
  site: string | null
  component: string | null
  /** Set for switch port events. */
  port: string | null
  port_name: string | null
  title: string
  /** Severity as the platform logged it. */
  severity: string | null
  detail: string | null
  first_seen: string | null
  last_seen: string | null
  cleared_at: string | null
  active: boolean
  occurrences: number
  /** A one-off switch log entry (EEM): cleared as soon as it is read, so it has no duration. */
  log_event: boolean
  /** Filers: whether the filer is a monitored array. Null for switches. */
  monitored: boolean | null
  /** Monitored arrays and hosts logged in behind the port (port events), or on the switch (open switch-wide events). */
  arrays: string[]
  hosts: { array_name: string; host_name: string }[]
  hosts_total: number
}

export interface HwEventList {
  available: boolean
  generated_at?: string
  days?: number
  counts: { active?: Record<HwLevel, number>; resolved?: number }
  total: number
  items: HwEvent[]
}

export interface SanAlertList extends Omit<SanSummary, 'worst'> { total: number; items: SanAlert[] }

export interface SanHostIssue {
  array_name: string
  host_name: string
  issue: 'single_fabric' | 'not_logged_in'
  wwns: number
  logged_in: number
  fabric: string | null
  switches: string[]
}

export interface SanLogin {
  switch: string
  switch_key: string
  switch_vendor: string | null
  fabric: string
  port: string
  vsan: number | null
  state: string | null
  speed: string | null
  port_name: string | null
  optics: { rx: number | null; tx: number | null; unit: string; level: SanLevel | null; reason: string | null } | null
  alerts: { level: SanLevel; title: string; detail: string }[]
}

export interface SanPath {
  array_name: string
  host_name: string
  known: boolean
  fabrics: number
  verdict?: 'redundant' | 'single_fabric' | 'partial' | 'not_logged_in'
  reason?: string
  wwns: { wwn: string; logins: SanLogin[]; zones: string[]; array_ports: { array_name: string; port: string; wwn: string; logged_in: boolean }[] }[]
}

export const sanApi = {
  summary: () => apiClient.get<SanSummary>('/san/summary', { timeout: 90_000 }).then((r) => r.data),
  alerts: () => apiClient.get<SanAlertList>('/san/alerts', { timeout: 90_000, params: { level: 'all' } }).then((r) => r.data),
  hosts: (issue: SanHostIssue['issue']) =>
    apiClient.get<{ total: number; items: SanHostIssue[] }>('/san/hosts', { timeout: 90_000, params: { issue } }).then((r) => r.data),
  hwEvents: (params: { status: HwStatus; level?: HwLevel; days?: number }) =>
    apiClient.get<HwEventList>('/san/hw-events', { timeout: 90_000, params }).then((r) => r.data),
  path: (array: string, host: string) =>
    apiClient.get<SanPath>('/san/path', { timeout: 90_000, params: { array, host } }).then((r) => r.data),
}

export const KIND_LABEL: Record<SanKind, string> = {
  optics: 'Optics', maps: 'MAPS rule', switch_health: 'Switch health', hw_event: 'Hardware',
}

/** 10000090FA2C441E -> 10:00:00:90:fa:2c:44:1e (how switch CLIs print it). */
export function fmtWwn(w: string): string {
  return (w.toLowerCase().match(/.{2}/g) ?? [w]).join(':')
}
