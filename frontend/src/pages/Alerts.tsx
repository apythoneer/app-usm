import { useState, useEffect, useMemo, Fragment } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Filter, ChevronUp, ChevronDown, ChevronRight, Repeat, HelpCircle, X, CircleDot, CheckCircle2, Clock, AlertTriangle, XCircle, Info, Layers } from 'lucide-react'
import ErrorState from '@/components/common/ErrorState'
import Pagination from '@/components/common/Pagination'
import VendorBadge from '@/components/common/VendorBadge'
import { arraysApi } from '@/api/arrays'
import { alertsApi } from '@/api/alerts'
import { settingsApi } from '@/api/settings'
import { sanApi, type HwEvent } from '@/api/san'
import { vendorName } from '@/utils/formatters'
import type { Alert, ArraySummary, Severity } from '@/api/types'
import { fmtDateTime, parseUtc } from '@/utils/time'

const PAGE_SIZE = 50
const SEVERITIES: Severity[] = ['critical', 'warning', 'info']
type StatusFilter = 'active' | 'resolved' | 'all'
type Scope = 'arrays' | 'hardware'
const HW_DAYS = [7, 30, 90]
const SWITCH_VENDOR: Record<string, string> = { cisco: 'Cisco', brocade: 'Brocade' }
const STATUSES: { key: StatusFilter; label: string }[] = [
  { key: 'active', label: 'Active' },
  { key: 'resolved', label: 'Resolved' },
  { key: 'all', label: 'All' },
]

// Compact timestamp in the viewer's local time: "Jun 25, 21:35", with the raw
// value on hover. parseUtc treats offset-less values as UTC (what the API stores)
// — a bare new Date() read them as local time and put "Seen" 6 h after
// "Reported". Anything unparseable falls back to the raw text.
function fmtTs(v?: string | null): string {
  return fmtDateTime(v, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

// How long an alert was (or has been) open: array-reported open -> resolve time,
// or -> now while active. "—" when either end is missing or unparseable.
function fmtDuration(opened?: string | null, closed?: string | null, active?: boolean): string {
  const start = parseUtc(opened)
  const end = active ? new Date() : parseUtc(closed)
  if (!start || !end) return '—'
  const mins = Math.floor((end.getTime() - start.getTime()) / 60_000)
  if (mins < 0) return '—'
  if (mins < 1) return '<1m'
  const d = Math.floor(mins / 1440), h = Math.floor((mins % 1440) / 60), m = mins % 60
  if (d > 0) return h ? `${d}d ${h}h` : `${d}d`
  return h ? (m ? `${h}h ${m}m` : `${h}h`) : `${m}m`
}

// ── Datadog paging ────────────────────────────────────────────────────────────

const DD_TICKET_NOTE = 'Datadog correlation opens a ServiceNow incident (or adds it to one already open)'

// Recovery state of a paged alert. datadog_resolved = when the 'ok' event went out;
// alerts recovered before that column existed have neither timestamp.
function ddRecovery(a: Alert): string {
  if (!a.resolved) return ''
  if (a.datadog_resolved) return `recovery sent ${fmtTs(a.datadog_resolved)}`
  return a.datadog_notified ? 'recovery not sent yet (retried each collection)' : 'recovery sent when it cleared'
}

function ddTooltip(a: Alert): string {
  const sent = a.datadog_notified ? `Sent to Datadog ${fmtTs(a.datadog_notified)}` : 'Sent to Datadog'
  const rec = a.resolved ? ` · ${ddRecovery(a)}` : ''
  return `${sent}${rec} — ${DD_TICKET_NOTE}. The incident number isn't shown here yet.`
}

function DatadogBadge({ alert }: { alert: Alert }) {
  const cls = 'inline-block text-[10px] font-semibold px-1.5 py-0.5 rounded border bg-violet-500/15 text-violet-300 border-violet-500/30'
  return alert.datadog_event_url
    ? <a href={alert.datadog_event_url} target="_blank" rel="noreferrer" title={`${ddTooltip(alert)} Opens the Datadog event.`}
         onClick={(e) => e.stopPropagation()} className={`${cls} hover:bg-violet-500/25`}>Datadog ↗</a>
    : <span className={cls} title={ddTooltip(alert)}>Datadog</span>
}

// Paging history of one alert in its Datadog event: Open while the alert is active,
// Recovering once it cleared but the 'ok' event hasn't gone out yet, Recovered after.
function ddState(a: Alert) {
  if (!a.resolved) return { label: 'Open', Icon: CircleDot, cls: 'text-amber-300' }
  if (!a.datadog_resolved && a.datadog_notified) return { label: 'Recovering', Icon: Clock, cls: 'text-orange-300' }
  return { label: 'Recovered', Icon: CheckCircle2, cls: 'text-green-400' }
}

// "Dec 10, 02:03 PM", and only the time for a recovery on the same day.
function fmtRecovery(sent?: string | null, rec?: string | null): string {
  const a = parseUtc(sent), b = parseUtc(rec)
  if (a && b && a.toDateString() === b.toDateString()) return fmtDateTime(rec, { hour: '2-digit', minute: '2-digit' })
  return fmtTs(rec)
}

function DatadogPagedCell({ alert }: { alert: Alert }) {
  const st = ddState(alert)
  const sent = alert.datadog_notified ? fmtTs(alert.datadog_notified) : ''
  const rec = alert.datadog_resolved ? fmtRecovery(alert.datadog_notified, alert.datadog_resolved) : ''
  return (
    <div className="leading-tight whitespace-nowrap" title={`${ddTooltip(alert)} Times: sent → recovery sent.`}>
      <div className="flex items-center gap-1.5">
        <DatadogBadge alert={alert} />
        <span className={`inline-flex items-center gap-1 text-[11px] font-medium ${st.cls}`}>
          <st.Icon size={11} aria-hidden />{st.label}
        </span>
      </div>
      {(sent || rec) && (
        <div className="text-[10px] text-gray-500 tabular-nums mt-0.5">
          {sent}{rec && <> → {rec}</>}
        </div>
      )}
    </div>
  )
}

// Shown above the table while "Paged only" is on and the latest Datadog post failed.
function DatadogSendBanner() {
  const { data } = useQuery({
    queryKey: ['datadog-paging'],
    queryFn: () => settingsApi.getDatadogPaging(),
    refetchInterval: 60_000,
    staleTime: 30_000,
  })
  const err = data?.last_error
  if (!data?.integration_configured || !err) return null
  const errT = parseUtc(err.at)?.getTime() ?? 0
  const okT = parseUtc(data.last_ok_at)?.getTime() ?? 0
  if (errT < okT) return null
  return (
    <div role="alert" className="flex items-start gap-2 text-xs px-3 py-2 rounded-lg border bg-red-500/10 text-red-300 border-red-500/30">
      <AlertTriangle size={14} className="mt-0.5 shrink-0" />
      <div>
        <span className="font-medium text-red-200">Datadog send failed {fmtTs(err.at)}{err.action ? ` (${err.action})` : ''}: </span>
        <span className="font-mono break-all">{err.detail}</span>
        <span className="text-red-300/70"> · Failed pages and recoveries are retried each collection; see Settings → Datadog.</span>
      </div>
    </div>
  )
}

// When does an alert open a ticket? Shown from the "?" on the Paged column.
function DatadogHelp({ onClose }: { onClose: () => void }) {
  return (
    <div className="relative rounded-lg border border-violet-500/30 bg-violet-500/5 px-4 py-3 pr-9 text-xs text-gray-300 space-y-1.5">
      <button onClick={onClose} className="absolute right-2 top-2 text-gray-500 hover:text-gray-300" title="Close">
        <X size={14} />
      </button>
      <div className="font-semibold text-gray-200">When does an alert open a ticket?</div>
      <p>
        An alert is sent to Datadog (<span className="text-violet-300">paged</span>) only when Datadog paging is
        switched on and the alert is inside the paging scope set in <span className="text-gray-100">Settings → Datadog</span>:
        its vendor × location is ticked, its severity is ticked (info never pages), and no mute rule matches it.
        Only alerts that open after paging was switched on are sent, and each is sent once.
      </p>
      <p>
        Datadog then groups related events into a work item, and the work item opens one ServiceNow incident
        (or joins one already open). The incident is created by Datadog; its number isn't shown here yet.
        When the alert clears on the array, Datadog gets a recovery.
      </p>
      <p className="text-gray-500">Paging is off in the dev environment, so nothing shows as paged there.</p>
    </div>
  )
}

// ── Sort header ───────────────────────────────────────────────────────────────

function SortHeader({ label, field, sortBy, sortDir, onSort, align = 'left', className = '' }: {
  label: string; field: string; sortBy: string; sortDir: string
  onSort: (field: string) => void; align?: 'left' | 'right'; className?: string
}) {
  const active = sortBy === field
  return (
    <th
      scope="col"
      aria-sort={active ? (sortDir === 'asc' ? 'ascending' : 'descending') : undefined}
      className={`px-3 pb-2 pt-1 text-[11px] font-medium text-gray-500 uppercase tracking-[.04em] cursor-pointer hover:text-gray-300 select-none whitespace-nowrap ${
        align === 'right' ? 'text-right' : 'text-left'
      } ${className}`}
      onClick={() => onSort(field)}
    >
      <span className="inline-flex items-center gap-1">
        {label}
        {active ? (sortDir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />) : <span className="w-3" />}
      </span>
    </th>
  )
}

// Severity: icon + label in the status colour (never colour alone).
const SEV: Record<string, { color: string; Icon: typeof XCircle }> = {
  critical: { color: '#f06a6b', Icon: XCircle },
  warning:  { color: '#fbb315', Icon: AlertTriangle },
  info:     { color: '#a1a9b6', Icon: Info },
}
function SeverityLabel({ severity }: { severity: string }) {
  const s = SEV[severity?.toLowerCase()] ?? SEV.info
  return (
    <span className="inline-flex items-center gap-1.5 text-[13px] font-medium capitalize whitespace-nowrap" style={{ color: s.color }}>
      <s.Icon size={13} aria-hidden />{severity}
    </span>
  )
}

// ── Expanded detail row ─────────────────────────────────────────────────────────

function DetailField({ label, value, mono, className }: {
  label: string; value?: React.ReactNode; mono?: boolean; className?: string
}) {
  return (
    <div className={className}>
      <div className="text-[10px] uppercase tracking-wide text-gray-500">{label}</div>
      <div className={`text-xs text-gray-200 break-words ${mono ? 'font-mono' : ''}`}>
        {value === undefined || value === null || value === '' ? <span className="text-gray-600">—</span> : value}
      </div>
    </div>
  )
}

function AlertDetail({ alert, colSpan, grouped }: { alert: Alert; colSpan: number; grouped?: boolean }) {
  const occ = alert.event_occurrences ?? alert.occurrence_count ?? 1
  return (
    <tr className="bg-[#11141a]">
      <td colSpan={colSpan} className="px-6 py-4 border-b border-gray-800">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-x-6 gap-y-3">
          <DetailField label="Event" value={alert.event} />
          <DetailField label="Component" value={
            [alert.component_type, alert.component_name].filter(Boolean).join(': ') || undefined
          } />
          <DetailField label="Message ID" value={alert.message_id} mono />
          <DetailField label="Severity" value={<SeverityLabel severity={alert.severity} />} />

          <DetailField label="Reported by array" value={fmtTs(alert.opened)} />
          <DetailField label="Seen by platform (crawl)" value={fmtTs(alert.collected_at)} />
          <DetailField label="First seen" value={fmtTs(alert.first_seen)} />
          <DetailField label="Last seen" value={fmtTs(alert.last_seen)} />

          <DetailField label="Occurrences (this event / array)" value={
            <span className="inline-flex items-center gap-1">
              <Repeat size={11} className="text-amber-400" /> {occ}
              {alert.occurrence_count && alert.occurrence_count > 1
                ? <span className="text-gray-500">({alert.occurrence_count} reopens on this alert)</span> : null}
            </span>
          } />
          <DetailField label="Expected" value={alert.expected} />
          <DetailField label="Actual" value={alert.actual} />
          <DetailField label="Status" value={
            alert.resolved
              ? <>
                  <span className="text-green-400">Resolved{alert.closed ? ` · ${fmtTs(alert.closed)}` : ''}</span>
                  <div className="text-gray-500"
                       title="An alert resolves when the array stops reporting it. Alerts aren't resolved by hand here.">
                    by Auto (cleared on array) · open {fmtDuration(alert.opened, alert.closed)}
                  </div>
                </>
              : <>
                  <span className="text-amber-400">Active</span>
                  <div className="text-gray-500">open {fmtDuration(alert.opened, null, true)}</div>
                </>
          } />

          <DetailField label="Datadog" className="col-span-2" value={
            alert.datadog_paged
              ? <>
                  <span className={`${ddState(alert).cls} font-medium`}>{ddState(alert).label}</span>
                  {' · '}
                  <span className="text-violet-300">
                    {alert.datadog_notified ? `Sent ${fmtTs(alert.datadog_notified)}` : 'Sent'}
                    {alert.resolved && <span className="text-gray-400"> · {ddRecovery(alert)}</span>}
                  </span>
                  {alert.datadog_event_url && <>
                    {' · '}
                    <a href={alert.datadog_event_url} target="_blank" rel="noreferrer"
                       className="text-violet-300 hover:underline" title={`Event ${alert.datadog_event_id || ''}`}>view event ↗</a>
                  </>}
                  <div className="text-gray-500">{DD_TICKET_NOTE}; its number isn't shown here yet.</div>
                </>
              : <span className="text-gray-500">Not paged — paging off, or outside the paging scope (Settings → Datadog)</span>
          } />
          <DetailField label="Teams" value={
            alert.teams_notified
              ? <span className="text-green-400" title={alert.teams_notified}>Sent ✓</span>
              : <span className="text-gray-500">—</span>
          } />
          <DetailField label="Array" value={
            <span className="inline-flex items-center gap-2"><VendorBadge vendor={alert.vendor} /><span className="font-mono">{alert.array_name}</span></span>
          } />
        </div>
        {grouped && (alert.component_count ?? 1) > 1 && <GroupInstances alert={alert} />}
      </td>
    </tr>
  )
}

// Grouped row, expanded: every open component-level problem behind it.
function GroupInstances({ alert }: { alert: Alert }) {
  const { data, isLoading } = useQuery({
    queryKey: ['alerts', 'instances', alert.array_name, alert.event],
    queryFn: () => alertsApi.list({ array_name: alert.array_name, event: alert.event, resolved: false, limit: 200 }),
  })
  const rows = data?.data ?? []
  return (
    <div className="mt-4 border-t border-gray-800 pt-3">
      <div className="text-[10px] uppercase tracking-wide text-gray-500 mb-2">
        Open instances of this event on {alert.array_name}{data ? ` (${data.total})` : ''}
      </div>
      {isLoading ? <p className="text-xs text-gray-500">Loading…</p> : (
        <ul className="flex flex-col gap-1 max-h-72 overflow-y-auto pr-2">
          {rows.map((r) => (
            <li key={r.id} className="grid gap-3 text-xs items-baseline" style={{ gridTemplateColumns: '92px minmax(0,1fr) 120px' }}>
              <SeverityLabel severity={r.severity} />
              <span className="text-gray-300 break-words">{r.component_name || r.component_type || '—'}</span>
              <span className="text-gray-500 tabular-nums text-right whitespace-nowrap">{fmtTs(r.last_seen || r.opened)}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

// ── Main page ─────────────────────────────────────────────────────────────────

// ── Switch and filer hardware events ──────────────────────────────────────────

function HardwareTable({ items, showResolved }: { items: HwEvent[]; showResolved: boolean }) {
  const th = 'px-3 pb-2 pt-1 text-left text-[11px] font-medium text-gray-500 uppercase tracking-[.04em] whitespace-nowrap'
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[13px]">
        <thead>
          <tr className="border-b border-gray-800">
            <th scope="col" className={th}>Severity</th>
            <th scope="col" className={th}>System</th>
            <th scope="col" className={`${th} w-[34%]`}>Event</th>
            <th scope="col" className={th}>Behind it</th>
            <th scope="col" className={`${th} text-right`}>Occurrences</th>
            <th scope="col" className={th}>Opened</th>
            <th scope="col" className={th}>Last seen</th>
            {showResolved && <th scope="col" className={th}>Resolved</th>}
          </tr>
        </thead>
        <tbody>
          {items.map((e) => {
            const kind = e.source === 'switch'
              ? ['Switch', e.vendor ? (SWITCH_VENDOR[e.vendor] ?? vendorName(e.vendor)) : null, e.site]
              : ['7-Mode filer', e.site, e.monitored ? null : 'not monitored']
            const hosts = e.hosts.map((h) => `${h.host_name} (${h.array_name})`).join('\n')
            return (
              <tr key={e.id} className="border-b border-[#1f242d] hover:bg-gray-800/30 align-top">
                <td className="px-3 py-2.5"><SeverityLabel severity={e.level} /></td>
                <td className="px-3 py-2.5 whitespace-nowrap">
                  {e.source === 'switch'
                    ? <Link to={`/san?view=all&q=${encodeURIComponent(e.system)}`} className="font-mono text-gray-100 hover:text-brand-300"
                            title="Open on the SAN fabric page">{e.system}</Link>
                    : <span className="font-mono text-gray-100">{e.system}</span>}
                  <span className="block text-[11.5px] text-gray-500">{kind.filter(Boolean).join(' · ')}</span>
                </td>
                <td className="px-3 py-2.5 max-w-0 w-[34%]">
                  <span className="block text-gray-200 truncate">
                    {e.title}
                    {e.component && <span className="text-gray-400"> · <span className="font-mono">{e.component}</span></span>}
                    {e.port_name && <span className="text-gray-500"> ({e.port_name})</span>}
                  </span>
                  {e.detail && <span className="block text-[11.5px] text-gray-500 truncate" title={e.detail}>{e.detail}</span>}
                </td>
                <td className="px-3 py-2.5 whitespace-nowrap" title={hosts || undefined}>
                  {e.arrays.length
                    ? <>
                        <span className="text-gray-200">{e.arrays.slice(0, 3).join(', ')}{e.arrays.length > 3 ? ` +${e.arrays.length - 3}` : ''}</span>
                        {e.hosts_total > 0 && <span className="block text-[11.5px] text-gray-500 tabular-nums">{e.hosts_total} host{e.hosts_total === 1 ? '' : 's'}</span>}
                      </>
                    : <span className="text-gray-600">—</span>}
                </td>
                <td className="px-3 py-2.5 text-right tabular-nums">
                  {e.occurrences > 1
                    ? <span className="inline-flex items-center gap-1 text-gray-200"><Repeat size={11} className="text-gray-500" aria-hidden />{e.occurrences.toLocaleString()}×</span>
                    : <span className="text-gray-500">1×</span>}
                </td>
                <td className="px-3 py-2.5 whitespace-nowrap tabular-nums" title={e.first_seen || ''}>
                  <span className="text-gray-300">{fmtTs(e.first_seen)}</span>
                  <span className="block text-[11.5px] text-gray-500">
                    {e.log_event ? 'log event' : `${e.active ? 'open' : 'lasted'} ${fmtDuration(e.first_seen, e.cleared_at, e.active)}`}
                  </span>
                </td>
                <td className="px-3 py-2.5 text-gray-400 whitespace-nowrap tabular-nums" title={e.last_seen || ''}>{fmtTs(e.last_seen)}</td>
                {showResolved && (
                  <td className="px-3 py-2.5 whitespace-nowrap tabular-nums" title={e.cleared_at || ''}>
                    {e.cleared_at ? <span className="text-[#53c556]">{fmtTs(e.cleared_at)}</span> : <span className="text-gray-600">—</span>}
                  </td>
                )}
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function Alerts() {
  // Deep links: /alerts?array=09rw&severity=critical&status=resolved
  const [params] = useSearchParams()
  const initialSev = params.get('severity')
  const [severity, setSeverity] = useState<Severity | undefined>(
    SEVERITIES.includes(initialSev as Severity) ? (initialSev as Severity) : undefined)
  const [vendorFilter, setVendorFilter] = useState(params.get('vendor') ?? '')
  const [arrayFilter, setArrayFilter] = useState(params.get('array') ?? '')
  const [status, setStatus] = useState<StatusFilter>(
    (['active', 'resolved', 'all'] as StatusFilter[]).includes(params.get('status') as StatusFilter) ? params.get('status') as StatusFilter : 'active')
  const [grouped, setGrouped] = useState(params.get('group') !== 'off')
  const [offset, setOffset] = useState(0)
  const [sortBy, setSortBy] = useState('')
  const [sortDir, setSortDir] = useState('desc')
  const [expanded, setExpanded] = useState<number | null>(null)
  const [pagedOnly, setPagedOnly] = useState(false)
  const [showDdHelp, setShowDdHelp] = useState(false)
  const [scope, setScope] = useState<Scope>(params.get('scope') === 'hardware' ? 'hardware' : 'arrays')
  const [hwDays, setHwDays] = useState(30)
  const hw = scope === 'hardware'

  // Grouping applies to the Active view (one row per open problem); history lists every row.
  const isGrouped = grouped && status === 'active'

  // Reset offset on filter change
  useEffect(() => { setOffset(0); setExpanded(null) }, [severity, vendorFilter, arrayFilter, status, pagedOnly, grouped])

  // Array list for filters
  const { data: arrays = [] } = useQuery<ArraySummary[]>({
    queryKey: ['arrays'],
    queryFn: () => arraysApi.list(),
    staleTime: 60_000,
  })

  const uniqueArrays = useMemo(() => [...new Set(arrays.map((a) => a.array_name))].sort(), [arrays])
  const uniqueVendors = useMemo(() => [...new Set(arrays.map((a) => a.vendor))].sort(), [arrays])

  function handleSort(field: string) {
    if (sortBy === field) {
      setSortDir(sortDir === 'asc' ? 'desc' : 'asc')
    } else {
      setSortBy(field)
      setSortDir('desc')
    }
    setOffset(0)
  }

  const { data: result, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['alerts', severity, vendorFilter, arrayFilter, status, pagedOnly, isGrouped, offset, sortBy, sortDir],
    queryFn: () => alertsApi.list({
      severity,
      vendor: vendorFilter || undefined,
      array_name: arrayFilter || undefined,
      // active -> resolved:false, resolved -> resolved:true, all -> omit the filter
      // (backend treats absent `resolved` as "both").
      resolved: status === 'all' ? undefined : status === 'resolved',
      paged: pagedOnly || undefined,
      group: isGrouped ? 'event' : undefined,
      limit: PAGE_SIZE,
      offset,
      sort_by: sortBy || undefined,
      sort_dir: sortDir,
    }),
    enabled: !hw,
  })

  // Switch and 7-Mode filer hardware events (SAN data; unavailable off Postgres, then the switch is hidden).
  const hwOpenQ = useQuery({
    queryKey: ['hw-events', 'active'],
    queryFn: () => sanApi.hwEvents({ status: 'active' }),
    staleTime: 5 * 60_000,
    retry: false,
  })
  const hwQ = useQuery({
    queryKey: ['hw-events', status, severity, hwDays],
    queryFn: () => sanApi.hwEvents({ status, level: severity === 'unknown' ? undefined : severity, days: hwDays }),
    enabled: hw,
    staleTime: 60_000,
  })
  const hwAvailable = !!hwOpenQ.data?.available
  const hwOpen = hwOpenQ.data?.counts.active
  const hwOpenN = hwOpen ? hwOpen.critical + hwOpen.warning : 0

  const alerts = result?.data ?? []
  const total = result?.total ?? 0
  // The Resolved column is empty in the Active view, so it is hidden there.
  const showResolved = status !== 'active'
  // expand + severity + array + event + occ + opened + seen + [resolved] + paged
  const COLS = showResolved ? 9 : 8

  function toggle(id?: number) {
    if (id == null) return
    setExpanded((cur) => (cur === id ? null : id))
  }

  const chip = (on: boolean) =>
    `text-xs px-3 py-1.5 rounded-lg border transition-colors ${on
      ? 'bg-brand-600/15 text-brand-300 border-brand-600/40'
      : 'text-gray-400 border-gray-800 bg-gray-900 hover:border-gray-700 hover:text-gray-200'}`
  const select = 'bg-gray-900 border border-gray-800 text-xs text-gray-200 rounded-lg px-3 py-1.5 focus:outline-none focus:border-brand-600 appearance-none cursor-pointer'

  return (
    <div className="flex flex-col gap-4">
      {/* Header */}
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Alerts</h1>
          <span className="text-[13px] text-gray-400 tabular-nums">
            {hw
              ? `${(hwQ.data?.total ?? 0).toLocaleString()} ${status === 'active' ? 'open hardware events' : `hardware events${status === 'resolved' ? ' resolved' : ''} in the last ${hwDays} days`}`
              : `${total.toLocaleString()} ${isGrouped ? 'open problems, repeats on one array grouped' : status === 'active' ? 'open alerts' : 'alerts'}`}
          </span>
        </div>
        {!hw && <span className="text-xs text-gray-500">Click ▸ or double-click a row for details</span>}
      </header>

      {/* Filters: one row */}
      <div className="flex flex-wrap gap-2 items-center">
        {(hwAvailable || hw) && (
          <div role="group" aria-label="Source" className="inline-flex bg-gray-900 border border-gray-800 rounded-lg p-0.5">
            {([['arrays', 'Arrays'], ['hardware', 'Switches & filers']] as [Scope, string][]).map(([k, label]) => (
              <button key={k} aria-pressed={scope === k} onClick={() => setScope(k)}
                className={`text-xs px-3 py-1 rounded-md inline-flex items-center gap-1.5 ${scope === k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200'}`}>
                {label}
                {k === 'hardware' && hwOpenN > 0 && (
                  <span className={`text-[10.5px] tabular-nums rounded-full px-1.5 ${hwOpen?.critical ? 'bg-red-500/20 text-red-300' : 'bg-amber-500/20 text-amber-300'}`}
                        title={`${hwOpenN} open: ${hwOpen?.critical ?? 0} critical, ${hwOpen?.warning ?? 0} warning`}>{hwOpenN}</span>
                )}
              </button>
            ))}
          </div>
        )}

        <div role="group" aria-label="Severity" className="inline-flex bg-gray-900 border border-gray-800 rounded-lg p-0.5">
          {([undefined, ...SEVERITIES] as (Severity | undefined)[]).map((s) => (
            <button key={s ?? 'all'} aria-pressed={severity === s}
              onClick={() => setSeverity(s)}
              className={`text-xs px-3 py-1 rounded-md capitalize ${severity === s ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200'}`}>
              {s ?? 'All'}
            </button>
          ))}
        </div>

        {!hw && <>
        <div className="relative">
          <Filter size={13} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-500" />
          <select value={vendorFilter} onChange={(e) => setVendorFilter(e.target.value)} className={`${select} pl-7`} aria-label="Vendor">
            <option value="">All vendors</option>
            {uniqueVendors.map((v) => <option key={v} value={v}>{vendorName(v)}</option>)}
          </select>
        </div>

        <select value={arrayFilter} onChange={(e) => setArrayFilter(e.target.value)} className={`${select} w-48`} aria-label="Array">
          <option value="">All arrays</option>
          {arrayFilter && !uniqueArrays.includes(arrayFilter) && <option value={arrayFilter}>{arrayFilter}</option>}
          {uniqueArrays.map((a) => <option key={a} value={a}>{a}</option>)}
        </select>

        <button onClick={() => setGrouped((v) => !v)} aria-pressed={grouped} disabled={status !== 'active'}
          title="One row per array + event: the same event on several components of one array shows once, with its instances inside"
          className={`${chip(isGrouped)} inline-flex items-center gap-1.5 disabled:opacity-40 disabled:cursor-not-allowed`}>
          <Layers size={12} aria-hidden />Group repeats
        </button>

        <button
          onClick={() => setPagedOnly((v) => !v)}
          title="Only alerts that were sent to Datadog"
          aria-pressed={pagedOnly}
          className={`text-xs px-3 py-1.5 rounded-lg border ${pagedOnly
            ? 'bg-violet-500/15 text-violet-300 border-violet-500/30'
            : 'text-gray-400 border-gray-800 bg-gray-900 hover:border-gray-700'}`}
        >Paged only</button>
        </>}

        {hw && status !== 'active' && (
          <select value={hwDays} onChange={(e) => setHwDays(Number(e.target.value))} className={select} aria-label="Resolved within">
            {HW_DAYS.map((d) => <option key={d} value={d}>Last {d} days</option>)}
          </select>
        )}

        {/* Status filter: Active / Resolved / All */}
        <div role="group" aria-label="Status" className="ml-auto inline-flex bg-gray-900 border border-gray-800 rounded-lg p-0.5">
          {STATUSES.map((s) => (
            <button key={s.key} aria-pressed={status === s.key} onClick={() => setStatus(s.key)}
              className={`text-xs px-3 py-1 rounded-md ${status === s.key ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200'}`}>
              {s.label}
            </button>
          ))}
        </div>
      </div>

      {showDdHelp && <DatadogHelp onClose={() => setShowDdHelp(false)} />}
      {pagedOnly && <DatadogSendBanner />}

      {/* Table */}
      {hw ? (
        <div className="card px-2 pt-3 pb-2">
          {hwQ.isError ? (
            <ErrorState what="hardware events" error={hwQ.error} onRetry={() => hwQ.refetch()} />
          ) : hwQ.isLoading ? (
            <p className="text-gray-500 text-sm px-3 py-4">Loading…</p>
          ) : !hwQ.data?.items.length ? (
            <p className="text-gray-400 text-sm py-6 text-center">No hardware events match these filters.</p>
          ) : (
            <HardwareTable items={hwQ.data.items} showResolved={showResolved} />
          )}
          <p className="text-[11.5px] text-gray-500 px-3 pt-2">
            Shelf “information condition” events show as Info: they clear within one poll.
          </p>
        </div>
      ) : (
      <div className="card px-2 pt-3 pb-2">
        {isError ? (
          <ErrorState what="alerts" error={error} onRetry={() => refetch()} />
        ) : isLoading ? (
          <p className="text-gray-500 text-sm px-3 py-4">Loading…</p>
        ) : alerts.length === 0 ? (
          <p className="text-gray-400 text-sm py-6 text-center">No alerts match these filters.</p>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800">
                    <th className="w-8" aria-label="Expand" />
                    <SortHeader label="Severity" field="severity" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Array" field="array_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Event" field="event" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} className="w-[38%]" />
                    <SortHeader label="Occurrences" field="event_occurrences" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} align="right" />
                    <SortHeader label="Opened" field="opened" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Last seen" field="last_seen" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    {showResolved && <SortHeader label="Resolved" field="closed" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />}
                    <th scope="col" className="px-3 pb-2 pt-1 text-left text-[11px] font-medium text-gray-500 uppercase tracking-[.04em]">
                      <span className="inline-flex items-center gap-1">
                        Paged
                        <button
                          onClick={() => setShowDdHelp((v) => !v)}
                          className={`hover:text-gray-300 ${showDdHelp ? 'text-violet-300' : ''}`}
                          aria-label="When does an alert open a ticket?"
                          title="When does an alert open a ticket? An alert pages only if Datadog paging is on and it matches the paging scope in Settings → Datadog (vendor × location, severity, not muted). Datadog then opens the ServiceNow incident. Click for details."
                        ><HelpCircle size={12} /></button>
                      </span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {alerts.map((alert) => {
                    const occ = alert.event_occurrences ?? alert.occurrence_count ?? 1
                    const n = alert.component_count ?? 1
                    const isOpen = expanded === alert.id
                    return (
                      <Fragment key={alert.id}>
                        <tr className="border-b border-[#1f242d] hover:bg-gray-800/30 cursor-pointer align-top" onDoubleClick={() => toggle(alert.id)}>
                          <td className="pl-2 pr-1 py-2.5 text-gray-500">
                            <button onClick={(e) => { e.stopPropagation(); toggle(alert.id) }} aria-expanded={isOpen}
                                    aria-label={isOpen ? 'Collapse' : 'Expand'} className="hover:text-gray-200">
                              {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                            </button>
                          </td>
                          <td className="px-3 py-2.5"><SeverityLabel severity={alert.severity} /></td>
                          <td className="px-3 py-2.5 whitespace-nowrap">
                            <span className="font-mono text-gray-100">{alert.array_name}</span>
                            <span className="block text-[11.5px] text-gray-500">{vendorName(alert.vendor)}</span>
                          </td>
                          <td className="px-3 py-2.5 max-w-0 w-[38%]">
                            <span className="flex items-center gap-2 min-w-0">
                              <span className="text-gray-200 truncate" title={alert.event || ''}>{alert.event || '—'}</span>
                              {isGrouped && n > 1 && (
                                <span className="shrink-0 text-[11px] text-gray-300 bg-[#1f2530] rounded-full px-2 py-px tabular-nums"
                                      title={`${n} open instances of this event on this array (different components); expand to list them`}>
                                  {n} instances
                                </span>
                              )}
                            </span>
                            <span className="block text-[11.5px] text-gray-500 truncate" title={alert.component_name || ''}>
                              {isGrouped && n > 1 ? `latest: ${alert.component_name || alert.component_type || '—'}` : (alert.component_name || alert.component_type || '—')}
                            </span>
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums">
                            {occ > 1
                              ? <span className="inline-flex items-center gap-1 text-gray-200" title="Times this event occurred on this array">
                                  <Repeat size={11} className="text-gray-500" aria-hidden />{occ.toLocaleString()}×
                                </span>
                              : <span className="text-gray-500">1×</span>}
                          </td>
                          <td className="px-3 py-2.5 whitespace-nowrap tabular-nums" title={alert.opened || ''}>
                            <span className="text-gray-300">{fmtTs(alert.opened)}</span>
                            <span className="block text-[11.5px] text-gray-500"
                                  title="Open → resolved, or open so far for an active alert">
                              {alert.resolved ? 'lasted' : 'open'} {fmtDuration(alert.opened, alert.closed, !alert.resolved)}
                            </span>
                          </td>
                          <td className="px-3 py-2.5 text-gray-400 whitespace-nowrap tabular-nums" title={alert.collected_at || alert.last_seen || ''}>
                            {fmtTs(alert.last_seen || alert.collected_at)}
                          </td>
                          {showResolved && (
                            <td className="px-3 py-2.5 whitespace-nowrap tabular-nums" title={alert.closed || ''}>
                              {alert.resolved
                                ? <span className="text-[#53c556]">{fmtTs(alert.closed)}</span>
                                : <span className="text-gray-600">—</span>}
                            </td>
                          )}
                          <td className="px-3 py-2.5">
                            {alert.datadog_paged
                              ? <DatadogPagedCell alert={alert} />
                              : <span className="text-gray-600">—</span>}
                          </td>
                        </tr>
                        {isOpen && <AlertDetail alert={alert} colSpan={COLS} grouped={isGrouped} />}
                      </Fragment>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <Pagination total={total} offset={offset} limit={PAGE_SIZE} onChange={setOffset} />
          </>
        )}
      </div>
      )}
    </div>
  )
}
