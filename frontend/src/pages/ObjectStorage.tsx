import { Fragment, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Search } from 'lucide-react'
import { clsx } from 'clsx'
import { objectStorageApi, type Grid, type Tenant, type TenantLevel } from '@/api/objectStorage'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { Meter, STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { formatTB as tb, formatTBSigned as tbSigned } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const

const LEVEL: Record<TenantLevel, { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'Critical' },
  warning: { status: 'warning', label: 'Warning' },
  healthy: { status: 'good', label: 'Under quota' },
  unrated: { status: 'neutral', label: 'No quota' },
}

const compact = new Intl.NumberFormat(undefined, { notation: 'compact', maximumFractionDigits: 1 })
const gridId = (key: string) => key.split(':').pop() ?? key

function monthYear(d: string | null): string {
  if (!d) return '—'
  const [y, m] = d.split('-').map(Number)
  return new Date(y, m - 1, 1).toLocaleDateString([], { month: 'short', year: 'numeric' })
}

function meterColor(pct: number, warn: number, crit: number): string {
  return pct >= crit ? STATUS.critical.fill : pct >= warn ? STATUS.warning.fill : '#338ced'
}

function Tile({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: string }) {
  return (
    <div className="bg-gray-900 border border-gray-800 rounded-xl px-4 py-3 flex flex-col gap-1 min-w-0">
      <span className="text-xs text-gray-400">{label}</span>
      <span className="text-xl font-semibold tabular-nums whitespace-nowrap" style={{ color: tone ?? '#e7e9ee' }}>{value}</span>
      {sub && <span className="text-[11.5px] text-gray-500 truncate" title={sub}>{sub}</span>}
    </div>
  )
}

function Fact({ k, children, sub }: { k: string; children: React.ReactNode; sub?: React.ReactNode }) {
  return (
    <div className="flex flex-col min-w-0">
      <span className="text-[11px] text-gray-500 truncate">{k}</span>
      <span className="text-[13px] text-gray-200 tabular-nums truncate">{children}</span>
      {sub && <span className="text-[11px] text-gray-500 truncate">{sub}</span>}
    </div>
  )
}

function GridCard({ g, selected, onSelect }: { g: Grid; selected: boolean; onSelect: () => void }) {
  const pct = g.used_pct ?? 0
  return (
    <div role="button" tabIndex={0} aria-pressed={selected} onClick={onSelect}
      onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onSelect() } }}
      className={clsx('text-left bg-gray-900 border rounded-xl px-4 py-3.5 flex flex-col gap-2.5 min-w-0 cursor-pointer transition-colors',
        selected ? 'border-brand-500/70' : 'border-gray-800 hover:border-gray-600')}>
      <div className="flex items-start justify-between gap-2 min-w-0">
        <div className="min-w-0">
          <div className="text-[15px] font-semibold text-gray-100 truncate">{g.label}</div>
          <div className="text-[11.5px] text-gray-500 truncate">
            {g.grid_type ?? 'StorageGRID'} · {g.sites.length > 1 ? g.sites.join(' + ') : '1 site'} · {g.storage_node_count ?? '—'} nodes
          </div>
        </div>
        {g.monitored_as ? (
          <button onClick={(e) => { e.stopPropagation(); openArray(g.monitored_as!) }}
            className="shrink-0 font-mono text-[12px] text-gray-300 hover:text-brand-400" title={`Open ${g.monitored_as}`}>
            {g.monitored_as}
          </button>
        ) : (
          <span className="shrink-0 text-[10.5px] px-1.5 py-px rounded border border-[#5a4a1c] text-[#fbb315]"
            title={g.in_inventory.length
              ? `ORBITS does not collect from this grid: ${g.in_inventory.join(', ')} ${g.in_inventory.length === 1 ? 'is' : 'are'} in the inventory but disabled`
              : 'ORBITS does not collect from this grid'}>
            not monitored
          </span>
        )}
      </div>

      <div className="flex flex-col gap-1">
        <div className="flex justify-between text-[12.5px]">
          <span className="text-gray-200 tabular-nums">{tb(g.used_tb)} <span className="text-gray-500">of {tb(g.total_tb)}</span></span>
          <span className="text-gray-300 tabular-nums">{pct.toFixed(0)}%</span>
        </div>
        <Meter pct={pct} color={meterColor(pct, 80, 90)} label={`${pct.toFixed(0)}% used`} />
      </div>

      <div className="grid grid-cols-2 gap-x-3 gap-y-2">
        <Fact k={g.license_tb != null ? `Licensed ${(g.license_tb / 1000).toLocaleString(undefined, { maximumFractionDigits: 2 })} PB` : 'Licensed'}
              sub={g.license_end ? `to ${monthYear(g.license_end)}` : undefined}>
          {g.license_used_pct != null ? `${g.license_used_pct.toFixed(0)}% used` : '—'}
        </Fact>
        <Fact k="Last 30 days" sub={g.full_date ? `full by ${monthYear(g.full_date)}` : 'not filling'}>
          {g.growth_tb != null ? tbSigned(g.growth_tb) : '—'}
        </Fact>
        <Fact k="Tenants · buckets">{g.tenants ?? '—'} · {g.buckets ?? '—'}</Fact>
        <Fact k="ILM backlog · lost">
          {g.ilm_awaiting != null ? compact.format(g.ilm_awaiting) : '—'} ·{' '}
          <span style={g.objects_lost ? { color: STATUS.critical.color } : undefined}>{g.objects_lost ?? '—'} lost</span>
        </Fact>
      </div>
      {g.stale && (
        <span className="text-[11.5px]" style={{ color: STATUS.warning.color }}>
          No capacity data since {g.collected_at ? fmtDateTime(g.collected_at, SHORT) : 'the last week'}
        </span>
      )}
    </div>
  )
}

function QuotaCell({ t, warn, crit }: { t: Tenant; warn: number; crit: number }) {
  if (t.quota_tb == null || t.quota_pct == null) return <span className="text-gray-500">No quota</span>
  return (
    <div className="flex flex-col gap-1 min-w-0">
      <div className="flex justify-between gap-2 text-[12.5px] tabular-nums">
        <span className="text-gray-300 truncate">of {tb(t.quota_tb)}</span>
        <span className={t.level === 'healthy' ? 'text-gray-200' : 'font-semibold text-gray-100'}>{t.quota_pct.toFixed(0)}%</span>
      </div>
      <Meter pct={t.quota_pct} color={meterColor(t.quota_pct, warn, crit)} height={5} label={`${t.quota_pct.toFixed(0)}% of quota`} />
    </div>
  )
}

/** StorageGRID grids, tenants and buckets, from the storage-ops platform's data. */
export default function ObjectStorage() {
  const [params, setParams] = useSearchParams()
  const [search, setSearch] = useState('')
  const [open, setOpen] = useState<Record<string, boolean>>({})
  const grid = params.get('grid')
  const problems = params.get('level') === 'problems'
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ['object-storage'], queryFn: objectStorageApi.get, staleTime: 5 * 60_000,
  })

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (v == null) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }

  const grids = data?.grids ?? []
  const tenants = data?.tenants ?? []
  const scoped = tenants.filter((t) => !grid || gridId(t.grid_key).toLowerCase() === grid.toLowerCase())
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase()
    return scoped.filter((t) =>
      (!problems || t.level === 'critical' || t.level === 'warning') &&
      (!q || [t.name, t.grid_label, ...t.buckets.map((b) => b.name)].some((s) => s.toLowerCase().includes(q))))
  }, [scoped, problems, search])

  const count = (lvl: TenantLevel) => scoped.filter((t) => t.level === lvl).length
  const nProblems = count('critical') + count('warning')
  const th = data?.thresholds
  const total = grids.reduce((s, g) => s + (g.total_tb ?? 0), 0)
  const used = grids.reduce((s, g) => s + (g.used_tb ?? 0), 0)
  const unmonitored = grids.filter((g) => !g.monitored_as)
  const soonest = grids.filter((g) => g.full_in_days != null).sort((a, b) => a.full_in_days! - b.full_in_days!)[0]
  const allProblems = tenants.filter((t) => t.level === 'critical' || t.level === 'warning')
  const fastest = [...tenants].filter((t) => (t.growth_tb ?? 0) > 0).sort((a, b) => (b.growth_tb ?? 0) - (a.growth_tb ?? 0))[0]

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Object storage</h1>
          <span className="text-[13px] text-gray-400">
            {data ? `${grids.length} StorageGRID grids · ${tenants.length} tenants` : 'StorageGRID grids, tenants and buckets'}
            {data?.as_of && <> · usage as of {fmtDateTime(data.as_of, SHORT)}</>}
          </span>
        </div>
        <div className="flex flex-wrap gap-2">
          <div role="group" aria-label="Status" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
            {([['all', 'All tenants', scoped.length], ['problems', 'Needs attention', nProblems]] as const).map(([k, label, n]) => (
              <button key={k} aria-pressed={(k === 'problems') === problems} onClick={() => setParam('level', k === 'all' ? null : k)}
                className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', (k === 'problems') === problems ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
                {label}<span className="ml-1.5 text-[11px] tabular-nums text-gray-500">{n}</span>
              </button>
            ))}
          </div>
        </div>
      </header>

      {isError ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Object storage data is unavailable: {apiErrorMessage(error)}</p>
      ) : isLoading || !data ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))' }}>
            <Tile label="Object data" value={tb(used)} sub={`of ${tb(total)} across ${grids.length} grids`} />
            <Tile label="Tenants over threshold" value={allProblems.length.toLocaleString()}
                  tone={allProblems.some((t) => t.level === 'critical') ? STATUS.critical.color : allProblems.length ? STATUS.warning.color : undefined}
                  sub={th ? `${th.quota_warn_pct}%+ of quota or full within ${th.full_warn_days} days` : undefined} />
            <Tile label="Fastest-growing tenant" value={fastest ? tbSigned(fastest.growth_tb) : '—'}
                  sub={fastest ? `${fastest.name} (${fastest.grid_label}), last ${th?.growth_days ?? 30} days` : 'no growth'} />
            <Tile label="First grid to fill" value={soonest ? monthYear(soonest.full_date) : '—'}
                  sub={soonest ? `${soonest.label} at ${tb(soonest.growth_per_day_tb)} a day` : 'no grid is filling'} />
            <Tile label="Not monitored by ORBITS" value={unmonitored.length.toLocaleString()}
                  tone={unmonitored.length ? STATUS.warning.color : undefined}
                  sub={unmonitored.length ? `${unmonitored.map((g) => g.label).join(', ')} (${tb(unmonitored.reduce((s, g) => s + (g.used_tb ?? 0), 0))} of data)` : 'every grid is collected'} />
          </section>

          <section aria-label="Grids" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fill, minmax(236px, 1fr))' }}>
            {grids.map((g) => (
              <GridCard key={g.key} g={g} selected={!!grid && gridId(g.key).toLowerCase() === grid.toLowerCase()}
                onSelect={() => setParam('grid', grid && gridId(g.key).toLowerCase() === grid.toLowerCase() ? null : gridId(g.key))} />
            ))}
          </section>

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[260px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search tenant or bucket"
                aria-label="Search tenants" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            {grid && (
              <button onClick={() => setParam('grid', null)}
                className="text-[12.5px] bg-[#1d2633] border border-[#2b3a50] text-gray-200 rounded-full px-2.5 py-1 hover:text-white">
                Grid: {grids.find((g) => gridId(g.key).toLowerCase() === grid.toLowerCase())?.label ?? grid} ✕
              </button>
            )}
          </div>

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] table-fixed text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="w-[12%] font-medium pb-2 pt-1 px-3">Status</th>
                    <th scope="col" className="w-[28%] font-medium pb-2 pt-1 px-3">Tenant</th>
                    <th scope="col" className="w-[11%] font-medium pb-2 pt-1 px-3 text-right">Used</th>
                    <th scope="col" className="w-[17%] font-medium pb-2 pt-1 px-3">Quota</th>
                    <th scope="col" className="w-[12%] font-medium pb-2 pt-1 px-3 text-right">{th?.growth_days ?? 30}-day change</th>
                    <th scope="col" className="w-[11%] font-medium pb-2 pt-1 px-3 text-right">Quota full</th>
                    <th scope="col" className="w-[9%] font-medium pb-2 pt-1 px-3 text-right">Objects</th>
                  </tr>
                </thead>
                <tbody>
                  {shown.length === 0 && (
                    <tr><td colSpan={7} className="text-center text-gray-400 py-8">
                      {problems && nProblems === 0 ? 'Every tenant is within its quota.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {shown.map((t) => {
                    const lv = LEVEL[t.level]
                    const id = `${t.grid_key}/${t.account_id}`
                    const isOpen = !!open[id]
                    return (
                      <Fragment key={id}>
                        <tr className="border-b border-[#1f242d] align-top cursor-pointer hover:bg-[#161b23]"
                          onClick={() => setOpen((o) => ({ ...o, [id]: !o[id] }))} aria-expanded={isOpen}>
                          <td className="px-3 py-2.5"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                          <td className="px-3 py-2.5 min-w-0">
                            <span className="flex items-center gap-1 min-w-0">
                              {isOpen ? <ChevronDown size={13} className="text-gray-500 shrink-0" /> : <ChevronRight size={13} className="text-gray-500 shrink-0" />}
                              <span className="text-gray-100 truncate" title={t.name}>{t.name}</span>
                            </span>
                            <span className="block pl-[17px] text-[11.5px] text-gray-500">
                              {t.grid_label} · {t.bucket_count} bucket{t.bucket_count === 1 ? '' : 's'}
                            </span>
                            {(t.level === 'critical' || t.level === 'warning') && (
                              <span className="block pl-[17px] text-[12px] mt-0.5" style={{ color: STATUS[lv.status].color }}>{t.reason}</span>
                            )}
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-200 whitespace-nowrap">{tb(t.used_tb)}</td>
                          <td className="px-3 py-2.5"><QuotaCell t={t} warn={th!.quota_warn_pct} crit={th!.quota_crit_pct} /></td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300 whitespace-nowrap">
                            {t.growth_tb == null ? <span className="text-gray-600">too new</span> : tbSigned(t.growth_tb)}
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums whitespace-nowrap text-gray-300"
                            title={t.full_date ? `At the last ${th?.growth_days ?? 30} days' rate (${tb(t.growth_per_day_tb)} a day)` : undefined}>
                            {t.full_in_days === 0 ? 'Full' : t.full_date ? monthYear(t.full_date) : <span className="text-gray-600">—</span>}
                          </td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300" title={t.objects.toLocaleString()}>{compact.format(t.objects)}</td>
                        </tr>
                        {isOpen && (
                          <tr className="border-b border-[#1f242d] bg-[#12161d]">
                            <td />
                            <td colSpan={6} className="px-3 py-2">
                              {t.buckets.length === 0 ? (
                                <span className="text-[12.5px] text-gray-500">No bucket usage reported.</span>
                              ) : (
                                <table className="w-full text-[12.5px]">
                                  <thead>
                                    <tr className="text-left text-[10.5px] uppercase tracking-[.04em] text-gray-500">
                                      <th className="font-medium py-1 pr-3">Bucket</th>
                                      <th className="font-medium py-1 px-3 text-right">Used</th>
                                      <th className="font-medium py-1 px-3 text-right">{th?.growth_days ?? 30}-day change</th>
                                      <th className="font-medium py-1 px-3 text-right">Objects</th>
                                      <th className="font-medium py-1 px-3">Versioning</th>
                                      <th className="font-medium py-1 pl-3">Region</th>
                                    </tr>
                                  </thead>
                                  <tbody>
                                    {t.buckets.map((b) => (
                                      <tr key={b.name} className="border-t border-[#1f242d]">
                                        <td className="py-1.5 pr-3 font-mono text-gray-200">{b.name}</td>
                                        <td className="py-1.5 px-3 text-right tabular-nums text-gray-200">{tb(b.used_tb)}</td>
                                        <td className="py-1.5 px-3 text-right tabular-nums text-gray-400">{b.growth_tb == null ? '—' : tbSigned(b.growth_tb)}</td>
                                        <td className="py-1.5 px-3 text-right tabular-nums text-gray-400" title={b.objects.toLocaleString()}>{compact.format(b.objects)}</td>
                                        <td className="py-1.5 px-3 text-gray-400">{b.versioning}</td>
                                        <td className="py-1.5 pl-3 text-gray-500">{b.region ?? '—'}</td>
                                      </tr>
                                    ))}
                                  </tbody>
                                </table>
                              )}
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

          {th && (
            <p className="text-xs text-gray-500">
              A tenant is Critical at {th.quota_crit_pct}% of its quota or when the last {th.growth_days} days' trend fills it within
              {' '}{th.full_crit_days} days; Warning at {th.quota_warn_pct}% or within {th.full_warn_days} days. Tenants without a quota
              (the Commvault backup targets and the FabricPool tiers) are not rated; their grid's fill date is on its card.
              {' '}From the storage-ops collection platform: tenant and bucket usage hourly, grid capacity daily.
            </p>
          )}
        </>
      )}
    </div>
  )
}
