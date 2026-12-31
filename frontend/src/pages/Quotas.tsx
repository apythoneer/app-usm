import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import { clsx } from 'clsx'
import { quotasApi, type Quota, type QuotaFilter, type QuotaLevel } from '@/api/quotas'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { Meter, STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { formatTB as tb, formatTBSigned as tbSigned, vendorName } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const
const PAGE = 200

const LEVEL: Record<QuotaLevel, { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'Critical' },
  warning: { status: 'warning', label: 'Warning' },
  healthy: { status: 'good', label: 'OK' },
  soft: { status: 'neutral', label: 'Soft limit' },
}

const FILTERS: [QuotaFilter, string][] = [
  ['problems', 'Needs attention'], ['limited', 'Hard limit'], ['soft', 'Soft limit only'], ['all', 'All'],
]

function monthYear(d: string | null): string {
  if (!d) return '—'
  const [y, m] = d.split('-').map(Number)
  return new Date(y, m - 1, 1).toLocaleDateString([], { month: 'short', year: 'numeric' })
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

function LimitCell({ q, warn, crit }: { q: Quota; warn: number; crit: number }) {
  if (q.hard_tb == null || q.pct == null) {
    return (
      <span className="text-[12.5px] text-gray-400">
        Soft {tb(q.soft_tb)}{q.soft_pct != null && <span className="text-gray-500"> · {Math.round(q.soft_pct).toLocaleString()}%</span>}
      </span>
    )
  }
  const color = q.pct >= crit ? STATUS.critical.fill : q.pct >= warn ? STATUS.warning.fill : '#338ced'
  return (
    <div className="flex flex-col gap-1 min-w-0">
      <div className="flex justify-between gap-2 text-[12.5px] tabular-nums">
        <span className="text-gray-300 truncate">of {tb(q.hard_tb)}</span>
        <span className={q.level === 'healthy' ? 'text-gray-200' : 'font-semibold text-gray-100'}>{q.pct.toFixed(0)}%</span>
      </div>
      <Meter pct={q.pct} color={color} height={5} label={`${q.pct.toFixed(0)}% of the hard limit`} />
    </div>
  )
}

/** NAS tree quotas (ONTAP qtrees, Unity trees), worst first. */
export default function Quotas() {
  const [params, setParams] = useSearchParams()
  const level = (params.get('level') as QuotaFilter) || 'problems'
  const system = params.get('system')
  const [search, setSearch] = useState('')
  const [q, setQ] = useState('')
  const [limit, setLimit] = useState(PAGE)
  useEffect(() => { const t = setTimeout(() => setQ(search.trim()), 300); return () => clearTimeout(t) }, [search])
  useEffect(() => setLimit(PAGE), [level, system, q])

  const summaryQ = useQuery({ queryKey: ['quota-summary'], queryFn: quotasApi.summary, staleTime: 5 * 60_000 })
  const listQ = useQuery({
    queryKey: ['quotas', level, system, q, limit],
    queryFn: () => quotasApi.list({ level, system, q, limit }),
    staleTime: 5 * 60_000,
    placeholderData: keepPreviousData,
  })

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (v == null) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }

  const s = summaryQ.data
  const th = s?.thresholds
  const c = s?.counts
  const items = listQ.data?.items ?? []
  const total = listQ.data?.total ?? 0
  const limited = c ? c.critical + c.warning + c.healthy : 0
  const asOf = s?.systems.map((x) => x.collected_at).filter(Boolean).sort().slice(-1)[0]
  const sys = s?.systems.find((x) => x.name === system || x.orbits_arrays.includes(system ?? ''))
  const fullSoon = s?.soonest
  const error = summaryQ.error ?? listQ.error

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">NAS quotas</h1>
          <span className="text-[13px] text-gray-400">
            {s ? `${(limited + (c?.soft ?? 0)).toLocaleString()} tree quotas on ${s.systems.length} NetApp and Dell Unity systems` : 'Tree quotas on NetApp and Dell Unity'}
            {asOf && <> · data as of {fmtDateTime(asOf, SHORT)}</>}
          </span>
        </div>
        <div role="group" aria-label="Show" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {FILTERS.map(([k, label]) => (
            <button key={k} aria-pressed={level === k} onClick={() => setParam('level', k === 'problems' ? null : k)}
              className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', level === k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
              {label}
              {c && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">
                {k === 'problems' ? c.critical + c.warning : k === 'limited' ? limited : k === 'soft' ? c.soft : limited + c.soft}
              </span>}
            </button>
          ))}
        </div>
      </header>

      {error ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Quota data is unavailable: {apiErrorMessage(error)}</p>
      ) : !s ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))' }}>
            <Tile label="Quotas with a hard limit" value={limited.toLocaleString()} sub={`${c!.not_listed.toLocaleString()} more track usage only (not listed)`} />
            <Tile label="Critical" value={c!.critical.toLocaleString()} tone={c!.critical ? STATUS.critical.color : undefined}
                  sub={`${th!.crit_pct}%+ of the limit or full within ${th!.full_crit_days} days`} />
            <Tile label="Warning" value={c!.warning.toLocaleString()} tone={c!.warning ? STATUS.warning.color : undefined}
                  sub={`${th!.warn_pct}%+ or full within ${th!.full_warn_days} days`} />
            <Tile label="Filling fastest" value={fullSoon ? `${fullSoon.full_in_days} days` : '—'}
                  sub={fullSoon ? `${fullSoon.name} on ${fullSoon.system}` : 'nothing fills soon'} />
            <Tile label="Over a soft limit" value={c!.soft_over.toLocaleString()} sub="soft limits only notify; not rated" />
          </section>

          <section aria-label="Systems" className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[640px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th className="font-medium pb-2 pt-1 px-3">System</th>
                    <th className="font-medium pb-2 pt-1 px-3 text-right">Quotas</th>
                    <th className="font-medium pb-2 pt-1 px-3 text-right">Critical</th>
                    <th className="font-medium pb-2 pt-1 px-3 text-right">Warning</th>
                    <th className="font-medium pb-2 pt-1 px-3 text-right">Over soft limit</th>
                    <th className="font-medium pb-2 pt-1 px-3">Monitored array</th>
                  </tr>
                </thead>
                <tbody>
                  {s.systems.map((x) => {
                    const on = sys?.key === x.key
                    return (
                      <tr key={x.key} onClick={() => setParam('system', on ? null : x.name)} aria-selected={on}
                        className={clsx('border-b border-[#1f242d] last:border-0 cursor-pointer', on ? 'bg-[#1d2633]' : 'hover:bg-[#161b23]')}>
                        <td className="px-3 py-2">
                          <span className="font-mono text-gray-100">{x.name}</span>
                          <span className="ml-2 text-[11.5px] text-gray-500">{vendorName(x.vendor)}</span>
                        </td>
                        <td className="px-3 py-2 text-right tabular-nums text-gray-300">{x.quotas.toLocaleString()}</td>
                        <td className="px-3 py-2 text-right tabular-nums" style={{ color: x.critical ? STATUS.critical.color : '#6b7280' }}>{x.critical}</td>
                        <td className="px-3 py-2 text-right tabular-nums" style={{ color: x.warning ? STATUS.warning.color : '#6b7280' }}>{x.warning}</td>
                        <td className="px-3 py-2 text-right tabular-nums text-gray-400">{x.soft_over || '—'}</td>
                        <td className="px-3 py-2">
                          {x.orbits_array
                            ? <button onClick={(e) => { e.stopPropagation(); openArray(x.orbits_array!) }} className="font-mono text-[12.5px] text-gray-300 hover:text-brand-400">{x.orbits_array}</button>
                            : <span className="text-gray-600">not monitored</span>}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[280px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search qtree, SVM, volume or path"
                aria-label="Search quotas" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            {system && (
              <button onClick={() => setParam('system', null)}
                className="text-[12.5px] bg-[#1d2633] border border-[#2b3a50] text-gray-200 rounded-full px-2.5 py-1 hover:text-white">
                System: <span className="font-mono">{sys?.name ?? system}</span> ✕
              </button>
            )}
            <span className="text-[12px] text-gray-500 ml-auto">{total.toLocaleString()} quota{total === 1 ? '' : 's'}</span>
          </div>

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[920px] table-fixed text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="w-[11%] font-medium pb-2 pt-1 px-3">Status</th>
                    <th scope="col" className="w-[30%] font-medium pb-2 pt-1 px-3">Quota</th>
                    <th scope="col" className="w-[10%] font-medium pb-2 pt-1 px-3 text-right">Used</th>
                    <th scope="col" className="w-[18%] font-medium pb-2 pt-1 px-3">Limit</th>
                    <th scope="col" className="w-[12%] font-medium pb-2 pt-1 px-3 text-right">{th!.growth_days}-day change</th>
                    <th scope="col" className="w-[10%] font-medium pb-2 pt-1 px-3 text-right">Full by</th>
                    <th scope="col" className="w-[9%] font-medium pb-2 pt-1 px-3 text-right">Files</th>
                  </tr>
                </thead>
                <tbody>
                  {listQ.isLoading && <tr><td colSpan={7} className="text-center text-gray-500 py-8">Loading…</td></tr>}
                  {!listQ.isLoading && items.length === 0 && (
                    <tr><td colSpan={7} className="text-center text-gray-400 py-8">
                      {level === 'problems' && !q && !system ? 'Every quota is within its limit.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {items.map((x) => {
                    const lv = LEVEL[x.level]
                    const flagged = x.level === 'critical' || x.level === 'warning' || (x.level === 'soft' && x.reason.startsWith('Over'))
                    return (
                      <tr key={x.id} className="border-b border-[#1f242d] last:border-0 align-top">
                        <td className="px-3 py-2.5"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                        <td className="px-3 py-2.5 min-w-0">
                          <span className="block font-mono text-gray-100 truncate" title={x.name}>{x.name}</span>
                          <span className="block text-[11.5px] text-gray-500 truncate" title={`${x.container ?? ''} on ${x.system}`}>
                            {x.container} · {x.system}
                          </span>
                          {flagged && (
                            <span className="block text-[12px] mt-0.5" style={{ color: x.level === 'soft' ? '#a1a9b6' : STATUS[lv.status].color }}>{x.reason}</span>
                          )}
                        </td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-200 whitespace-nowrap">{tb(x.used_tb)}</td>
                        <td className="px-3 py-2.5"><LimitCell q={x} warn={th!.warn_pct} crit={th!.crit_pct} /></td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-300 whitespace-nowrap">
                          {x.growth_tb == null ? <span className="text-gray-600">too new</span> : tbSigned(x.growth_tb)}
                        </td>
                        <td className="px-3 py-2.5 text-right tabular-nums whitespace-nowrap text-gray-300"
                          title={x.full_date ? `At the last ${th!.growth_days} days' rate (${tb(x.growth_per_day_tb)} a day)` : undefined}>
                          {x.full_in_days === 0 ? 'Full' : x.full_date ? monthYear(x.full_date) : <span className="text-gray-600">—</span>}
                        </td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-400 whitespace-nowrap"
                          title={x.files_hard ? `${(x.files_used ?? 0).toLocaleString()} of ${x.files_hard.toLocaleString()} files` : undefined}>
                          {x.files_pct != null ? `${x.files_pct.toFixed(0)}%` : '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            {items.length < total && (
              <div className="flex justify-center py-3">
                <button onClick={() => setLimit((n) => n + PAGE)} disabled={listQ.isFetching}
                  className="text-[12.5px] text-gray-300 border border-gray-700 rounded-lg px-3 py-1.5 hover:border-gray-500 disabled:opacity-50">
                  {listQ.isFetching ? 'Loading…' : `Show ${Math.min(PAGE, total - items.length)} more of ${(total - items.length).toLocaleString()}`}
                </button>
              </div>
            )}
          </div>

          <p className="text-xs text-gray-500">
            Tree quotas only (ONTAP qtrees and Dell Unity trees); user and group quotas are not shown. A quota is Critical at
            {' '}{th!.crit_pct}% of its hard limit, or when the last {th!.growth_days} days' change fills it within {th!.full_crit_days} days;
            {' '}Warning at {th!.warn_pct}% or within {th!.full_warn_days} days. File-count limits are rated the same way. Soft limits only
            {' '}send a notification and many are set far below what the share holds, so they are listed but not rated. From the
            {' '}storage-ops collection platform, loaded daily.
          </p>
        </>
      )}
    </div>
  )
}
