import { Fragment, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Search } from 'lucide-react'
import { clsx } from 'clsx'
import {
  FIELD_LABEL, inventoryApi, zoneLabel, type DriftItem, type InventoryItem, type ReachProbe,
} from '@/api/inventory'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { vendorName } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const

type View = 'problems' | 'offline' | 'drift' | 'all'
const VIEWS: [View, string][] = [['problems', 'Needs attention'], ['offline', 'Offline in ORBITS'], ['drift', 'Sheet drift'], ['all', 'All']]

function statusOf(i: InventoryItem): { status: StatusKey; label: string } {
  if (i.level === 'critical') return { status: 'critical', label: i.wrong_zone ? 'Wrong zone' : 'Unreachable' }
  if (i.level === 'warning') return { status: 'warning', label: 'Sheet drift' }
  if (i.level === 'unprobed') return { status: 'neutral', label: 'Not probed' }
  return { status: 'good', label: 'OK' }
}

function healthOf(h: string | null): { status: StatusKey; label: string } {
  switch ((h ?? '').toLowerCase()) {
    case 'healthy': return { status: 'good', label: 'Healthy' }
    case 'warning': return { status: 'warning', label: 'Warning' }
    case 'critical': return { status: 'critical', label: 'Critical' }
    case 'offline': return { status: 'neutral', label: 'Offline' }
    default: return { status: 'neutral', label: '—' }
  }
}

function Tile({ label, value, sub, tone, onClick }: { label: string; value: string; sub?: string; tone?: string; onClick?: () => void }) {
  const C = onClick ? 'button' : 'div'
  return (
    <C onClick={onClick} className={clsx('bg-gray-900 border border-gray-800 rounded-xl px-4 py-3 flex flex-col gap-1 min-w-0 text-left',
      onClick && 'hover:border-gray-600')}>
      <span className="text-xs text-gray-400">{label}</span>
      <span className="text-xl font-semibold tabular-nums whitespace-nowrap" style={{ color: tone ?? '#e7e9ee' }}>{value}</span>
      {sub && <span className="text-[11.5px] text-gray-500 truncate" title={sub}>{sub}</span>}
    </C>
  )
}

/** One runner's verdict in a table cell: reachable + latency, or the failure. */
function ProbeCell({ p }: { p?: ReachProbe }) {
  if (!p) return <span className="text-gray-600">not probed</span>
  if (p.reachable) {
    return (
      <span className="inline-flex items-center gap-1.5 whitespace-nowrap" title={`Open: ${p.ports_open.join(', ') || 'none'} · probed ${fmtDateTime(p.collected_at)}`}>
        <StatusLabel status="good">Reachable</StatusLabel>
        {p.latency_ms != null && <span className="text-[11.5px] text-gray-500 tabular-nums">{p.latency_ms} ms</span>}
      </span>
    )
  }
  const why = p.dns_ok === false ? 'DNS fails' : p.ports_open.length ? `only ${p.ports_open.join(', ')} open` : 'no port open'
  return (
    <span className="inline-flex items-center gap-1.5 whitespace-nowrap" title={p.error ?? undefined}>
      <StatusLabel status="critical">No</StatusLabel>
      <span className="text-[11.5px] text-gray-500">{why}</span>
    </span>
  )
}

function ProbeDetail({ p }: { p: ReachProbe }) {
  const yes = (v: boolean | null) => (v == null ? '—' : v ? 'yes' : 'no')
  return (
    <div className="bg-[#12161d] border border-[#1f242d] rounded-lg px-3 py-2 text-[12px] flex flex-col gap-1 min-w-[240px] flex-1">
      <div className="flex items-center justify-between gap-2">
        <span className="font-medium text-gray-200">{zoneLabel(p.zone)} runner <span className="font-mono text-gray-500">({p.runner})</span></span>
        {p.reachable ? <StatusLabel status="good">Reachable</StatusLabel> : <StatusLabel status="critical">Not reachable</StatusLabel>}
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 text-gray-400">
        <dt>DNS</dt><dd className="text-gray-300">{yes(p.dns_ok)}</dd>
        <dt>Ports open</dt><dd className="text-gray-300 tabular-nums">{p.ports_open.length ? p.ports_open.join(', ') : 'none'} <span className="text-gray-500">of {p.ports_tested.join(', ')}</span></dd>
        <dt>TLS · HTTP</dt><dd className="text-gray-300">{yes(p.tls_ok)} · {p.http_status ?? '—'}</dd>
        <dt>Latency</dt><dd className="text-gray-300 tabular-nums">{p.latency_ms != null ? `${p.latency_ms} ms` : '—'}</dd>
        {p.best_address && <><dt>Address</dt><dd className="text-gray-300 font-mono truncate">{p.best_address}</dd></>}
        {p.error && <><dt>Error</dt><dd className="text-[#f06a6b]">{p.error}</dd></>}
        <dt>Probed</dt><dd className="text-gray-300">{fmtDateTime(p.collected_at, SHORT)}</dd>
      </dl>
    </div>
  )
}

function DriftTable({ rows, showDevice, arrayName }: { rows: DriftItem[]; showDevice?: boolean; arrayName?: string }) {
  return (
    <table className="w-full text-[12.5px]">
      <thead>
        <tr className="text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
          {showDevice && <th className="font-medium py-1 pr-3">Sheet row</th>}
          <th className="font-medium py-1 pr-3">Field</th>
          <th className="font-medium py-1 pr-3">Sheet says</th>
          <th className="font-medium py-1 pr-3">Observed</th>
          <th className="font-medium py-1 pr-3">Open since</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((d) => (
          <tr key={`${d.id}-${d.device}-${d.field}-${d.kind}`} className="border-t border-[#1f242d] align-top">
            {showDevice && <td className="py-1.5 pr-3 font-mono text-gray-200">{d.device}</td>}
            <td className="py-1.5 pr-3 whitespace-nowrap">
              {d.severity === 'info'
                ? <span className="text-gray-400">{FIELD_LABEL[d.field] ?? d.field} <span className="text-gray-600">(info)</span></span>
                : <StatusLabel status="warning">{FIELD_LABEL[d.field] ?? d.field}</StatusLabel>}
              {!showDevice && d.device && d.device.toLowerCase() !== arrayName?.toLowerCase() && <span className="block text-[11px] text-gray-500 font-mono">{d.device}</span>}
            </td>
            <td className="py-1.5 pr-3 font-mono text-gray-300 break-all">{d.sheet_value ?? '—'}</td>
            <td className="py-1.5 pr-3 text-gray-300 break-all">
              {d.kind === 'not_seen' || d.kind === 'dns' ? d.text : <span className="font-mono">{d.observed_value ?? '—'}</span>}
            </td>
            <td className="py-1.5 pr-3 text-gray-400 whitespace-nowrap">{fmtDateTime(d.first_seen_at, { month: 'short', day: 'numeric' })}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

/** Network reach from every probe runner and storage-sheet drift, per ORBITS array. */
export default function InventoryHealth() {
  const [params, setParams] = useSearchParams()
  const view = (params.get('view') as View) || 'problems'
  const vendor = params.get('vendor') || ''
  const [search, setSearch] = useState(params.get('q') ?? '')
  const [open, setOpen] = useState<Set<string>>(() => new Set(params.get('q') ? [params.get('q')!.toLowerCase()] : []))
  const q = useQuery({ queryKey: ['inventory'], queryFn: inventoryApi.all, staleTime: 5 * 60_000 })

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (v == null || v === '') p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }

  const d = q.data
  const all = d?.items ?? []
  const runners = d?.runners ?? []
  const vendors = useMemo(() => [...new Set(all.map((i) => i.vendor))].sort(), [all])
  const inView = (i: InventoryItem, v: View) =>
    v === 'all' || (v === 'problems' ? i.level === 'critical' || i.level === 'warning'
      : v === 'offline' ? (i.health ?? '').toLowerCase() === 'offline' : i.drift.length > 0)
  const s = search.trim().toLowerCase()
  const items = all.filter((i) => inView(i, view) && (!vendor || i.vendor === vendor)
    && (!s || i.array_name.toLowerCase().includes(s) || i.reason.toLowerCase().includes(s) || (i.target_key ?? '').includes(s)))
  const offline = all.filter((i) => (i.health ?? '').toLowerCase() === 'offline').length
  const lastProbe = runners.map((r) => r.last_probe).filter(Boolean).sort().slice(-1)[0]
  const byField = Object.entries(d?.drift.by_field ?? {}).sort((a, b) => b[1] - a[1])
  const sheetOnly = (d?.sheet_only ?? []).filter((x) => x.severity !== 'info')
  const sheetOnlyInfo = (d?.sheet_only ?? []).length - sheetOnly.length
  const toggle = (n: string) => setOpen((o) => { const x = new Set(o); if (x.has(n)) x.delete(n); else x.add(n); return x })
  const cols = 4 + runners.length

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Inventory health</h1>
          <span className="text-[13px] text-gray-400">
            {d ? `Network reach from ${runners.map((r) => zoneLabel(r.zone)).join(' and ')} and storage-sheet drift for ${all.length} arrays`
              : 'Network reach and storage-sheet drift per array'}
            {lastProbe && <> · probed {fmtDateTime(lastProbe, SHORT)}</>}
          </span>
        </div>
        <div role="group" aria-label="Show" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {VIEWS.map(([k, label]) => (
            <button key={k} aria-pressed={view === k} onClick={() => setParam('view', k === 'problems' ? null : k)}
              className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', view === k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
              {label}
              {d && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">{all.filter((i) => inView(i, k)).length}</span>}
            </button>
          ))}
        </div>
      </header>

      {q.error ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Inventory data is unavailable: {apiErrorMessage(q.error)}</p>
      ) : !d ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(175px, 1fr))' }}>
            <Tile label="Reachable from every runner" value={`${d.reach.all} of ${all.length}`}
                  sub={`${d.reach.some} own zone only · ${d.reach.unprobed} not probed`} />
            <Tile label="Unreachable" value={String(d.unreachable)} tone={d.unreachable ? STATUS.critical.color : undefined}
                  sub={d.offline_explained ? `explains ${d.offline_explained} of ${offline} offline arrays` : 'no runner reaches them'}
                  onClick={() => setParam('view', null)} />
            <Tile label="Wrong collector zone" value={String(d.wrong_zone)} tone={d.wrong_zone ? STATUS.critical.color : undefined}
                  sub="own zone can't reach it; another can" />
            <Tile label="Offline but reachable" value={String(d.offline_reachable)} tone={d.offline_reachable ? STATUS.warning.color : undefined}
                  sub="network fine: credentials or collector" onClick={() => setParam('view', 'offline')} />
            <Tile label="Sheet drift" value={`${d.drift.open}`} tone={d.drift.open ? STATUS.warning.color : undefined}
                  sub={`on ${d.drift.arrays} arrays${byField[0] ? ` · mostly ${(FIELD_LABEL[byField[0][0]] ?? byField[0][0]).toLowerCase()}` : ''}`}
                  onClick={() => setParam('view', 'drift')} />
          </section>

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[260px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search array or reason"
                aria-label="Search arrays" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            <select value={vendor} onChange={(e) => setParam('vendor', e.target.value)} aria-label="Vendor"
              className="bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-[13px] text-gray-200">
              <option value="">All vendors</option>
              {vendors.map((v) => <option key={v} value={v}>{vendorName(v)}</option>)}
            </select>
            <span className="text-[12px] text-gray-500 ml-auto">{items.length} array{items.length === 1 ? '' : 's'}</span>
          </div>

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[960px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="font-medium pb-2 pt-1 px-3 w-[130px]">Status</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Array</th>
                    {runners.map((r) => <th key={r.id} scope="col" className="font-medium pb-2 pt-1 px-3 w-[170px]">From {zoneLabel(r.zone)}</th>)}
                    <th scope="col" className="font-medium pb-2 pt-1 px-3 w-[110px]">In ORBITS</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3 w-[90px] text-right">Drift</th>
                  </tr>
                </thead>
                <tbody>
                  {items.length === 0 && (
                    <tr><td colSpan={cols} className="text-center text-gray-400 py-8">
                      {view === 'problems' && !s && !vendor ? 'Every array is reachable and matches the sheet.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {items.map((i) => {
                    const st = statusOf(i)
                    const h = healthOf(i.health)
                    const isOpen = open.has(i.array_name.toLowerCase())
                    const probe = Object.fromEntries(i.probes.map((p) => [p.runner, p]))
                    const Chevron = isOpen ? ChevronDown : ChevronRight
                    return (
                      <Fragment key={i.array_name}>
                        <tr onClick={() => toggle(i.array_name.toLowerCase())} aria-expanded={isOpen}
                          className={clsx('border-b border-[#1f242d] align-top cursor-pointer', isOpen ? 'bg-[#161b23]' : 'hover:bg-[#161b23]')}>
                          <td className="px-3 py-2.5"><StatusLabel status={st.status} className="font-medium">{st.label}</StatusLabel></td>
                          <td className="px-3 py-2.5 min-w-0">
                            <span className="flex items-center gap-1.5">
                              <Chevron size={13} className="text-gray-500 shrink-0" aria-hidden />
                              <button onClick={(e) => { e.stopPropagation(); openArray(i.array_name) }}
                                className="font-mono text-gray-100 hover:text-brand-400 truncate">{i.array_name}</button>
                            </span>
                            <span className="block text-[11.5px] text-gray-500 pl-[19px]">
                              {vendorName(i.vendor)} {i.model ?? ''}{i.group ? ` · ${i.group}` : ''} · polled from {zoneLabel(i.zone)}
                            </span>
                            {i.level !== 'ok' && (
                              <span className="block text-[12px] mt-0.5 pl-[19px]" style={{ color: STATUS[st.status].color }}>
                                {i.reason}{i.wrong_zone && i.suggest_zone ? ` (move it to the ${zoneLabel(i.suggest_zone)} zone)` : ''}
                              </span>
                            )}
                          </td>
                          {runners.map((r) => <td key={r.id} className="px-3 py-2.5"><ProbeCell p={probe[r.id]} /></td>)}
                          <td className="px-3 py-2.5" title={i.health_reason ?? undefined}>
                            {i.health ? <StatusLabel status={h.status}>{h.label}</StatusLabel> : <span className="text-gray-600">—</span>}
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums">
                            {i.drift_open ? <span style={{ color: STATUS.warning.color }}>{i.drift_open}</span>
                              : <span className="text-gray-600">{i.drift_info ? `${i.drift_info} info` : '—'}</span>}
                          </td>
                        </tr>
                        {isOpen && (
                          <tr className="border-b border-[#1f242d] bg-[#161b23]">
                            <td colSpan={cols} className="px-3 pb-3 pt-1">
                              <div className="flex flex-col gap-3 pl-[19px]">
                                {i.offline_reachable && (
                                  <p className="text-[12.5px]" style={{ color: STATUS.warning.color }}>
                                    Offline in ORBITS although its {zoneLabel(i.zone)} runner reaches it: the network path is fine, so check the
                                    array's credentials in Settings or the {zoneLabel(i.zone)} collector.
                                  </p>
                                )}
                                {i.probes.length
                                  ? <div className="flex flex-wrap gap-2">{i.probes.map((p) => <ProbeDetail key={p.runner} p={p} />)}</div>
                                  : <p className="text-[12.5px] text-gray-400">{i.reason}.</p>}
                                {i.drift.length > 0 && (
                                  <div className="flex flex-col gap-1">
                                    <span className="text-[12px] font-medium text-gray-300">Storage sheet vs array</span>
                                    <DriftTable rows={i.drift} arrayName={i.array_name} />
                                  </div>
                                )}
                                {i.target_key && <span className="text-[11.5px] text-gray-500">Probe target <span className="font-mono">{i.target_key}</span></span>}
                              </div>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </div>

          {sheetOnly.length > 0 && (view === 'drift' || view === 'problems' || view === 'all') && (
            <section aria-labelledby="sheet-only-h" className="bg-gray-900 border border-gray-800 rounded-xl px-4 py-3 flex flex-col gap-2 min-w-0">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <h2 id="sheet-only-h" className="panel-title">Sheet rows not monitored in ORBITS</h2>
                <span className="text-xs text-gray-500">{sheetOnly.length} difference{sheetOnly.length === 1 ? '' : 's'}{sheetOnlyInfo ? ` · ${sheetOnlyInfo} info not shown` : ''}</span>
              </div>
              <div className="overflow-x-auto"><DriftTable rows={sheetOnly} showDevice /></div>
            </section>
          )}

          <p className="text-xs text-gray-500">
            Every day the inventory platform probes each array from {runners.length} runner{runners.length === 1 ? '' : 's'} (
            {runners.map((r) => `${zoneLabel(r.zone)}: ${r.id}`).join(', ')}): DNS, the API and SSH ports, TLS and HTTP. An array is
            {' '}Unreachable when no runner gets through, and in the Wrong zone when the runner of its own collector zone fails but
            {' '}another succeeds. Sheet drift compares the storage inventory sheet with what the arrays report; code levels missing
            {' '}from the sheet are informational and not rated. Data from the storage-ops collection platform.
          </p>
        </>
      )}
    </div>
  )
}
