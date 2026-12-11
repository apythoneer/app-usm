import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import {
  AreaChart, Area, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer,
} from 'recharts'
import { arraysApi } from '@/api/arrays'
import { formatTB as tb, formatTBTick as tbTick, vendorName } from '@/utils/formatters'
import type { CapacityHistoryResponse, CapacityHistoryPoint } from '@/api/types'
import {
  CAPACITY_COLORS, CAPACITY_CRIT_PCT, CAPACITY_WARN_PCT, DEFAULT_CAPACITY_RESERVE_PCT,
  capacityHex, capacityLevel, capacityTextClass, effectiveUsable, effectiveUtilPct, reserveTooltip,
  splitCapacity, EOL_HELP, EOL_LABELS,
} from '@/utils/capacity'

// Match the dashboard's existing recharts palette (the brand here). Used vs Free
// are components of the SAME measure (TiB), so a stacked area is one measure split
// into parts — not a dual-axis chart.
// Used + effective free + reserve stack to the vendor's usable capacity; the
// reserve (magenta) is the operating overhead that effective usable leaves out.
const C_USED = CAPACITY_COLORS.used
const C_FREE = CAPACITY_COLORS.free
const C_RESERVE = CAPACITY_COLORS.reserve
// An array that misses a day keeps its last reading for up to this many days, so
// a collection gap doesn't show as a capacity "cliff"; after that it drops out.
const FILL_DAYS = 3
const RANGES = [
  { d: 30, label: '30d' }, { d: 90, label: '90d' }, { d: 180, label: '180d' }, { d: 365, label: '1y' },
]

function KpiCard({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="card py-3">
      <div className="text-2xl font-semibold text-white leading-tight">{value}</div>
      <div className="text-xs text-gray-500 mt-0.5">{label}</div>
      {sub && <div className="text-[11px] text-gray-600">{sub}</div>}
    </div>
  )
}

export default function CapacityExplorer() {
  const [days, setDays] = useState(90)
  const [vendor, setVendor] = useState('')
  const [model, setModel] = useState('')
  const [groups, setGroups] = useState<Set<string>>(new Set())   // empty = all
  // lifecycle slicer: '' all, 'active' leaves end-of-life arrays out, 'eol' only them
  const [life, setLife] = useState<'' | 'active' | 'eol'>('')
  const [groupSearch, setGroupSearch] = useState('')

  const { data, isLoading, isError } = useQuery<CapacityHistoryResponse>({
    queryKey: ['capacity-history', days],
    queryFn: () => arraysApi.capacityHistory(days),
  })

  // Fleet membership (one identity per NetApp cluster, no disabled arrays) — the
  // same list the Fleet page and dashboard count, so this page can't triple-count
  // a NetApp cluster registered under three names.
  const { data: fleet } = useQuery({
    queryKey: ['fleet-overview'],
    queryFn: () => arraysApi.fleetOverview(),
    staleTime: 60_000,
  })
  const members = useMemo(
    () => (fleet ? new Set(fleet.arrays.map((a) => a.name)) : null),
    [fleet],
  )
  const arrays = useMemo(
    () => (data?.arrays ?? []).filter((a) => !members || members.has(a.array_name)),
    [data, members],
  )
  const points = data?.points ?? []
  // Utilisation is measured against effective usable (usable less this reserve).
  const reserve = data?.capacity_reserve_pct ?? DEFAULT_CAPACITY_RESERVE_PCT

  // End-of-life arrays (on-prem past EOSL / "Phasing out"): the API already sends
  // their total_tb = used_tb; their used part carries no reserve (exempt below).
  const eolOf = useMemo(() => new Map(arrays.filter(a => a.eol).map(a => [a.array_name, a.eol as string])), [arrays])
  const vendors = useMemo(() => [...new Set(arrays.map(a => a.vendor))].sort(), [arrays])
  const models = useMemo(() => [...new Set(arrays.map(a => a.model).filter(Boolean))].sort(), [arrays])
  const allGroups = useMemo(() => [...new Set(arrays.map(a => a.group))].sort(), [arrays])
  const shownGroups = useMemo(
    () => allGroups.filter(g => g.toLowerCase().includes(groupSearch.toLowerCase())),
    [allGroups, groupSearch],
  )

  // arrays surviving the slicers
  const selected = useMemo(() => {
    const names = new Set<string>()
    for (const a of arrays) {
      if (vendor && a.vendor !== vendor) continue
      if (model && a.model !== model) continue
      if (groups.size && !groups.has(a.group)) continue
      if (life === 'active' && a.eol) continue
      if (life === 'eol' && !a.eol) continue
      names.add(a.array_name)
    }
    return names
  }, [arrays, vendor, model, groups, life])

  // Aggregate the filtered subset per day. Each array contributes its reading for
  // the day, or — if it missed the day — its last reading from up to FILL_DAYS
  // earlier. Summing only the arrays that happened to report each day made a
  // false ~9.5k TiB cliff whenever arrays stopped reporting. Today's partial day
  // (UTC, still filling) is left out, so the KPIs below equal the last point.
  const { series, lastByArray } = useMemo(() => {
    const today = new Date().toISOString().slice(0, 10)
    const byArray = new Map<string, Map<string, CapacityHistoryPoint>>()
    const daySet = new Set<string>()
    for (const p of points) {
      if (!selected.has(p.a) || p.d >= today) continue
      daySet.add(p.d)
      let m = byArray.get(p.a)
      if (!m) { m = new Map(); byArray.set(p.a, m) }
      m.set(p.d, p)
    }
    const days = [...daySet].sort()
    const gap = (a: string, b: string) => Math.round((Date.parse(a) - Date.parse(b)) / 86_400_000)
    const last = new Map<string, CapacityHistoryPoint>()
    const series = days.map((d) => {
      let used = 0, total = 0, exempt = 0
      for (const [a, m] of byArray) {
        const hit = m.get(d)
        if (hit) { last.set(a, hit) }
        const p = hit ?? last.get(a)
        if (!p) continue
        if (!hit && gap(d, p.d) > FILL_DAYS) continue
        used += p.used_tb; total += p.total_tb
        if (eolOf.has(a)) exempt += p.used_tb
      }
      const sp = splitCapacity(used, total, reserve, exempt)
      return { d, used: Math.round(sp.used), free: Math.round(sp.free), reserve: Math.round(sp.reserve),
               reserveInUse: Math.round(sp.reserveInUse), effective: Math.round(sp.effective),
               usable: Math.round(total) }
    })
    // arrays counted in the last point (reported within FILL_DAYS of it)
    const lastDay = days[days.length - 1]
    const current = new Map<string, CapacityHistoryPoint>()
    for (const [a, p] of last) {
      if (lastDay && gap(lastDay, p.d) <= FILL_DAYS) current.set(a, p)
    }
    return { series, lastByArray: current }
  }, [points, selected, reserve, eolOf])

  // KPIs = the chart's last point. Utilisation is capacity-weighted
  // (sum used / sum EFFECTIVE usable), not a mean of per-array percentages.
  const kpi = useMemo(() => {
    const rows = [...lastByArray.values()]
    const n = rows.length
    const totalUsed = rows.reduce((s, r) => s + r.used_tb, 0)
    const totalUsable = rows.reduce((s, r) => s + r.total_tb, 0)
    const eolRows = [...lastByArray.entries()].filter(([a]) => eolOf.has(a))
    const exempt = eolRows.reduce((s, [, r]) => s + r.used_tb, 0)
    const usedPct = effectiveUtilPct(totalUsed, totalUsable, reserve, exempt) ?? 0
    return { n, totalUsed, totalUsable, exempt, eolN: eolRows.length, usedPct,
             freePct: totalUsable > 0 ? Math.max(100 - usedPct, 0) : 0 }
  }, [lastByArray, reserve, eolOf])

  // Effective capacity per platform in the selection (+ the whole selection first).
  const effRows = useMemo(() => {
    const vendorOf = new Map(arrays.map((a) => [a.array_name, a.vendor]))
    type G = { used: number; usable: number; exempt: number; n: number }
    const by = new Map<string, G>()
    for (const [a, p] of lastByArray) {
      const v = vendorOf.get(a) ?? 'other'
      const g = by.get(v) ?? { used: 0, usable: 0, exempt: 0, n: 0 }
      g.used += p.used_tb; g.usable += p.total_tb; g.n += 1
      if (eolOf.has(a)) g.exempt += p.used_tb
      by.set(v, g)
    }
    const row = (name: string, g: G, total = false) => {
      const eff = effectiveUsable(g.usable, reserve, g.exempt)
      // all end-of-life: full by definition (used only), not a utilisation problem
      const allEol = g.n > 0 && g.exempt >= g.usable - 1e-6
      return { name: allEol ? `${name} · end-of-life, used only` : name, total, n: g.n, used: g.used, eff,
               pct: eff > 0 && !allEol ? (g.used / eff) * 100 : null }
    }
    const rows = [...by.entries()].map(([v, g]) => row(vendorName(v), g)).sort((x, y) => y.eff - x.eff)
    return [row('All selected', { used: kpi.totalUsed, usable: kpi.totalUsable, exempt: kpi.exempt, n: kpi.n }, true), ...rows]
  }, [arrays, lastByArray, reserve, kpi, eolOf])

  // per-array list (latest), busiest first
  const arrayRows = useMemo(() => {
    return [...lastByArray.entries()]
      .map(([a, p]) => ({ a, used_tb: p.used_tb, total_tb: p.total_tb, used_pct: p.used_pct,
                          eol: eolOf.get(a),
                          eff_pct: effectiveUtilPct(p.used_tb, p.total_tb, reserve) ?? 0 }))
      .sort((x, y) => y.used_tb - x.used_tb)
  }, [lastByArray, reserve, eolOf])

  function toggleGroup(g: string) {
    setGroups(prev => { const n = new Set(prev); n.has(g) ? n.delete(g) : n.add(g); return n })
  }
  const allSelected = groups.size === 0 || groups.size === allGroups.length
  function toggleAll() {
    setGroups(allSelected ? new Set(allGroups) : new Set())   // toggle between all-explicit and none(=all)
  }
  function reset() { setVendor(''); setModel(''); setGroups(new Set()); setGroupSearch(''); setLife('') }

  const activeChips = [
    vendor && { k: 'Vendor', v: vendor, clear: () => setVendor('') },
    model && { k: 'Model', v: model, clear: () => setModel('') },
    groups.size > 0 && groups.size < allGroups.length && { k: 'Groups', v: `${groups.size} selected`, clear: () => setGroups(new Set()) },
    life && { k: 'Lifecycle', v: life === 'eol' ? 'End-of-life only' : 'Excluding end-of-life', clear: () => setLife('') },
  ].filter(Boolean) as { k: string; v: string; clear: () => void }[]

  const sel = 'w-full bg-gray-800 border border-gray-700 text-xs text-gray-200 rounded-lg px-2 py-1.5 focus:outline-none focus:border-brand-500'

  return (
    <div className="flex gap-4">
      {/* ── Slicer rail ─────────────────────────────────────────── */}
      <aside className="w-52 shrink-0 space-y-4">
        <div className="flex items-center justify-between">
          <h3 className="text-xs font-semibold text-gray-400 uppercase tracking-wide">Slicers</h3>
          <button onClick={reset} className="text-[11px] text-gray-500 hover:text-brand-400">Reset</button>
        </div>

        <div>
          <label className="text-[11px] text-gray-500">Range</label>
          <div className="flex gap-1 mt-1">
            {RANGES.map(r => (
              <button key={r.d} onClick={() => setDays(r.d)}
                className={`text-[11px] px-2 py-1 rounded border ${days === r.d ? 'bg-brand-600/20 text-brand-400 border-brand-500/30' : 'text-gray-400 border-gray-700 hover:border-gray-500'}`}>
                {r.label}
              </button>
            ))}
          </div>
        </div>

        <div>
          <label className="text-[11px] text-gray-500">Vendor</label>
          <select value={vendor} onChange={e => setVendor(e.target.value)} className={`${sel} mt-1`}>
            <option value="">All</option>
            {vendors.map(v => <option key={v} value={v}>{v}</option>)}
          </select>
        </div>

        <div>
          <label className="text-[11px] text-gray-500" title={EOL_HELP}>Lifecycle</label>
          <select value={life} onChange={e => setLife(e.target.value as '' | 'active' | 'eol')} className={`${sel} mt-1`}
            title={EOL_HELP}>
            <option value="">All arrays</option>
            <option value="active">Exclude end-of-life</option>
            <option value="eol">End-of-life only ({eolOf.size})</option>
          </select>
        </div>

        <div>
          <label className="text-[11px] text-gray-500">Model</label>
          <select value={model} onChange={e => setModel(e.target.value)} className={`${sel} mt-1`}>
            <option value="">All</option>
            {models.map(m => <option key={m} value={m}>{m}</option>)}
          </select>
        </div>

        <div>
          <div className="flex items-center justify-between">
            <label className="text-[11px] text-gray-500">Site / Group</label>
            <span className="text-[10px] text-gray-600">{groups.size === 0 ? 'All' : `${groups.size}`}</span>
          </div>
          <div className="relative mt-1">
            <Search size={11} className="absolute left-2 top-1/2 -translate-y-1/2 text-gray-600" />
            <input value={groupSearch} onChange={e => setGroupSearch(e.target.value)} placeholder="search…"
              className={`${sel} pl-6`} />
          </div>
          <label className="flex items-center gap-2 text-[11px] text-gray-400 mt-1.5 cursor-pointer">
            <input type="checkbox" checked={allSelected} onChange={toggleAll} className="accent-brand-500" />
            Select All
          </label>
          <div className="mt-1 max-h-56 overflow-y-auto space-y-0.5 pr-1">
            {shownGroups.map(g => (
              <label key={g} className="flex items-center gap-2 text-[11px] text-gray-300 cursor-pointer hover:text-white">
                <input type="checkbox" checked={groups.size === 0 ? false : groups.has(g)} onChange={() => toggleGroup(g)} className="accent-brand-500" />
                <span className="truncate" title={g}>{g}</span>
              </label>
            ))}
          </div>
        </div>
      </aside>

      {/* ── Board ───────────────────────────────────────────────── */}
      <div className="flex-1 min-w-0 space-y-4">
        {activeChips.length > 0 && (
          <div className="flex flex-wrap gap-2">
            {activeChips.map(c => (
              <button key={c.k} onClick={c.clear} className="text-[11px] bg-gray-800 border border-gray-700 rounded-full px-2 py-0.5 text-gray-300 hover:border-red-500/40">
                {c.k}: {c.v} ✕
              </button>
            ))}
          </div>
        )}

        {/* KPI row */}
        <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
          <KpiCard label="Arrays" value={String(kpi.n)} />
          <KpiCard label="Total Usable" value={tb(kpi.totalUsable)}
            sub={`${tb(effectiveUsable(kpi.totalUsable, reserve, kpi.exempt))} effective · ${tb(kpi.totalUsable - effectiveUsable(kpi.totalUsable, reserve, kpi.exempt))} reserve (${reserve}%)`
              + (kpi.eolN ? ` · ${kpi.eolN} end-of-life counted as used only` : '')} />
          <KpiCard label="Used" value={tb(kpi.totalUsed)} sub={`of ${tb(kpi.totalUsable)} usable`} />
          {kpi.n > 0 && kpi.eolN === kpi.n ? (<>
            <KpiCard label="Used %" value="—" sub="end-of-life arrays count used only" />
            <KpiCard label="Free %" value="—" sub="no usable free space (being phased out)" />
          </>) : (<>
            <KpiCard label="Used %" value={`${kpi.usedPct.toFixed(1)}%`} sub={`used / effective usable (−${reserve}%)`} />
            <KpiCard label="Free %" value={`${kpi.freePct.toFixed(1)}%`} sub="free / effective usable" />
          </>)}
        </div>

        {/* Effective capacity: used against effective usable, per platform */}
        {kpi.n > 0 && <EffectiveCapacity rows={effRows} reserve={reserve} />}

        {/* Capacity trend */}
        <div className="card">
          <h3 className="text-sm font-semibold text-gray-300 mb-2">Capacity Trend <span className="text-gray-600 text-xs">— Used · Free · Reserve ({reserve}%), {kpi.n} arrays · complete days (UTC), gaps up to {FILL_DAYS}d carried forward</span></h3>
          {isError ? (
            <p className="text-red-400 text-sm py-8 text-center">Failed to load capacity history.</p>
          ) : isLoading ? (
            <p className="text-gray-500 text-sm py-8 text-center">Loading…</p>
          ) : series.length === 0 ? (
            <p className="text-gray-500 text-sm py-8 text-center">No data for this selection.</p>
          ) : (
            <ResponsiveContainer width="100%" height={280}>
              <AreaChart data={series} margin={{ top: 4, right: 12, left: 0, bottom: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#374151" />
                <XAxis dataKey="d" tick={{ fill: '#9ca3af', fontSize: 11 }} minTickGap={40} />
                <YAxis tick={{ fill: '#9ca3af', fontSize: 11 }} tickFormatter={tbTick} width={64} />
                <Tooltip content={<TrendTooltip reserve={reserve} />} />
                <Legend wrapperStyle={{ fontSize: 12 }} />
                <Area isAnimationActive={false} type="monotone" dataKey="used" name="Used" stackId="1" stroke={C_USED} fill={C_USED} fillOpacity={0.85} strokeWidth={2} />
                <Area isAnimationActive={false} type="monotone" dataKey="free" name="Free (effective)" stackId="1" stroke={C_FREE} fill={C_FREE} fillOpacity={0.5} strokeWidth={2} />
                <Area isAnimationActive={false} type="monotone" dataKey="reserve" name={`Reserve (${reserve}%)`} stackId="1" stroke={C_RESERVE} fill={C_RESERVE} fillOpacity={0.35} strokeWidth={2} />
              </AreaChart>
            </ResponsiveContainer>
          )}
        </div>

        {/* Per-array list */}
        <div className="card">
          <h3 className="text-sm font-semibold text-gray-300 mb-2">By Array <span className="text-gray-600 text-xs">— as of the last complete day, busiest first</span></h3>
          <div className="overflow-x-auto max-h-96 overflow-y-auto">
            <table className="w-full text-xs">
              <thead className="text-gray-500 sticky top-0 bg-gray-900/80">
                <tr className="text-left"><th className="py-1 pr-3">Array</th><th className="pr-3 text-right">Used</th><th className="pr-3 text-right">Usable</th><th className="text-right" title={reserveTooltip(reserve)}>Used % (eff.)</th></tr>
              </thead>
              <tbody>
                {arrayRows.map(r => (
                  <tr key={r.a} className="border-t border-gray-800">
                    <td className="py-1.5 pr-3 font-mono text-gray-200">
                      {r.a}
                      {r.eol && (
                        <span className="ml-2 text-[10px] font-sans px-1.5 py-0.5 rounded border border-gray-600 text-gray-400"
                          title={EOL_HELP}>{EOL_LABELS[r.eol] ?? 'End-of-life'}</span>
                      )}
                    </td>
                    <td className="pr-3 text-right text-gray-300">{tb(r.used_tb)}</td>
                    <td className="pr-3 text-right text-gray-400" title={r.eol ? 'End-of-life: counted as its used capacity only' : undefined}>{tb(r.total_tb)}</td>
                    <td className="text-right">
                      {r.eol
                        ? <span className="text-gray-500" title={`${r.used_pct.toFixed(1)}% of vendor usable; counted as used only`}>used only</span>
                        : <span className={capacityTextClass(r.eff_pct)} title={`${r.used_pct.toFixed(1)}% of vendor usable`}>{r.eff_pct.toFixed(1)}%</span>}
                    </td>
                  </tr>
                ))}
                {arrayRows.length === 0 && <tr><td colSpan={4} className="py-4 text-center text-gray-600">No arrays match.</td></tr>}
              </tbody>
              {arrayRows.length > 0 && (
                // Totals = the KPI row (same arrays, capacity-weighted Used % of effective usable).
                <tfoot className="sticky bottom-0 bg-gray-900">
                  <tr className="border-t border-gray-700 font-semibold">
                    <td className="py-1.5 pr-3 text-gray-300">Total ({kpi.n} arrays)</td>
                    <td className="pr-3 text-right text-gray-200">{tb(kpi.totalUsed)}</td>
                    <td className="pr-3 text-right text-gray-200">{tb(kpi.totalUsable)}</td>
                    {kpi.eolN === kpi.n
                      ? <td className="text-right text-gray-500">used only</td>
                      : <td className={`text-right ${capacityTextClass(kpi.usedPct)}`}>{kpi.usedPct.toFixed(1)}%</td>}
                  </tr>
                </tfoot>
              )}
            </table>
          </div>
        </div>
      </div>
    </div>
  )
}

// ── Trend tooltip: the three parts plus effective / vendor usable ───────────────
type TrendPoint = { d: string; used: number; free: number; reserve: number; reserveInUse: number; effective: number; usable: number }

function TrendTooltip({ active, payload, reserve }: { active?: boolean; payload?: { payload: TrendPoint }[]; reserve: number }) {
  if (!active || !payload?.length) return null
  const p = payload[0].payload
  const pct = p.effective > 0 ? (p.used / p.effective) * 100 : null
  const row = (color: string | null, label: string, value: string, strong = false) => (
    <div className="flex items-center justify-between gap-4">
      <span className="flex items-center gap-1.5 text-gray-400">
        {color && <span className="w-2.5 h-2.5 rounded-sm" style={{ background: color }} />}{label}
      </span>
      <span className={strong ? 'text-gray-100 font-medium' : 'text-gray-200'}>{value}</span>
    </div>
  )
  return (
    <div className="bg-gray-800 border border-gray-700 rounded-lg px-3 py-2 text-xs space-y-0.5 min-w-[220px]">
      <div className="text-gray-200 font-medium mb-1">{p.d}</div>
      {row(C_USED, 'Used', tb(p.used), true)}
      {row(C_FREE, 'Free (effective)', tb(p.free))}
      {row(C_RESERVE, `Reserve (${reserve}%)`, p.reserveInUse > 0 ? `${tb(p.reserve)} · ${tb(p.reserveInUse)} in use` : tb(p.reserve))}
      <div className="border-t border-gray-700 my-1" />
      {row(null, 'Effective usable', tb(p.effective))}
      {row(null, 'Vendor usable', tb(p.usable))}
      {pct != null && row(null, 'Used % (effective)', `${pct.toFixed(1)}%`)}
    </div>
  )
}

// ── Effective capacity meter list ───────────────────────────────────────────────
// One row per platform: used against EFFECTIVE usable (100% = effective usable,
// the reserve excluded). Ticks mark the amber (65%) and red (75%) thresholds; a
// row past 100% is eating into the reserve. The fill takes the status colour, and
// the level is also written out, so colour is never the only signal.
type EffRow = { name: string; total: boolean; n: number; used: number; eff: number; pct: number | null }

function EffectiveCapacity({ rows, reserve }: { rows: EffRow[]; reserve: number }) {
  const scaleMax = Math.max(100, ...rows.map((r) => (r.pct ?? 0) * 1.05))
  const x = (pct: number) => `${(Math.min(pct, scaleMax) / scaleMax) * 100}%`
  const levelLabel = (pct: number | null) => {
    const lv = capacityLevel(pct)
    if (pct != null && pct > 100) return 'into reserve'
    return lv === 'critical' ? 'critical' : lv === 'warning' ? 'warning' : ''
  }
  return (
    <div className="card">
      <div className="flex items-baseline justify-between mb-3 gap-3 flex-wrap">
        <h3 className="text-sm font-semibold text-gray-300">
          Effective capacity <span className="text-gray-600 text-xs">— used ÷ effective usable (vendor usable − {reserve}% reserve)</span>
        </h3>
        <span className="text-[11px] text-gray-500 flex items-center gap-3">
          <span className="flex items-center gap-1"><span className="inline-block w-px h-3 bg-amber-400" />{CAPACITY_WARN_PCT}% warning</span>
          <span className="flex items-center gap-1"><span className="inline-block w-px h-3 bg-red-400" />{CAPACITY_CRIT_PCT}% critical</span>
          <span className="flex items-center gap-1"><span className="inline-block w-0.5 h-3 bg-gray-300" />100% = effective usable</span>
        </span>
      </div>
      <div className="space-y-2.5" role="table" aria-label="Effective capacity by platform">
        {rows.map((r) => {
          const pct = r.pct
          const label = levelLabel(pct)
          return (
            <div key={r.name} role="row"
              className={`grid grid-cols-[minmax(7rem,10rem)_1fr_auto] items-center gap-3 ${r.total ? 'pb-2 border-b border-gray-800' : ''}`}
              title={`${r.name}: ${tb(r.used)} used of ${tb(r.eff)} effective usable${pct != null ? ` (${pct.toFixed(1)}%)` : ''} · ${r.n} arrays`}>
              <span role="cell" className={`text-xs truncate ${r.total ? 'text-gray-100 font-semibold' : 'text-gray-300'}`}>
                {r.name} <span className="text-gray-600 font-normal">({r.n})</span>
              </span>
              <div role="cell" className="relative h-3 rounded bg-gray-800">
                {pct != null && (
                  <div className="absolute inset-y-0 left-0 rounded" style={{ width: x(pct), background: capacityHex(pct) }} />
                )}
                {[CAPACITY_WARN_PCT, CAPACITY_CRIT_PCT].map((t) => (
                  <span key={t} className={`absolute -top-0.5 -bottom-0.5 w-px ${t === CAPACITY_CRIT_PCT ? 'bg-red-400/80' : 'bg-amber-400/80'}`} style={{ left: x(t) }} />
                ))}
                <span className="absolute -top-1 -bottom-1 w-0.5 bg-gray-300" style={{ left: x(100) }} />
              </div>
              <span role="cell" className="text-xs text-right tabular-nums w-48">
                <span className={capacityTextClass(pct)}>{pct != null ? `${pct.toFixed(1)}%` : '—'}</span>
                <span className="text-gray-500"> · {tb(r.used)} / {tb(r.eff)}</span>
                {label && <span className={`ml-1 ${capacityTextClass(pct)}`}>{label}</span>}
              </span>
            </div>
          )
        })}
      </div>
    </div>
  )
}
