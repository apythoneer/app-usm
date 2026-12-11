import { useState, useEffect, useMemo, Fragment } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Filter, ChevronUp, ChevronDown, ChevronRight, Repeat, HelpCircle, X, CircleDot, CheckCircle2, Clock, AlertTriangle } from 'lucide-react'
import ErrorState from '@/components/common/ErrorState'
import Pagination from '@/components/common/Pagination'
import VendorBadge from '@/components/common/VendorBadge'
import { arraysApi } from '@/api/arrays'
import { alertsApi } from '@/api/alerts'
import { settingsApi } from '@/api/settings'
import { severityBg } from '@/utils/formatters'
import type { Alert, ArraySummary, Severity } from '@/api/types'
import { fmtDateTime, parseUtc } from '@/utils/time'

const PAGE_SIZE = 50
const SEVERITIES: Severity[] = ['critical', 'warning', 'info']
type StatusFilter = 'active' | 'resolved' | 'all'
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
        When the alert clears on the array, ORBITS sends Datadog a recovery.
      </p>
      <p className="text-gray-500">Paging is off in the dev environment, so nothing shows as paged there.</p>
    </div>
  )
}

// ── Sort header ───────────────────────────────────────────────────────────────

function SortHeader({ label, field, sortBy, sortDir, onSort, align = 'left' }: {
  label: string; field: string; sortBy: string; sortDir: string
  onSort: (field: string) => void; align?: 'left' | 'right'
}) {
  const active = sortBy === field
  return (
    <th
      className={`px-4 py-2 text-xs text-gray-500 uppercase tracking-wide cursor-pointer hover:text-gray-300 select-none ${
        align === 'right' ? 'text-right' : 'text-left'
      }`}
      onClick={() => onSort(field)}
    >
      <span className="inline-flex items-center gap-1">
        {label}
        {active ? (
          sortDir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />
        ) : (
          <span className="w-3" />
        )}
      </span>
    </th>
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

function AlertDetail({ alert, colSpan }: { alert: Alert; colSpan: number }) {
  const occ = alert.event_occurrences ?? alert.occurrence_count ?? 1
  return (
    <tr className="bg-gray-900/60">
      <td colSpan={colSpan} className="px-6 py-4 border-b border-gray-800">
        <div className="grid grid-cols-2 md:grid-cols-4 gap-x-6 gap-y-3">
          <DetailField label="Event" value={alert.event} />
          <DetailField label="Component" value={
            [alert.component_type, alert.component_name].filter(Boolean).join(': ') || undefined
          } />
          <DetailField label="Message ID" value={alert.message_id} mono />
          <DetailField label="Severity" value={
            <span className={`text-xs font-medium px-2 py-0.5 rounded border ${severityBg(alert.severity)}`}>{alert.severity}</span>
          } />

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
                       title="ORBITS resolves an alert when the array stops reporting it. Alerts aren't resolved by hand here.">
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
      </td>
    </tr>
  )
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function Alerts() {
  const [severity, setSeverity] = useState<Severity | undefined>()
  const [vendorFilter, setVendorFilter] = useState('')
  const [arrayFilter, setArrayFilter] = useState('')
  const [status, setStatus] = useState<StatusFilter>('active')
  const [offset, setOffset] = useState(0)
  const [sortBy, setSortBy] = useState('')
  const [sortDir, setSortDir] = useState('desc')
  const [expanded, setExpanded] = useState<number | null>(null)
  const [pagedOnly, setPagedOnly] = useState(false)
  const [showDdHelp, setShowDdHelp] = useState(false)

  // Reset offset on filter change
  useEffect(() => { setOffset(0); setExpanded(null) }, [severity, vendorFilter, arrayFilter, status, pagedOnly])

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
    queryKey: ['alerts', severity, vendorFilter, arrayFilter, status, pagedOnly, offset, sortBy, sortDir],
    queryFn: () => alertsApi.list({
      severity,
      vendor: vendorFilter || undefined,
      array_name: arrayFilter || undefined,
      // active -> resolved:false, resolved -> resolved:true, all -> omit the filter
      // (backend treats absent `resolved` as "both").
      resolved: status === 'all' ? undefined : status === 'resolved',
      paged: pagedOnly || undefined,
      limit: PAGE_SIZE,
      offset,
      sort_by: sortBy || undefined,
      sort_dir: sortDir,
    }),
  })

  const alerts = result?.data ?? []
  const total = result?.total ?? 0
  // The Resolved column is empty in the Active view, so it is hidden there.
  const showResolved = status !== 'active'
  // expand + severity + array + vendor + event + component + occ + reported + seen
  // + [resolved] + duration + paged
  const COLS = showResolved ? 12 : 11

  function toggle(id?: number) {
    if (id == null) return
    setExpanded((cur) => (cur === id ? null : id))
  }

  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3">
        <h2 className="text-xl font-semibold text-white">
          Alerts <span className="text-gray-500 text-sm ml-2">({total.toLocaleString()})</span>
        </h2>
        <span className="text-xs text-gray-500">Double-click a row (or ▸) to expand</span>
      </div>

      {/* Filters */}
      <div className="flex flex-wrap gap-2 items-center">
        <button
          onClick={() => setSeverity(undefined)}
          className={`text-xs px-3 py-1.5 rounded border ${!severity ? 'bg-brand-600/20 text-brand-400 border-brand-500/30' : 'text-gray-400 border-gray-700 hover:border-gray-500'}`}
        >All</button>
        {SEVERITIES.map((s) => (
          <button
            key={s}
            onClick={() => setSeverity(s === severity ? undefined : s)}
            className={`text-xs px-3 py-1.5 rounded border ${severity === s ? severityBg(s) : 'text-gray-400 border-gray-700 hover:border-gray-500'}`}
          >{s}</button>
        ))}

        <span className="text-gray-700 mx-1">|</span>

        {/* Vendor filter */}
        <div className="relative">
          <Filter size={13} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-500" />
          <select
            value={vendorFilter}
            onChange={(e) => setVendorFilter(e.target.value)}
            className="bg-gray-800 border border-gray-700 text-xs text-gray-200 rounded-lg pl-7 pr-3 py-1.5 focus:outline-none focus:border-brand-500 appearance-none cursor-pointer"
          >
            <option value="">All vendors</option>
            {uniqueVendors.map((v) => <option key={v} value={v}>{v}</option>)}
          </select>
        </div>

        {/* Array filter */}
        <select
          value={arrayFilter}
          onChange={(e) => setArrayFilter(e.target.value)}
          className="bg-gray-800 border border-gray-700 text-xs text-gray-200 rounded-lg px-3 py-1.5 focus:outline-none focus:border-brand-500 w-48 appearance-none cursor-pointer"
        >
          <option value="">All arrays</option>
          {uniqueArrays.map((a) => <option key={a} value={a}>{a}</option>)}
        </select>

        <button
          onClick={() => setPagedOnly((v) => !v)}
          title="Only alerts that were sent to Datadog"
          className={`text-xs px-3 py-1.5 rounded border ${pagedOnly
            ? 'bg-violet-500/15 text-violet-300 border-violet-500/30'
            : 'text-gray-400 border-gray-700 hover:border-gray-500'}`}
        >Paged only</button>

        {/* Status filter: Active / Resolved / All */}
        <div className="ml-auto inline-flex rounded-lg border border-gray-700 overflow-hidden">
          {STATUSES.map((s) => (
            <button
              key={s.key}
              onClick={() => setStatus(s.key)}
              className={`text-xs px-3 py-1.5 border-l first:border-l-0 border-gray-700 ${
                status === s.key
                  ? 'bg-brand-600/20 text-brand-400'
                  : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800/50'
              }`}
            >{s.label}</button>
          ))}
        </div>
      </div>

      {showDdHelp && <DatadogHelp onClose={() => setShowDdHelp(false)} />}
      {pagedOnly && <DatadogSendBanner />}

      {/* Table */}
      <div className="card">
        {isError ? (
          <ErrorState what="alerts" error={error} onRetry={() => refetch()} />
        ) : isLoading ? (
          <p className="text-gray-500 text-sm">Loading...</p>
        ) : alerts.length === 0 ? (
          <p className="text-gray-500 text-sm py-4 text-center">No alerts found</p>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b border-gray-700/50 bg-gray-800/40">
                    <th className="w-8" />
                    <SortHeader label="Severity" field="severity" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Array" field="array_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Vendor" field="vendor" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Event" field="event" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Component" field="component_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Occurrences" field="event_occurrences" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} align="right" />
                    <SortHeader label="Reported (array)" field="opened" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    <SortHeader label="Seen (platform)" field="last_seen" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                    {showResolved && <SortHeader label="Resolved" field="closed" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />}
                    <th className="px-3 py-2 text-left text-xs text-gray-500 uppercase tracking-wide whitespace-nowrap"
                        title="Open → resolved, or open so far for an active alert">Duration</th>
                    <th className="px-3 py-2 text-left text-xs text-gray-500 uppercase tracking-wide">
                      <span className="inline-flex items-center gap-1">
                        Paged
                        <button
                          onClick={() => setShowDdHelp((v) => !v)}
                          className={`hover:text-gray-300 ${showDdHelp ? 'text-violet-300' : ''}`}
                          title="When does an alert open a ticket? An alert pages only if Datadog paging is on and it matches the paging scope in Settings → Datadog (vendor × location, severity, not muted). Datadog then opens the ServiceNow incident. Click for details."
                        ><HelpCircle size={12} /></button>
                      </span>
                    </th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-gray-800/50">
                  {alerts.map((alert) => {
                    const occ = alert.event_occurrences ?? alert.occurrence_count ?? 1
                    const isOpen = expanded === alert.id
                    return (
                      <Fragment key={alert.id}>
                        <tr
                          className="hover:bg-gray-800/30 cursor-pointer"
                          onDoubleClick={() => toggle(alert.id)}
                        >
                          <td className="px-2 py-2 text-gray-500" onClick={(e) => { e.stopPropagation(); toggle(alert.id) }}>
                            {isOpen ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
                          </td>
                          <td className="px-4 py-2">
                            <span className={`text-xs font-medium px-2 py-0.5 rounded border ${severityBg(alert.severity)}`}>
                              {alert.severity}
                            </span>
                          </td>
                          <td className="px-4 py-2 font-mono text-xs text-gray-200">{alert.array_name}</td>
                          <td className="px-4 py-2 text-xs"><VendorBadge vendor={alert.vendor} /></td>
                          <td className="px-4 py-2 text-xs text-gray-300 max-w-xs truncate" title={alert.event || ''}>{alert.event || '—'}</td>
                          <td className="px-4 py-2 text-xs text-gray-400 max-w-[12rem] truncate" title={alert.component_name || ''}>{alert.component_name || '—'}</td>
                          <td className="px-4 py-2 text-xs text-right">
                            {occ > 1
                              ? <span className="inline-flex items-center gap-1 text-amber-400 font-medium" title="Times this event occurred on this array">
                                  <Repeat size={11} />{occ}×
                                </span>
                              : <span className="text-gray-500">1×</span>}
                          </td>
                          <td className="px-4 py-2 text-xs text-gray-400 whitespace-nowrap" title={alert.opened || ''}>{fmtTs(alert.opened)}</td>
                          <td className="px-4 py-2 text-xs text-gray-500 whitespace-nowrap" title={alert.collected_at || alert.last_seen || ''}>{fmtTs(alert.last_seen || alert.collected_at)}</td>
                          {showResolved && (
                            <td className="px-4 py-2 text-xs whitespace-nowrap" title={alert.closed || ''}>
                              {alert.resolved
                                ? <span className="text-green-400/80">{fmtTs(alert.closed)}</span>
                                : <span className="text-gray-600">—</span>}
                            </td>
                          )}
                          <td className="px-3 py-2 text-xs text-gray-400 whitespace-nowrap tabular-nums">
                            {fmtDuration(alert.opened, alert.closed, !alert.resolved)}
                          </td>
                          <td className="px-3 py-2 text-xs">
                            {alert.datadog_paged
                              ? <DatadogPagedCell alert={alert} />
                              : <span className="text-gray-600">—</span>}
                          </td>
                        </tr>
                        {isOpen && <AlertDetail alert={alert} colSpan={COLS} />}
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
    </div>
  )
}
