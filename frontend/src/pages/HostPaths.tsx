import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import { clsx } from 'clsx'
import { pathsApi, type HitachiPool, type PathItem, type PathLevel } from '@/api/paths'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { Meter, STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { AppList, CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import { formatTB as tb, vendorName } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const
const PAGE = 100

const LEVEL: Record<PathLevel, { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'One path' },
  warning: { status: 'warning', label: 'Degraded' },
  not_connected: { status: 'neutral', label: 'No path' },
}

type View = 'problems' | 'not_connected'

function Tile({ label, value, sub, tone, active, onClick }: {
  label: string; value: string; sub?: string; tone?: string; active?: boolean; onClick?: () => void
}) {
  const Tag = onClick ? 'button' : 'div'
  return (
    <Tag onClick={onClick} aria-pressed={onClick ? active : undefined}
      className={clsx('bg-gray-900 border rounded-xl px-4 py-3 flex flex-col gap-1 min-w-0 text-left',
        active ? 'border-brand-500/70 ring-1 ring-brand-500/60' : 'border-gray-800', onClick && 'hover:border-gray-600')}>
      <span className="text-xs text-gray-400">{label}</span>
      <span className="text-xl font-semibold tabular-nums whitespace-nowrap" style={{ color: tone ?? '#e7e9ee' }}>{value}</span>
      {sub && <span className="text-[11.5px] text-gray-500 truncate" title={sub}>{sub}</span>}
    </Tag>
  )
}

function PathsCell({ x }: { x: PathItem }) {
  if (x.vendor === 'hitachi') {
    return (
      <span className="tabular-nums text-gray-300" title={x.port_ids?.length ? `Ports: ${x.port_ids.join(', ')}` : undefined}>
        {x.logged_in}/{x.wwns} WWNs
        <span className="block text-[11.5px] text-gray-500">{x.ports_logged_in}/{x.ports} ports logged in</span>
      </span>
    )
  }
  return (
    <span className="text-gray-300">
      {x.pure_details || x.pure_status || '—'}
      <span className="block text-[11.5px] text-gray-500">{x.protocol ?? 'no initiators'}{x.host_group ? ` · group ${x.host_group}` : ''}</span>
    </span>
  )
}

function PoolMeter({ p, warn }: { p: HitachiPool; warn: number }) {
  const v = p.subscription_pct ?? 0
  const color = p.level === 'critical' ? STATUS.critical.fill : p.level === 'warning' ? STATUS.warning.fill : '#338ced'
  return (
    <div className="flex flex-col gap-1 min-w-[150px]">
      <div className="flex justify-between gap-2 text-[12.5px] tabular-nums">
        <span className="text-gray-400">{tb(p.subscribed_tb)} of {tb(p.logical_capacity_tb)}</span>
        <span className={p.level === 'healthy' ? 'text-gray-200' : 'font-semibold text-gray-100'}>{v.toFixed(0)}%</span>
      </div>
      <Meter pct={v} scale={120} tick={warn / 120 * 100} color={color} height={5}
             label={`${v.toFixed(0)}% of the pool's logical capacity is provisioned`} />
    </div>
  )
}

/** Hosts that reach their array over one path, a degraded set, or none at all; Hitachi pool subscription. */
export default function HostPaths() {
  const [params, setParams] = useSearchParams()
  const view: View = params.get('view') === 'not_connected' ? 'not_connected' : 'problems'
  const vendor = params.get('vendor') ?? ''
  const array = params.get('array') ?? ''
  const soxOnly = params.get('sox') === '1'
  const [search, setSearch] = useState('')
  const [q, setQ] = useState('')
  const [limit, setLimit] = useState(PAGE)
  useEffect(() => { const t = setTimeout(() => setQ(search.trim().toLowerCase()), 250); return () => clearTimeout(t) }, [search])
  useEffect(() => setLimit(PAGE), [view, vendor, array, soxOnly, q])

  const allQ = useQuery({ queryKey: ['paths', 'all'], queryFn: () => pathsApi.list('all'), staleTime: 5 * 60_000 })
  const d = allQ.data

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (!v) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }

  const rows = useMemo(() => (d?.items ?? []).filter((x) =>
    (view === 'not_connected' ? x.level === 'not_connected' : x.level !== 'not_connected')
    && (!vendor || x.vendor === vendor)
    && (!array || x.array_name.toLowerCase() === array.toLowerCase())
    && (!soxOnly || x.cmdb?.sox)
    && (!q || [x.host_name, x.array_name, x.cmdb?.support_group ?? '', ...(x.cmdb?.apps ?? []).map((a) => a.acronym)]
      .some((s) => s.toLowerCase().includes(q)))), [d, view, vendor, array, soxOnly, q])

  const arrays = useMemo(() => [...new Set((d?.items ?? []).map((x) => x.array_name))].sort(), [d])
  const c = d?.counts
  const pools = d?.pools ?? []
  const poolsFlagged = pools.filter((p) => p.level !== 'healthy')
  const warnPct = d?.thresholds?.pool_sub_warn_pct ?? 85
  const notConnDecom = (d?.items ?? []).filter((x) => x.level === 'not_connected' && x.cmdb?.decom).length
  const notConnNoCmdb = (d?.items ?? []).filter((x) => x.level === 'not_connected' && x.cmdb === null).length
  const soxAtRisk = (d?.items ?? []).filter((x) => x.level !== 'not_connected' && x.cmdb?.sox).length
  const unavailable = Object.entries(d?.sources ?? {}).filter(([, v]) => v !== 'ok').map(([k]) => k)
  const sel = 'bg-gray-900 border border-gray-800 text-[13px] text-gray-200 rounded-lg px-2.5 py-1.5 focus:outline-none focus:border-brand-600'

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Host paths</h1>
          <span className="text-[13px] text-gray-400">
            Do hosts with storage mapped reach their Pure and Hitachi arrays over redundant paths?
            {d?.generated_at && <> · checked {fmtDateTime(d.generated_at, SHORT)}</>}
          </span>
        </div>
        <div role="group" aria-label="Show" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {([['problems', 'One path or degraded'], ['not_connected', 'No path']] as [View, string][]).map(([k, label]) => (
            <button key={k} aria-pressed={view === k} onClick={() => setParam('view', k === 'problems' ? null : k)}
              className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', view === k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
              {label}
              {c && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">
                {k === 'problems' ? c.critical + c.warning : c.not_connected}
              </span>}
            </button>
          ))}
        </div>
      </header>

      {allQ.error ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Host path data is unavailable: {apiErrorMessage(allQ.error)}</p>
      ) : !d ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : !d.available ? (
        <p className="text-sm text-gray-400">Host path data comes from the storage-ops platform tables, which are not available here.</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
            <Tile label="One path only" value={c!.critical.toLocaleString()} tone={c!.critical ? STATUS.critical.color : undefined}
                  sub={soxAtRisk ? `${soxAtRisk} run${soxAtRisk === 1 ? 's' : ''} SOX apps` : 'one failure cuts them off'}
                  active={view === 'problems'} onClick={() => setParam('view', null)} />
            <Tile label="Degraded" value={c!.warning.toLocaleString()} tone={c!.warning ? STATUS.warning.color : undefined}
                  sub="paths down or uneven" active={view === 'problems'} onClick={() => setParam('view', null)} />
            <Tile label="No path" value={c!.not_connected.toLocaleString()}
                  sub={`not logged in · ${notConnDecom} decommissioning`}
                  active={view === 'not_connected'} onClick={() => setParam('view', 'not_connected')} />
            <Tile label="Redundant" value={c!.healthy.toLocaleString()} tone={STATUS.good.color}
                  sub="hosts with volumes mapped" />
            <Tile label="Hitachi pools" value={`${poolsFlagged.length} of ${pools.length}`}
                  tone={poolsFlagged.some((p) => p.level === 'critical') ? STATUS.critical.color : poolsFlagged.length ? STATUS.warning.color : undefined}
                  sub={poolsFlagged.length ? `${warnPct}%+ subscribed` : 'all within limits'} />
          </section>

          {unavailable.length > 0 && (
            <p className="text-[12.5px] text-[#fbb315]">Not available right now: {unavailable.join(', ')}. The counts leave those out.</p>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[260px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search host, array, app or owner"
                aria-label="Search hosts" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            <select value={vendor} onChange={(e) => setParam('vendor', e.target.value || null)} className={sel} aria-label="Vendor">
              <option value="">Pure and Hitachi</option>
              <option value="pure">Pure</option>
              <option value="hitachi">Hitachi</option>
            </select>
            <select value={array} onChange={(e) => setParam('array', e.target.value || null)} className={sel} aria-label="Array">
              <option value="">All arrays</option>
              {arrays.map((a) => <option key={a} value={a}>{a}</option>)}
            </select>
            <label className="inline-flex items-center gap-1.5 text-[12.5px] text-gray-300 cursor-pointer select-none">
              <input type="checkbox" checked={soxOnly} onChange={(e) => setParam('sox', e.target.checked ? '1' : null)} className="accent-amber-500" /> SOX only
            </label>
            <span className="text-[12px] text-gray-500 ml-auto">{rows.length.toLocaleString()} host{rows.length === 1 ? '' : 's'}</span>
          </div>

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[1040px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Status</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Host</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Paths</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3 text-right" title="Volumes (Pure) or LUNs (Hitachi) mapped to the host">Volumes</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Environment</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Application</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Owner team</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.length === 0 && (
                    <tr><td colSpan={7} className="text-center text-gray-400 py-8">
                      {view === 'problems' && !q && !vendor && !array && !soxOnly
                        ? 'Every host with storage mapped has redundant paths.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {rows.slice(0, limit).map((x) => {
                    const lv = LEVEL[x.level]
                    return (
                      <tr key={`${x.key}/${x.host_name}`} className="border-b border-[#1f242d] last:border-0 align-top">
                        <td className="px-3 py-2.5"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                        <td className="px-3 py-2.5 min-w-0 max-w-[22rem]">
                          <span className="block font-mono text-gray-100 truncate" title={x.host_name}>{x.host_name}</span>
                          <span className="block text-[11.5px] text-gray-500">
                            <button onClick={() => openArray(x.array_name)} className="font-mono hover:text-brand-400">{x.array_name}</button>
                            {' · '}{vendorName(x.vendor)}
                          </span>
                          <span className="block text-[12px] mt-0.5" style={{ color: x.level === 'not_connected' ? '#a1a9b6' : STATUS[lv.status].color }}>{x.reason}</span>
                        </td>
                        <td className="px-3 py-2.5 whitespace-nowrap"><PathsCell x={x} /></td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-300">{x.volumes.toLocaleString()}</td>
                        <td className="px-3 py-2.5">
                          {x.cmdb === null ? <span className="text-[12px] text-gray-600">not in the CMDB</span> : <EnvBadge env={x.cmdb?.environment} />}
                        </td>
                        <td className="px-3 py-2.5 text-gray-300 whitespace-nowrap">
                          <AppList apps={x.cmdb?.apps ?? []} />{x.cmdb && <CmdbFlags p={x.cmdb} />}
                        </td>
                        <td className="px-3 py-2.5 text-gray-400 whitespace-nowrap">{x.cmdb?.support_group ?? '—'}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            {rows.length > limit && (
              <div className="flex justify-center py-3">
                <button onClick={() => setLimit((n) => n + PAGE)}
                  className="text-[12.5px] text-gray-300 border border-gray-700 rounded-lg px-3 py-1.5 hover:border-gray-500">
                  Show {Math.min(PAGE, rows.length - limit)} more of {(rows.length - limit).toLocaleString()}
                </button>
              </div>
            )}
          </div>

          {view === 'not_connected' && (
            <p className="text-xs text-gray-500">
              These hosts have volumes mapped but no path to the array. Most are switched off, standby or stale definitions
              (for example Kubernetes nodes that were scaled away): {notConnDecom} are being decommissioned in the CMDB and{' '}
              {notConnNoCmdb} are not in the CMDB at all. Their volumes are reclaim candidates once confirmed unused.
            </p>
          )}

          {pools.length > 0 && (
            <section aria-label="Hitachi pool subscription" className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
              <h2 className="px-3 pb-2 text-[13px] font-semibold text-gray-200">Hitachi pool subscription</h2>
              <div className="overflow-x-auto">
                <table className="w-full min-w-[860px] text-[13px]">
                  <thead>
                    <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                      <th className="font-medium pb-2 pt-1 px-3">Status</th>
                      <th className="font-medium pb-2 pt-1 px-3">Pool</th>
                      <th className="font-medium pb-2 pt-1 px-3" title="Provisioned (thin) volume capacity against the pool's logical capacity, after data reduction">Subscribed</th>
                      <th className="font-medium pb-2 pt-1 px-3 text-right" title="Provisioned capacity against the pool's physical capacity">Of physical</th>
                      <th className="font-medium pb-2 pt-1 px-3 text-right">30-day change</th>
                      <th className="font-medium pb-2 pt-1 px-3 text-right">Used</th>
                      <th className="font-medium pb-2 pt-1 px-3 text-right">Data reduction</th>
                    </tr>
                  </thead>
                  <tbody>
                    {pools.map((p) => {
                      const st: StatusKey = p.level === 'healthy' ? 'good' : p.level
                      return (
                        <tr key={`${p.key}/${p.pool_id}`} className="border-b border-[#1f242d] last:border-0">
                          <td className="px-3 py-2.5">
                            <StatusLabel status={st} className="font-medium">{p.level === 'healthy' ? 'OK' : p.level === 'critical' ? 'Critical' : 'Warning'}</StatusLabel>
                          </td>
                          <td className="px-3 py-2.5">
                            <button onClick={() => openArray(p.array_name)} className="font-mono text-gray-100 hover:text-brand-400">{p.array_name}</button>
                            <span className="block text-[11.5px] text-gray-500">{p.label ?? `Pool ${p.pool_id}`}
                              {p.subscription_limit_pct == null ? ' · no subscription limit set' : ` · limit ${p.subscription_limit_pct}%`}</span>
                          </td>
                          <td className="px-3 py-2.5"><PoolMeter p={p} warn={warnPct} /></td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300">{p.physical_subscription_pct != null ? `${p.physical_subscription_pct.toFixed(0)}%` : '—'}</td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300">
                            {p.subscription_change_30d == null ? '—' : `${p.subscription_change_30d > 0 ? '+' : ''}${p.subscription_change_30d.toFixed(0)} pts`}
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300"
                              title={p.threshold_warning_pct ? `Array thresholds ${p.threshold_warning_pct}% / ${p.threshold_critical_pct}%` : undefined}>
                            {p.used_pct != null ? `${p.used_pct.toFixed(0)}%` : '—'} <span className="text-gray-500">of {tb(p.capacity_tb)}</span>
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-400">{p.data_reduction ? `${p.data_reduction.toFixed(2)} : 1` : '—'}</td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <p className="text-xs text-gray-500">
            From the storage-ops platform, loaded daily. Pure: the array's own connectivity verdict per host. Hitachi: WWNs registered in each host group against those logged in
            to the port, per host across all its ports. Only hosts with volumes mapped are rated. A pool is flagged at {warnPct}%
            subscribed (of logical capacity, after data reduction) or past its own utilisation thresholds; thin volumes beyond
            100% can fill the pool if they grow.
          </p>
        </>
      )}
    </div>
  )
}
