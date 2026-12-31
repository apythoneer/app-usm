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
