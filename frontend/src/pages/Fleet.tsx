import { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { X, Search, ChevronDown, ChevronUp, Bell, Cpu, Layers, Info } from 'lucide-react'
import { clsx } from 'clsx'
import { arraysApi } from '@/api/arrays'
import { replicationApi } from '@/api/replication'
import { quotasApi, systemsFor } from '@/api/quotas'
import { sanApi } from '@/api/san'
import { protectionApi, protectionFor } from '@/api/protection'
import { inventoryApi, zoneLabel } from '@/api/inventory'
import { objectStorageApi } from '@/api/objectStorage'
import type { FleetArray, ArrayTableRow } from '@/api/types'
import { ago, fmtDateTime, fmtDay } from '@/utils/time'
import { formatBytes, vendorName } from '@/utils/formatters'
import {
  capacityHex, effectiveUtilPct, useCapacityPolicy, EOL_HELP, EOL_LABELS, CAPACITY_CRIT_PCT, CAPACITY_WARN_PCT,
} from '@/utils/capacity'
import { openArray } from '@/components/arrays/arrayDetail'
import { hostsApi } from '@/api/hosts'
import { pathsApi, pathsFor } from '@/api/paths'
import { Meter, Spark, StatusIcon, STATUS, ACCENT, type StatusKey } from '@/components/overview/ui'

const CSPS = ['AWS', 'Azure', 'GCP', 'On-Prem'] as const
// Validated dark categorical hues (data-viz reference palette, dark surface).
const CSP_COLOR: Record<string, string> = {
  AWS: '#3987e5', Azure: '#d95926', GCP: '#199e70', 'On-Prem': '#c98500',
}
const TECH_ORDER = ['Block', 'File', 'Object', 'Unknown']

// Same binary units (TiB / PiB) as every other page.
const fmtCap = (b: number) => formatBytes(b)
// Only arrays reported within the freshness window count toward capacity; stale
// rows keep their last-known size for display, never-collected rows have none.
const counts = (a: FleetArray) => !a.status || a.status === 'reporting'
// What an array adds to capacity totals: end-of-life arrays (on-prem past EOSL or
// "Phasing out") add only their used capacity (backend services/array_lifecycle).
const capOf = (a: FleetArray) => (counts(a) ? (a.cap_counted ?? a.cap_total) : 0)
const usedOf = (a: FleetArray) => (counts(a) ? a.cap_used : 0)
// end-of-life arrays' used capacity: counted in full, no reserve taken off it
const exemptOf = (a: FleetArray) => (counts(a) && a.eol ? a.cap_used : 0)
const fmtNum = (n: number) => (n >= 1000 ? n.toLocaleString() : String(n))
// Utilisation colour (thresholds: utils/capacity.ts) — pass the EFFECTIVE %.
const usedColor = (p: number) => capacityHex(p)
// hex -> rgba, for the treemap's faded-envelope / solid-fill "tank" treatment
function tint(hex: string, a: number): string {
  const n = parseInt(hex.slice(1), 16)
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`
}

// ---- squarified treemap (Bruls/Huizing/van Wijk) ----
type Cell = { node: DCNode; x: number; y: number; w: number; h: number }
type DCNode = { dc: string; csp: string; value: number; used: number; exempt: number; n: number }
function squarify(nodes: DCNode[], W: number, H: number): Cell[] {
  const list = nodes.slice().sort((a, b) => b.value - a.value)
  const total = list.reduce((s, n) => s + n.value, 0)
  if (!total || W <= 0 || H <= 0) return []
  const scale = (W * H) / total
  const items = list.map((n) => ({ node: n, area: n.value * scale }))
  const result: Cell[] = []
  let cx = 0, cy = 0, cw = W, ch = H
  let row: { node: DCNode; area: number }[] = []
  let i = 0
  const worst = (rw: typeof row, side: number) => {
    const s = rw.reduce((a, n) => a + n.area, 0)
    if (s <= 0) return Infinity
    const mx = Math.max(...rw.map((n) => n.area)), mn = Math.min(...rw.map((n) => n.area))
    const s2 = s * s, d2 = side * side
    return Math.max((d2 * mx) / s2, s2 / (d2 * mn))
  }
  const flush = (rw: typeof row) => {
    const s = rw.reduce((a, n) => a + n.area, 0)
    if (cw >= ch) {
      const colW = s / ch; let off = 0
      rw.forEach((n) => { const hh = (n.area / s) * ch; result.push({ node: n.node, x: cx, y: cy + off, w: colW, h: hh }); off += hh })
      cx += colW; cw -= colW
    } else {
      const rowH = s / cw; let off = 0
      rw.forEach((n) => { const ww = (n.area / s) * cw; result.push({ node: n.node, x: cx + off, y: cy, w: ww, h: rowH }); off += ww })
      cy += rowH; ch -= rowH
    }
  }
  while (i < items.length) {
    const side = Math.min(cw, ch)
    if (row.length === 0) { row.push(items[i++]); continue }
    if (worst(row.concat([items[i]]), side) <= worst(row, side)) row.push(items[i++])
    else { flush(row); row = [] }
  }
  if (row.length) flush(row)
  return result
}

type Tip = { html: string; x: number; y: number } | null

// Saved views: one click to the lists people ask for most.
type View = 'all' | 'capacity' | 'alerts' | 'stale' | 'eol'
const VIEWS: { key: View; label: string; title: string }[] = [
  { key: 'all', label: 'All arrays', title: 'Every enabled array' },
  { key: 'capacity', label: 'Capacity risk', title: `Effective utilisation at or above ${CAPACITY_CRIT_PCT}%` },
  { key: 'alerts', label: 'With alerts', title: 'Arrays with open alerts' },
  { key: 'stale', label: 'Not reporting', title: 'Stale or never collected: not counted in capacity totals' },
  { key: 'eol', label: 'End of life', title: EOL_HELP },
]

const pctOf = (a: FleetArray, reserve: number) =>
  a.effective_util_pct ?? (a.used_pct != null ? a.used_pct / (1 - reserve / 100) : null)

type Health = { status: StatusKey; label: string; reason?: string }
function healthOf(a: FleetArray, row?: ArrayTableRow): Health {
  if (a.status === 'never') return { status: 'neutral', label: 'Never collected', reason: 'No metrics received yet: check credentials and reachability in Settings' }
  if (a.status === 'stale') return { status: 'neutral', label: 'Stale', reason: `Last collected ${fmtDateTime(a.collected_at)}` }
  const h = (row?.health || '').toLowerCase()
  const reason = row?.health_reason || row?.array_status || undefined
  if (h === 'critical') return { status: 'critical', label: 'Critical', reason }
  if (h === 'warning') return { status: 'warning', label: 'Warning', reason }
  if (h === 'offline') return { status: 'neutral', label: 'Offline', reason }
  if (h === 'healthy') return { status: 'good', label: 'Healthy', reason }
  return { status: 'neutral', label: 'Unknown', reason }
}
const HEALTH_RANK: Record<StatusKey, number> = { critical: 0, warning: 1, neutral: 2, expired: 2, good: 3 }

const barColor = (p: number) => p >= CAPACITY_CRIT_PCT ? STATUS.critical.fill : p >= CAPACITY_WARN_PCT ? STATUS.warning.fill : ACCENT

/** Multi-select dimension filter: a button that opens a checklist with live counts. */
function FilterMenu({ label, keys, counts, set, onToggle, colors }: {
  label: string; keys: string[]; counts: Record<string, number>; set: Set<string>
  onToggle: (k: string) => void; colors?: Record<string, string>
}) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const close = (e: MouseEvent) => { if (!ref.current?.contains(e.target as Node)) setOpen(false) }
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false) }
    document.addEventListener('mousedown', close); document.addEventListener('keydown', esc)
    return () => { document.removeEventListener('mousedown', close); document.removeEventListener('keydown', esc) }
  }, [open])
  return (
    <div ref={ref} className="relative">
      <button onClick={() => setOpen((v) => !v)} aria-expanded={open}
        className={clsx('flex items-center gap-1.5 text-[13px] rounded-lg border px-3 py-1.5',
          set.size ? 'border-brand-600/50 bg-brand-600/10 text-brand-300' : 'border-gray-800 bg-gray-900 text-gray-300 hover:border-gray-700')}>
        {label}{set.size > 0 && <span className="tabular-nums text-[11px] bg-brand-600/30 rounded px-1">{set.size}</span>}
        <ChevronDown size={13} aria-hidden />
      </button>
      {open && (
        <div className="absolute z-30 mt-1 min-w-[200px] max-h-80 overflow-y-auto bg-[#1a1e27] border border-gray-700 rounded-lg shadow-2xl py-1">
          {keys.map((k) => {
            const n = counts[k] ?? 0, on = set.has(k), disabled = n === 0 && !on
            return (
              <label key={k} className={clsx('flex items-center gap-2 px-3 py-1.5 text-[13px]', disabled ? 'text-gray-600' : 'text-gray-200 hover:bg-gray-800 cursor-pointer')}>
                <input type="checkbox" checked={on} disabled={disabled} onChange={() => onToggle(k)} className="accent-[#338ced]" />
                {colors && <span className="w-2 h-2 rounded-sm" style={{ background: colors[k] }} />}
                <span className="flex-1">{k}</span>
                <span className="text-[11px] tabular-nums text-gray-500">{n}</span>
              </label>
            )
          })}
        </div>
      )}
    </div>
  )
}

/** Right-hand panel for the selected array. */
function ArrayDrawer({ a, row, reserve, onClose }: { a: FleetArray; row?: ArrayTableRow; reserve: number; onClose: () => void }) {
  const navigate = useNavigate()
  const { data: growth } = useQuery({
    queryKey: ['array-growth', a.name, 12],
    queryFn: () => arraysApi.arrayGrowth(a.name, 12),
    staleTime: 10 * 60_000,
    retry: false,
  })
  // Shared with the Replication page (one cached request); only these vendors replicate there.
  const replicates = ['oracle', 'pure', 'hpe'].includes(a.vendor.toLowerCase())
  const { data: repl } = useQuery({ queryKey: ['replication'], queryFn: replicationApi.list, staleTime: 5 * 60_000, retry: false, enabled: replicates })
  const rel = (repl?.items ?? []).filter((i) => [i.source, i.target].some((n) => n?.toLowerCase() === a.name.toLowerCase()))
  const relBad = rel.filter((i) => i.level !== 'healthy')
  // NAS tree quotas (NetApp / Dell Unity); shared with the NAS quotas page and the Overview.
  const nas = ['netapp', 'dell'].includes(a.vendor.toLowerCase()) && !(a.model ?? '').toLowerCase().includes('storagegrid')
  const { data: quotaSum } = useQuery({ queryKey: ['quota-summary'], queryFn: quotasApi.summary, staleTime: 5 * 60_000, retry: false, enabled: nas })
  const qsys = systemsFor(quotaSum, a.name)
  const qn = qsys.reduce((n, s) => n + s.quotas, 0)
  const qbad = qsys.reduce((n, s) => n + s.critical + s.warning, 0)
  const qcrit = qsys.reduce((n, s) => n + s.critical, 0)
  // StorageGRID admin nodes: the grid's tenants (shared with the Object storage page).
  const isGrid = (a.model ?? '').toLowerCase().includes('storagegrid')
  const { data: objs } = useQuery({ queryKey: ['object-storage'], queryFn: objectStorageApi.get, staleTime: 5 * 60_000, retry: false, enabled: isGrid })
  const grid = objs?.grids.find((g) => g.monitored_as?.toLowerCase() === a.name.toLowerCase())
  const gridTenants = grid ? objs!.tenants.filter((t) => t.grid_key === grid.key) : []
  // SAN fabric alerts on ports or switches this array (or its hosts) is logged in behind (shared with the SAN fabric page).
  const { data: san } = useQuery({ queryKey: ['san-alerts'], queryFn: sanApi.alerts, staleTime: 5 * 60_000, retry: false })
  const sanA = (san?.items ?? []).filter((x) => x.arrays.some((n) => n.toLowerCase() === a.name.toLowerCase()))
  const sanCrit = sanA.filter((x) => x.level === 'critical').length
  // Network reach from the inventory platform's runners + storage-sheet drift (shared with Inventory health).
  const { data: inv } = useQuery({ queryKey: ['inventory'], queryFn: inventoryApi.all, staleTime: 5 * 60_000, retry: false })
  const ri = inv?.items.find((i) => i.array_name.toLowerCase() === a.name.toLowerCase())
  // Who depends on the array (CMDB servers behind its hosts); the dialog's Apps & owners tab has the detail.
  const { data: deps } = useQuery({
    queryKey: ['hosts', 'cmdb-summary', a.name, ''],
    queryFn: () => hostsApi.cmdbSummary({ array_name: a.name }),
    staleTime: 5 * 60_000, retry: false, enabled: a.hosts > 0,
  })
  // Host paths (Pure / Hitachi) and Hitachi pool subscription; shared with the Host paths page summary.
  const pathVendor = ['pure', 'hitachi'].includes(a.vendor.toLowerCase())
  const { data: pathSum } = useQuery({ queryKey: ['paths-summary'], queryFn: pathsApi.summary, staleTime: 5 * 60_000, retry: false, enabled: pathVendor })
  const pa = pathsFor(pathSum, a.name)
  const pools = (pathSum?.pools ?? []).filter((p) => p.array_name.toLowerCase() === a.name.toLowerCase())
  // Snapshot coverage of the array's volumes (shared with the Snapshot coverage page summary).
  const { data: prot } = useQuery({ queryKey: ['protection-summary'], queryFn: protectionApi.summary, staleTime: 5 * 60_000, retry: false })
  const pr = protectionFor(prot, a.name)
  const h = healthOf(a, row)
  const pct = pctOf(a, reserve)
  const eff = a.cap_effective ?? a.cap_total * (1 - reserve / 100)
  const trend = (growth?.trend ?? []).map((p) => p.used_tb)
  const ytd = growth?.ytd
  const facts: [string, React.ReactNode][] = [
    ['Usable (vendor)', fmtCap(a.cap_total)],
    [a.eol ? 'Counted in totals' : `Effective usable (−${reserve}%)`, a.eol ? `${fmtCap(eff)} (used only)` : fmtCap(eff)],
    ['Used', `${fmtCap(a.cap_used)} · ${(a.used_pct ?? 0).toFixed(0)}% of usable`],
    ['Data reduction', a.dr != null ? `${a.dr.toFixed(2)} : 1` : '—'],
    ['Hosts · volumes', `${fmtNum(a.hosts)} · ${fmtNum(a.vols)}`],
    ['Open alerts', a.alerts ? <span className="text-[#f06a6b] font-medium">{a.alerts}</span> : '0'],
    ...(deps?.available && deps.matched ? [['Apps & owners', (
      <button onClick={() => openArray(a.name, 'apps')} className="hover:text-brand-400 text-right">
        {fmtNum(deps.apps_total ?? 0)} app{deps.apps_total === 1 ? '' : 's'}
        {deps.sox_servers ? <span style={{ color: '#fbb315' }}> · {deps.sox_servers} SOX server{deps.sox_servers === 1 ? '' : 's'}</span> : ''}
      </button>)] as [string, React.ReactNode]] : []),
    ...(pathVendor && pathSum?.available ? [['Host paths', (
      <button onClick={() => navigate(`/paths?array=${encodeURIComponent(a.name)}${pa && !pa.critical && !pa.warning && pa.not_connected ? '&view=not_connected' : ''}`)}
              className="hover:text-brand-400 text-right"
              style={pa?.critical ? { color: '#f06a6b' } : pa?.warning ? { color: '#fbb315' } : undefined}>
        {!pa ? 'All redundant'
          : [pa.critical && `${pa.critical} one path`, pa.warning && `${pa.warning} degraded`, pa.not_connected && `${pa.not_connected} no path`].filter(Boolean).join(' · ')}
      </button>)] as [string, React.ReactNode]] : []),
    ...pools.map((p) => [pools.length > 1 ? `Pool ${p.pool_id} subscribed` : 'Pool subscribed', (
      <button onClick={() => navigate('/paths')} className="hover:text-brand-400 text-right"
              title={`${p.label ?? `Pool ${p.pool_id}`}: provisioned capacity is ${(p.subscription_pct ?? 0).toFixed(0)}% of logical capacity${p.physical_subscription_pct != null ? `, ${p.physical_subscription_pct.toFixed(0)}% of physical` : ''}`}
              style={p.level === 'critical' ? { color: '#f06a6b' } : p.level === 'warning' ? { color: '#fbb315' } : undefined}>
        {(p.subscription_pct ?? 0).toFixed(0)}% of logical
      </button>)] as [string, React.ReactNode]),
    ...(replicates && repl ? [['Replication', rel.length === 0 ? 'None reported' : (
      <button onClick={() => navigate(`/replication?array=${encodeURIComponent(a.name)}`)} className="hover:text-brand-400"
              style={relBad.length ? { color: relBad.some((i) => i.level === 'critical') ? '#f06a6b' : '#fbb315' } : undefined}>
        {rel.length} relationship{rel.length === 1 ? '' : 's'}{relBad.length ? ` · ${relBad.length} need${relBad.length === 1 ? 's' : ''} attention` : ' · in sync'}
      </button>)] as [string, React.ReactNode]] : []),
    ...(qsys.length ? [['Tree quotas', (
      <button onClick={() => navigate(`/quotas?system=${encodeURIComponent(qsys[0].name)}${qbad ? '' : '&level=limited'}`)} className="hover:text-brand-400"
              style={qbad ? { color: qcrit ? '#f06a6b' : '#fbb315' } : undefined}>
        {qn.toLocaleString()} quota{qn === 1 ? '' : 's'}{qbad ? ` · ${qbad} near or at the limit` : ' · all within limits'}
      </button>)] as [string, React.ReactNode]] : []),
    ...(grid ? [['Tenants', (
      <button onClick={() => navigate(`/object-storage?grid=${encodeURIComponent(grid.key.split(':').pop() ?? '')}`)} className="hover:text-brand-400">
        {gridTenants.length} tenant{gridTenants.length === 1 ? '' : 's'} · {grid.buckets ?? 0} bucket{grid.buckets === 1 ? '' : 's'}
        {grid.full_date ? ` · full by ${new Date(grid.full_date).toLocaleDateString([], { month: 'short', year: 'numeric', timeZone: 'UTC' })}` : ''}
      </button>)] as [string, React.ReactNode]] : []),
    ...(pr ? [['Snapshots', (
      <button onClick={() => navigate(`/snapshots?array=${encodeURIComponent(pr.array_name)}${pr.critical || pr.warning ? '' : '&view=all'}`)}
              className="hover:text-brand-400 text-right"
              style={pr.critical ? { color: '#f06a6b' } : pr.warning ? { color: '#fbb315' } : undefined}>
        {(pr.coverage_pct ?? 0).toFixed(0)}% of {pr.total.toLocaleString()} covered
        {pr.critical ? ` · ${pr.critical} schedule${pr.critical === 1 ? '' : 's'} stopped` : ''}{pr.warning ? ` · ${pr.warning} unprotected` : ''}
      </button>)] as [string, React.ReactNode]] : []),
    ...(sanA.length ? [['SAN fabric', (
      <button onClick={() => navigate(`/san?view=all&q=${encodeURIComponent(a.name)}`)} className="hover:text-brand-400 text-right"
              style={{ color: sanCrit ? '#f06a6b' : '#fbb315' }} title={sanA.slice(0, 3).map((x) => `${x.title} (${x.switch}${x.port ? ' ' + x.port : ''})`).join('; ')}>
        {sanA.length} fabric alert{sanA.length === 1 ? '' : 's'}{sanCrit ? ` · ${sanCrit} critical` : ''}
      </button>)] as [string, React.ReactNode]] : []),
    ...(ri && ri.verdict !== 'unprobed' ? [['Network reach', (
      <button onClick={() => navigate(`/inventory?view=all&q=${encodeURIComponent(a.name)}`)} className="hover:text-brand-400 text-right"
              style={ri.reach_level === 'critical' ? { color: '#f06a6b' } : undefined} title={ri.reason}>
        {ri.verdict === 'none' ? 'Unreachable from every runner' : ri.wrong_zone ? `Wrong zone: only ${ri.probes.filter((p) => p.reachable).map((p) => zoneLabel(p.zone)).join(', ')} reaches it`
          : ri.verdict === 'all' ? `From ${ri.probes.map((p) => zoneLabel(p.zone)).join(' and ')}` : `From ${ri.probes.filter((p) => p.reachable).map((p) => zoneLabel(p.zone)).join(', ')} only`}
        {ri.drift_open ? <span style={{ color: '#fbb315' }}> · {ri.drift_open} sheet difference{ri.drift_open === 1 ? '' : 's'}</span> : ''}
      </button>)] as [string, React.ReactNode]] : []),
    ['Lifecycle', a.eol ? `${EOL_LABELS[a.eol] ?? 'End of life'}${a.eosl_date ? ` · EOSL ${a.eosl_date}` : ''}` : a.eosl_date ? `Active · EOSL ${a.eosl_date}` : 'Active'],
    ['Last collected', a.collected_at
      ? <span title={fmtDateTime(a.collected_at)}>{fmtDateTime(a.collected_at, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}</span>
      : '—'],
  ]
  return (
    <aside aria-label={`Array ${a.name}`}
      className="bg-gray-900 border border-gray-800 rounded-xl p-4 flex flex-col gap-4 lg:sticky lg:top-0 lg:max-h-[calc(100vh-7rem)] overflow-y-auto">
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <h2 className="font-mono text-lg font-semibold text-gray-100 break-all">{a.name}</h2>
          <p className="text-xs text-gray-400 mt-0.5">
            {vendorName(a.vendor)} {a.model ?? ''} · {a.tech}{a.category ? ` · ${a.category}` : ''}
          </p>
          <p className="text-xs text-gray-500 mt-0.5 flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-sm" style={{ background: CSP_COLOR[a.csp] }} />{a.csp} · {a.dc}
          </p>
        </div>
        <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-200 p-1"><X size={16} /></button>
      </div>

      <div className="flex items-start gap-2 text-[13px]">
        <StatusIcon status={h.status} size={15} className="mt-0.5" />
        <span><span className="font-medium" style={{ color: STATUS[h.status].color }}>{h.label}</span>
          {h.reason && <span className="block text-xs text-gray-500 break-words">{h.reason}</span>}</span>
      </div>

      <div className="flex flex-col gap-2">
        <div className="flex items-baseline justify-between">
          <span className="text-xs text-gray-400">Effective used</span>
          <span className="text-2xl font-semibold tabular-nums text-gray-100">{pct != null ? `${pct.toFixed(0)}%` : '—'}</span>
        </div>
        {pct != null && <Meter pct={pct} scale={Math.max(120, pct)} tick={CAPACITY_CRIT_PCT} color={barColor(pct)} height={8}
          label={`${pct.toFixed(0)}% of effective usable`} />}
        <span className="text-xs text-gray-500 tabular-nums">{fmtCap(a.cap_used)} of {fmtCap(eff)} effective · tick = {CAPACITY_CRIT_PCT}%</span>
      </div>

      {trend.length > 1 && (
        <div className="flex flex-col gap-1">
          <span className="text-xs text-gray-400">Used, last 12 months <span className="text-gray-500">(from zero)</span></span>
          <Spark zero values={trend} label={`Used capacity over 12 months, from ${trend[0].toFixed(0)} to ${trend[trend.length - 1].toFixed(0)} TiB`} />
          {ytd && (
            <span className="text-xs text-gray-500 tabular-nums">
               Since {fmtDay(ytd.start_date)}: {ytd.growth_tb >= 0 ? '+' : '−'}{formatBytes(Math.abs(ytd.growth_tb) * 1024 ** 4)}
              {ytd.growth_pct != null ? ` (${ytd.growth_pct >= 0 ? '+' : ''}${ytd.growth_pct.toFixed(1)}%)` : ''}
            </span>
          )}
        </div>
      )}

      <dl className="text-[13px] divide-y divide-gray-800 border-t border-gray-800">
        {facts.map(([k, v]) => (
          <div key={k} className="flex justify-between gap-3 py-1.5">
            <dt className="text-gray-500">{k}</dt><dd className="text-gray-200 text-right tabular-nums">{v}</dd>
          </div>
        ))}
      </dl>

      <div className="grid grid-cols-2 gap-2">
        <button onClick={() => openArray(a.name)} className="flex items-center justify-center gap-1.5 rounded-lg border border-gray-800 hover:border-gray-700 bg-[#181c24] py-2 text-[13px] text-gray-200"><Info size={13} aria-hidden />Details</button>
        <button onClick={() => openArray(a.name, 'hardware')} className="flex items-center justify-center gap-1.5 rounded-lg border border-gray-800 hover:border-gray-700 bg-[#181c24] py-2 text-[13px] text-gray-200"><Cpu size={13} aria-hidden />Hardware</button>
        <button onClick={() => openArray(a.name, 'volumes')} className="flex items-center justify-center gap-1.5 rounded-lg border border-gray-800 hover:border-gray-700 bg-[#181c24] py-2 text-[13px] text-gray-200"><Layers size={13} aria-hidden />Volumes</button>
        <button onClick={() => navigate(`/alerts?array=${encodeURIComponent(a.name)}`)} className="flex items-center justify-center gap-1.5 rounded-lg border border-gray-800 hover:border-gray-700 bg-[#181c24] py-2 text-[13px] text-gray-200"><Bell size={13} aria-hidden />Alerts</button>
      </div>
    </aside>
  )
}

type SortKey = 'name' | 'dc' | 'health' | 'util' | 'cap_total' | 'alerts' | 'collected_at'

/** True while the window is at least `px` wide (follows resizes). */
function useMinWidth(px: number): boolean {
  const q = `(min-width: ${px}px)`
  return useSyncExternalStore(
    (cb) => { const m = window.matchMedia(q); m.addEventListener('change', cb); return () => m.removeEventListener('change', cb) },
    () => window.matchMedia(q).matches,
  )
}

export default function Fleet() {
  const [params, setParams] = useSearchParams()
  const { data, isLoading, isError } = useQuery({
    queryKey: ['fleet-overview'],
    queryFn: () => arraysApi.fleetOverview(),
    refetchInterval: 60_000,
  })
  // Health category per array (the same rows the Overview uses).
  const { data: tableRows } = useQuery({ queryKey: ['arrays-table'], queryFn: () => arraysApi.table() })
  const rowByName = useMemo(() => new Map((tableRows ?? []).map((r) => [r.array_name.toLowerCase(), r])), [tableRows])

  const all: FleetArray[] = data?.arrays ?? []
  // Utilisation is measured against effective usable (usable less the reserve).
  const policy = useCapacityPolicy()
  const reserve = data?.capacity_reserve_pct ?? policy.capacity_reserve_pct
  const effPct = (used: number, cap: number, exempt = 0) => effectiveUtilPct(used, cap, reserve, exempt) ?? 0

  const initialView = params.get('view') as View | null
  const [view, setViewState] = useState<View>(VIEWS.some((v) => v.key === initialView) ? initialView! : 'all')
  const [csp, setCsp] = useState<Set<string>>(new Set())
  const [dc, setDc] = useState<Set<string>>(new Set())
  const [vendor, setVendor] = useState<Set<string>>(new Set())
  const [tech, setTech] = useState<Set<string>>(new Set())
  const [sortKey, setSortKey] = useState<SortKey>(initialView === 'capacity' ? 'util' : 'cap_total')
  const [sortDir, setSortDir] = useState(-1)
  const [search, setSearch] = useState('')
  const [tip, setTip] = useState<Tip>(null)
  const selectedName = params.get('array')

  const setParam = (k: string, v: string | null) => {
    const n = new URLSearchParams(params)
    if (v) n.set(k, v); else n.delete(k)
    setParams(n, { replace: true })
  }
  const setView = (v: View) => {
    setViewState(v)
    setParam('view', v === 'all' ? null : v)
    if (v === 'capacity') { setSortKey('util'); setSortDir(-1) }
  }
  const select = (name: string | null) => setParam('array', name)

  const toggle = (s: Set<string>, setter: (v: Set<string>) => void, v: string) => {
    const n = new Set(s); n.has(v) ? n.delete(v) : n.add(v); setter(n)
  }
  const clearAll = () => { setCsp(new Set()); setDc(new Set()); setVendor(new Set()); setTech(new Set()); setView('all'); setSearch('') }

  const inView = useCallback((a: FleetArray) => {
    switch (view) {
      case 'capacity': return counts(a) && (pctOf(a, reserve) ?? 0) >= CAPACITY_CRIT_PCT
      case 'alerts': return a.alerts > 0
      case 'stale': return !counts(a)
      case 'eol': return !!a.eol
      default: return true
    }
  }, [view, reserve])

  const filtered = useMemo(() => all.filter((a) => {
    if (csp.size && !csp.has(a.csp)) return false
    if (dc.size && !dc.has(a.dc)) return false
    if (vendor.size && !vendor.has(a.vendor)) return false
    if (tech.size && !tech.has(a.tech)) return false
    return inView(a)
  }), [all, csp, dc, vendor, tech, inView])

  // KPIs
  const k = useMemo(() => {
    const cap = filtered.reduce((s, a) => s + capOf(a), 0)
    const used = filtered.reduce((s, a) => s + usedOf(a), 0)
    // effective usable per array from the API (EOL: = used, no reserve)
    const eff = filtered.reduce((s, a) => s + (counts(a) ? (a.cap_effective ?? a.cap_total * (1 - reserve / 100)) : 0), 0)
    // Data reduction weighted by used capacity (= total logical / total physical),
    // over reporting arrays that report a ratio — not a plain mean of ratios.
    const drRows = filtered.filter((a) => counts(a) && a.dr != null && a.dr > 0 && a.cap_used > 0)
    const drW = drRows.reduce((s, a) => s + a.cap_used, 0)
    return {
      arrays: filtered.length,
      reporting: filtered.filter(counts).length,
      cap, used, eff, usedPct: cap ? (used / cap) * 100 : 0, effPct: eff > 0 ? (used / eff) * 100 : 0,
      dr: drW ? drRows.reduce((s, a) => s + (a.dr as number) * a.cap_used, 0) / drW : 0, drN: drRows.length,
      hosts: filtered.reduce((s, a) => s + a.hosts, 0),
      vols: filtered.reduce((s, a) => s + a.vols, 0),
      alerts: filtered.reduce((s, a) => s + a.alerts, 0),
    }
  }, [filtered, reserve])

  // treemap width (responsive) — callback ref so the observer attaches the moment
  // the node mounts. (A plain effect ran once during the loading return, before
  // this div existed, so it never measured and the width stuck at the default.)
  const [treeW, setTreeW] = useState(0)
  const roRef = useRef<ResizeObserver | null>(null)
  const treeRef = useCallback((node: HTMLDivElement | null) => {
    roRef.current?.disconnect()
    if (node) {
      setTreeW(node.clientWidth)
      roRef.current = new ResizeObserver((e) => setTreeW(e[0].contentRect.width))
      roRef.current.observe(node)
    }
  }, [])
  const treeH = 300
  const cells = useMemo(() => {
    const byDC: Record<string, DCNode> = {}
    for (const a of filtered) {
      const n = (byDC[a.dc] ??= { dc: a.dc, csp: a.csp, value: 0, used: 0, exempt: 0, n: 0 })
      n.value += capOf(a); n.used += usedOf(a); n.exempt += exemptOf(a); n.n++
    }
    return squarify(Object.values(byDC).filter((n) => n.value > 0), treeW, treeH)
  }, [filtered, treeW])

  // Smart-filter availability: an option's count reflects the arrays that pass every
  // OTHER filter (its own dimension isn't self-restricted), so impossible combinations
  // (e.g. Azure + AWS-EUS1) show 0 and are disabled.
  const otherPass = (a: FleetArray, except: string) => {
    if (except !== 'csp' && csp.size && !csp.has(a.csp)) return false
    if (except !== 'dc' && dc.size && !dc.has(a.dc)) return false
    if (except !== 'vendor' && vendor.size && !vendor.has(a.vendor)) return false
    if (except !== 'tech' && tech.size && !tech.has(a.tech)) return false
    return inView(a)
  }
  const ctxCounts = (dim: keyof FleetArray) => {
    const m: Record<string, number> = {}
    for (const a of all) { if (!otherPass(a, dim as string)) continue; const v = String(a[dim]); m[v] = (m[v] ?? 0) + 1 }
    return m
  }
  const universeOf = (dim: keyof FleetArray, order?: string[]) => {
    const keys = [...new Set(all.map((a) => String(a[dim])))]
    return order ? order.filter((x) => keys.includes(x)) : keys.sort()
  }
  const viewCount = (v: View) => {
    return all.filter((a) => {
      if (csp.size && !csp.has(a.csp)) return false
      if (dc.size && !dc.has(a.dc)) return false
      if (vendor.size && !vendor.has(a.vendor)) return false
      if (tech.size && !tech.has(a.tech)) return false
      switch (v) {
        case 'capacity': return counts(a) && (pctOf(a, reserve) ?? 0) >= CAPACITY_CRIT_PCT
        case 'alerts': return a.alerts > 0
        case 'stale': return !counts(a)
        case 'eol': return !!a.eol
        default: return true
      }
    }).length
  }

  const table = useMemo(() => {
    let f = filtered
    if (search) { const q = search.toLowerCase(); f = f.filter((a) => (a.name + ' ' + (a.model || '') + ' ' + a.dc).toLowerCase().includes(q)) }
    const val = (a: FleetArray): number | string => {
      switch (sortKey) {
        case 'name': return a.name.toLowerCase()
        case 'dc': return `${a.csp} ${a.dc}`
        case 'health': return HEALTH_RANK[healthOf(a, rowByName.get(a.name.toLowerCase())).status]
        case 'util': return pctOf(a, reserve) ?? -1
        case 'collected_at': return a.collected_at ?? ''
        default: return (a[sortKey] as number) ?? -1
      }
    }
    return f.slice().sort((a, b) => {
      const x = val(a), y = val(b)
      return (typeof x === 'string' ? x.localeCompare(String(y)) : x - (y as number)) * sortDir
    })
  }, [filtered, search, sortKey, sortDir, reserve, rowByName])
  const setSort = (key: SortKey) => {
    if (sortKey === key) setSortDir((d) => -d)
    else { setSortKey(key); setSortDir(['name', 'dc', 'health'].includes(key) ? 1 : -1) }
  }

  const selected = selectedName ? all.find((a) => a.name.toLowerCase() === selectedName.toLowerCase()) ?? null : null
  // Narrower than 1600 px with the panel open: Usable and Seen move into the panel so the table never scrolls.
  const wide = useMinWidth(1600)
  const compact = !!selected && !wide
  const chips: { label: string; clear: () => void }[] = [
    ...[...csp].map((v) => ({ label: `Cloud: ${v}`, clear: () => toggle(csp, setCsp, v) })),
    ...[...dc].map((v) => ({ label: `DC: ${v}`, clear: () => toggle(dc, setDc, v) })),
    ...[...vendor].map((v) => ({ label: `Vendor: ${vendorName(v)}`, clear: () => toggle(vendor, setVendor, v) })),
    ...[...tech].map((v) => ({ label: `Tech: ${v}`, clear: () => toggle(tech, setTech, v) })),
  ]

  if (isLoading) return <div className="text-gray-500 text-sm p-4">Loading fleet…</div>
  if (isError) return <div className="text-[#f06a6b] text-sm p-4" role="alert">Failed to load fleet data.</div>

  const kpis: { l: string; v: string; s: string; bar?: number }[] = [
    { l: 'Arrays', v: fmtNum(k.arrays), s: k.reporting !== k.arrays ? `${k.reporting} reporting · of ${all.length}` : `of ${all.length} total` },
    { l: 'Usable', v: fmtCap(k.cap), s: `${fmtCap(k.eff)} effective (−${reserve}%)` },
    { l: 'Used', v: fmtCap(k.used), s: `${k.effPct.toFixed(0)}% of effective · ${k.usedPct.toFixed(0)}% of usable`, bar: k.effPct },
    { l: 'Data reduction', v: k.drN ? `${k.dr.toFixed(2)} : 1` : '—', s: `weighted by used · ${k.drN} arrays` },
    { l: 'Hosts · volumes', v: fmtNum(k.hosts), s: `${fmtNum(k.vols)} volumes` },
    { l: 'Open alerts', v: fmtNum(k.alerts), s: `on ${filtered.filter((a) => a.alerts > 0).length} arrays` },
  ]

  const BarChart = ({ dim, colored }: { dim: keyof FleetArray; colored?: boolean }) => {
    const m: Record<string, { k: string; cap: number; used: number; exempt: number; n: number }> = {}
    for (const a of filtered) {
      const key = String(a[dim]); const g = (m[key] ??= { k: key, cap: 0, used: 0, exempt: 0, n: 0 })
      g.cap += capOf(a); g.used += usedOf(a); g.exempt += exemptOf(a); g.n++
    }
    const rows = Object.values(m).sort((a, b) => b.cap - a.cap)
    const max = Math.max(...rows.map((r) => r.cap), 1)
    const selSet = dim === 'csp' ? csp : dim === 'vendor' ? vendor : tech
    const setter = dim === 'csp' ? setCsp : dim === 'vendor' ? setVendor : setTech
    return (
      <div className="flex flex-col gap-2.5 mt-1">
        {rows.map((r) => {
          const col = colored ? CSP_COLOR[r.k] : ACCENT
          const pct = effPct(r.used, r.cap, r.exempt)
          const sel = selSet.has(r.k), dim2 = selSet.size > 0 && !sel
          return (
            <button key={r.k} className={`text-left ${dim2 ? 'opacity-40' : ''}`} onClick={() => toggle(selSet, setter, r.k)}
              onMouseMove={(e) => setTip({ x: e.clientX, y: e.clientY, html: `<b>${r.k}</b><br/>Usable ${fmtCap(r.cap)} (effective ${fmtCap(r.cap * (1 - reserve / 100))})<br/>Used ${fmtCap(r.used)} (${pct.toFixed(0)}% of effective)<br/>${r.n} arrays` })}
              onMouseLeave={() => setTip(null)}>
              <div className="flex justify-between text-xs mb-1">
                <span className={`flex items-center gap-1.5 ${sel ? 'text-white font-semibold' : 'text-gray-300'}`}>
                  {colored && <span className="w-2 h-2 rounded-sm" style={{ background: col }} />}{dim === 'vendor' ? vendorName(r.k) : r.k}
                </span>
                <span className="text-gray-500 tabular-nums">{fmtCap(r.cap)} · {pct.toFixed(0)}%</span>
              </div>
              <div className="h-2.5 rounded-full bg-[#232a35] relative overflow-hidden">
                <span className="absolute inset-y-0 left-0 rounded-full opacity-30" style={{ width: `${(r.cap / max) * 100}%`, background: col }} />
                <span className="absolute inset-y-0 left-0 rounded-full" style={{ width: `${(r.used / max) * 100}%`, background: col }} />
              </div>
            </button>
          )
        })}
      </div>
    )
  }

  const th = (key: SortKey, label: string, cls = '', right = false) => (
    <th scope="col" onClick={() => setSort(key)}
      aria-sort={sortKey === key ? (sortDir > 0 ? 'ascending' : 'descending') : undefined}
      className={clsx('pb-2 pt-1 px-3 text-[11px] font-medium uppercase tracking-[.04em] text-gray-500 cursor-pointer select-none hover:text-gray-300 whitespace-nowrap', right ? 'text-right' : 'text-left', cls)}>
      <span className={clsx('inline-flex items-center gap-1', right && 'flex-row-reverse')}>
        {label}{sortKey === key && (sortDir < 0 ? <ChevronDown size={12} /> : <ChevronUp size={12} />)}
      </span>
    </th>
  )

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Fleet</h1>
          <span className="text-[13px] text-gray-400">
            {filtered.length === all.length ? `${all.length} arrays` : `${filtered.length} of ${all.length} arrays`} · click a row for details
          </span>
        </div>
        <div role="group" aria-label="Saved views" className="flex flex-wrap bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {VIEWS.map((v) => (
            <button key={v.key} aria-pressed={view === v.key} title={v.title} onClick={() => setView(v.key)}
              className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', view === v.key ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
              {v.label}{v.key !== 'all' && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">{viewCount(v.key)}</span>}
            </button>
          ))}
        </div>
      </header>

      {/* Filters: one row */}
      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[220px]">
          <Search size={14} aria-hidden />
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search array, model or DC"
            aria-label="Search arrays" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
        </label>
        <FilterMenu label="Cloud" keys={universeOf('csp', [...CSPS])} counts={ctxCounts('csp')} set={csp} onToggle={(v) => toggle(csp, setCsp, v)} colors={CSP_COLOR} />
        <FilterMenu label="Data centre" keys={universeOf('dc')} counts={ctxCounts('dc')} set={dc} onToggle={(v) => toggle(dc, setDc, v)} />
        <FilterMenu label="Vendor" keys={universeOf('vendor')} counts={ctxCounts('vendor')} set={vendor} onToggle={(v) => toggle(vendor, setVendor, v)} />
        <FilterMenu label="Technology" keys={universeOf('tech', TECH_ORDER)} counts={ctxCounts('tech')} set={tech} onToggle={(v) => toggle(tech, setTech, v)} />
        {chips.map((c) => (
          <span key={c.label} className="inline-flex items-center gap-1 text-xs text-brand-300 bg-brand-600/10 border border-brand-600/30 rounded-full pl-2.5 pr-1 py-0.5">
            {c.label}<button onClick={c.clear} aria-label={`Remove ${c.label}`} className="hover:text-white p-0.5"><X size={11} /></button>
          </span>
        ))}
        {(chips.length > 0 || view !== 'all' || search) && (
          <button onClick={clearAll} className="text-xs text-brand-400 hover:text-brand-300 px-1">Clear all</button>
        )}
      </div>

      {/* KPIs for what is filtered */}
      <section aria-label="Totals for the filtered arrays" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))' }}>
        {kpis.map((t) => (
          <div key={t.l} className="bg-gray-900 border border-gray-800 rounded-xl px-4 py-3 flex flex-col gap-1 min-w-0">
            <span className="text-xs text-gray-400">{t.l}</span>
            <span className="text-xl font-semibold tabular-nums text-gray-100 whitespace-nowrap">{t.v}</span>
            <span className="text-[11.5px] text-gray-500 truncate" title={t.s}>{t.s}</span>
            {t.bar != null && <Meter pct={t.bar} scale={Math.max(100, t.bar)} color={barColor(t.bar)} height={4} />}
          </div>
        ))}
      </section>

      {/* Table + detail panel */}
      <div className={clsx('grid gap-4 items-start', selected ? 'lg:grid-cols-[minmax(0,1fr)_340px]' : 'grid-cols-1')}>
        <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
          <div className="overflow-x-auto">
            {/* compact: Usable and Seen are in the panel instead. */}
            <table className={clsx('w-full table-fixed text-[13px]', compact ? 'min-w-[540px]' : 'min-w-[720px]')}>
              <thead>
                <tr className="border-b border-gray-800">
                  {th('name', 'Array', compact ? 'w-[31%]' : 'w-[27%]')}
                  {th('dc', 'Location', compact ? 'w-[17%]' : 'w-[13%]')}
                  {th('health', 'Health', compact ? 'w-[18%]' : 'w-[14%]')}
                  {th('util', 'Effective used', compact ? 'w-[24%]' : 'w-[20%]')}
                  {!compact && th('cap_total', 'Usable', 'w-[10%]', true)}
                  {th('alerts', 'Alerts', compact ? 'w-[10%]' : 'w-[7%]', true)}
                  {!compact && th('collected_at', 'Seen', 'w-[9%]', true)}
                </tr>
              </thead>
              <tbody>
                {table.length === 0 && (
                  <tr><td colSpan={compact ? 5 : 7} className="text-center text-gray-400 py-8">No arrays match these filters.</td></tr>
                )}
                {table.map((a) => {
                  const pct = pctOf(a, reserve)
                  const h = healthOf(a, rowByName.get(a.name.toLowerCase()))
                  const isSel = selected?.name === a.name
                  return (
                    <tr key={a.name} onClick={() => select(isSel ? null : a.name)} aria-selected={isSel}
                      className={clsx('border-b border-[#1f242d] last:border-0 cursor-pointer',
                        isSel ? 'bg-[#1d2633] shadow-[inset_2px_0_0_#338ced]' : 'hover:bg-gray-800/40', !counts(a) && 'opacity-60')}>
                      <td className="px-3 py-2">
                        <span className="flex items-center gap-1.5 min-w-0">
                          <span className="font-mono font-medium text-gray-100 truncate" title={a.name}>{a.name}</span>
                          {a.eol && <span className="shrink-0 text-[10px] px-1.5 py-px rounded border border-gray-700 text-gray-400" title={EOL_HELP}>EOL</span>}
                        </span>
                        <span className="block text-[11.5px] text-gray-500 truncate">{vendorName(a.vendor)} {a.model ?? ''}</span>
                      </td>
                      <td className="px-3 py-2">
                        <span className="flex items-center gap-1.5 text-gray-300 whitespace-nowrap">
                          <span className="w-2 h-2 rounded-sm shrink-0" style={{ background: CSP_COLOR[a.csp] }} aria-hidden />{a.dc}
                        </span>
                        <span className="block text-[11.5px] text-gray-500">{a.csp}</span>
                      </td>
                      <td className="px-3 py-2" title={h.reason}>
                        <span className="inline-flex items-center gap-1.5 whitespace-nowrap">
                          <StatusIcon status={h.status} /><span className="text-gray-200">{h.label}</span>
                        </span>
                      </td>
                      <td className="px-3 py-2" title={a.used_pct != null ? `${a.used_pct.toFixed(1)}% of vendor usable` : undefined}>
                        {pct != null && a.cap_total > 0 ? (
                          <span className="flex items-center gap-2">
                            <span className="flex-1 min-w-0"><Meter pct={pct} scale={Math.max(120, pct)} tick={CAPACITY_CRIT_PCT} color={barColor(pct)} /></span>
                            <span className="w-11 text-right tabular-nums text-gray-100">{pct.toFixed(0)}%</span>
                          </span>
                        ) : <span className="text-gray-600">—</span>}
                      </td>
                      {!compact && <td className="px-3 py-2 text-right tabular-nums text-gray-300 whitespace-nowrap">{fmtCap(a.cap_total)}</td>}
                      <td className={clsx('px-3 py-2 text-right tabular-nums', a.alerts ? 'text-[#f06a6b] font-medium' : 'text-gray-600')}>{a.alerts}</td>
                      {!compact && (
                        <td className="px-3 py-2 text-right text-gray-400 whitespace-nowrap" title={fmtDateTime(a.collected_at)}>
                          {a.collected_at ? ago(a.collected_at).replace(' ago', '') : '—'}
                        </td>
                      )}
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        </div>
        {selected && <ArrayDrawer a={selected} row={rowByName.get(selected.name.toLowerCase())} reserve={reserve} onClose={() => select(null)} />}
      </div>

      {/* Capacity landscape: treemap + breakdowns; clicking filters the table */}
      <section aria-labelledby="land-h" className="bg-gray-900 border border-gray-800 rounded-xl px-[18px] py-4 flex flex-col gap-3">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2 id="land-h" className="panel-title">Capacity landscape</h2>
          <span className="flex flex-wrap gap-3 text-xs text-gray-400">
            {CSPS.map((c) => (
              <span key={c} className="flex items-center gap-1.5"><span className="w-2.5 h-2.5 rounded-sm" style={{ background: CSP_COLOR[c] }} />{c}</span>
            ))}
            <span className="text-gray-500">tile = usable · fill = used · click to filter</span>
          </span>
        </div>
        <div ref={treeRef} className="relative w-full" style={{ height: treeH }}>
          {cells.length === 0 && <div className="text-gray-500 text-sm p-4">No arrays match the current filters.</div>}
          {cells.map((c) => {
            const n = c.node, pct = n.value ? (n.used / n.value) * 100 : 0
            const bigLabel = c.w > 58 && c.h > 34
            const nameOnly = !bigLabel && c.w > 26 && c.h > 16
            const sel = dc.has(n.dc)
            return (
              <div key={n.dc} onClick={() => toggle(dc, setDc, n.dc)}
                onMouseMove={(e) => setTip({ x: e.clientX, y: e.clientY, html: `<b>${n.dc}</b> (${n.csp})<br/>Usable ${fmtCap(n.value)}<br/>Used ${fmtCap(n.used)} (${pct.toFixed(0)}% of usable, ${effPct(n.used, n.value, n.exempt).toFixed(0)}% of effective)<br/>${n.n} arrays` })}
                onMouseLeave={() => setTip(null)}
                className="absolute rounded-md overflow-hidden cursor-pointer border-2 hover:brightness-110"
                style={{ left: c.x, top: c.y, width: Math.max(0, c.w), height: Math.max(0, c.h),
                  background: tint(CSP_COLOR[n.csp], 0.18),
                  borderColor: sel ? '#e7e9ee' : '#151820' }}>
                {/* used capacity fills from the bottom in the same cloud hue (a "tank" gauge) */}
                <div className="absolute left-0 right-0 bottom-0" style={{ height: `${pct}%`,
                  background: tint(CSP_COLOR[n.csp], 0.85), boxShadow: `inset 0 1px 0 ${CSP_COLOR[n.csp]}` }} />
                {bigLabel && (
                  <div className="absolute inset-0 p-1.5 flex flex-col justify-between text-white pointer-events-none" style={{ textShadow: '0 1px 3px rgba(0,0,0,.85)' }}>
                    <div className="text-xs font-bold leading-tight">{n.dc}</div>
                    <div className="text-[10px] opacity-95 tabular-nums">{fmtCap(n.value)} · {pct.toFixed(0)}%</div>
                  </div>
                )}
                {nameOnly && (
                  <div className="absolute inset-0 flex items-center justify-center px-0.5 text-white pointer-events-none" style={{ textShadow: '0 1px 3px rgba(0,0,0,.95)' }}>
                    <span className="text-[9px] font-semibold leading-none truncate max-w-full">{n.dc}</span>
                  </div>
                )}
              </div>
            )
          })}
        </div>
        <div className="grid gap-6 pt-2" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))' }}>
          <div><h3 className="text-[13px] font-medium text-gray-300">By cloud <span className="text-gray-500 font-normal">used / usable</span></h3><BarChart dim="csp" colored /></div>
          <div><h3 className="text-[13px] font-medium text-gray-300">By vendor</h3><BarChart dim="vendor" /></div>
          <div><h3 className="text-[13px] font-medium text-gray-300">By technology</h3><BarChart dim="tech" /></div>
        </div>
      </section>

      {/* tooltip */}
      {tip && (
        <div className="fixed z-50 pointer-events-none bg-[#1d222b] border border-[#2f3643] rounded-lg shadow-xl px-3 py-2 text-xs text-gray-200"
          style={{ left: Math.min(tip.x + 12, window.innerWidth - 220), top: tip.y + 12 }}
          dangerouslySetInnerHTML={{ __html: tip.html }} />
      )}
    </div>
  )
}
