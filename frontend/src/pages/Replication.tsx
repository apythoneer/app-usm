import { useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ArrowRight, Search, X } from 'lucide-react'
import { clsx } from 'clsx'
import { replicationApi, fmtLag, type ReplicationItem, type ReplicationLevel } from '@/api/replication'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { StatusLabel, type StatusKey } from '@/components/overview/ui'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const

const VENDOR: Record<string, string> = { oracle: 'Oracle ZFS', pure: 'Pure', hpe: 'HPE' }
const LEVEL: Record<ReplicationLevel, { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'Critical' },
  warning: { status: 'warning', label: 'Warning' },
  healthy: { status: 'good', label: 'In sync' },
}

function ArrayName({ name, monitored }: { name: string | null; monitored: boolean | null }) {
  if (!name) return <span className="text-gray-600">unknown</span>
  return (
    <span className="inline-flex items-center gap-1.5 min-w-0">
      {monitored
        ? <button onClick={(e) => { e.stopPropagation(); openArray(name) }} className="font-mono text-gray-100 hover:text-brand-400 truncate" title={`Open ${name}`}>{name}</button>
        : <span className="font-mono text-gray-300 truncate">{name}</span>}
      {monitored !== true && (
        <span className="shrink-0 text-[10px] px-1.5 py-px rounded border border-gray-700 text-gray-500"
              title={monitored === false ? 'This array is disabled in ORBITS, so ORBITS does not collect from it' : 'Not an ORBITS array'}>
          {monitored === false ? 'not monitored' : 'external'}
        </span>
      )}
    </span>
  )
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

/** Replication health: ZFS projects, Pure pod replica links and HPE Remote Copy groups, worst first. */
export default function Replication() {
  const [params, setParams] = useSearchParams()
  const [search, setSearch] = useState('')
  const vendor = params.get('vendor') ?? 'all'
  const problems = params.get('level') === 'problems'
  const arrayFilter = params.get('array')
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ['replication'], queryFn: replicationApi.list, staleTime: 5 * 60_000,
  })

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (v == null) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }

  const items = data?.items ?? []
  const inArray = (i: ReplicationItem) => !arrayFilter ||
    [i.source, i.target].some((n) => n?.toLowerCase() === arrayFilter.toLowerCase())
  const scoped = items.filter(inArray)
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase()
    return scoped.filter((i) =>
      (vendor === 'all' || i.vendor === vendor) &&
      (!problems || i.level !== 'healthy') &&
      (!q || [i.source, i.target, i.name, i.target_name, i.kind].some((s) => s?.toLowerCase().includes(q))))
  }, [scoped, vendor, problems, search])

  const count = (lvl: ReplicationLevel) => scoped.filter((i) => i.level === lvl).length
  const byVendor = (v: string) => scoped.filter((i) => i.vendor === v).length
  const worst = scoped.filter((i) => i.level !== 'healthy').sort((a, b) => (b.lag_seconds ?? 0) - (a.lag_seconds ?? 0))[0]
  const healthyMax = Math.max(0, ...scoped.filter((i) => i.level === 'healthy').map((i) => i.lag_seconds ?? 0))
  const failed = data ? Object.entries(data.sources).filter(([, v]) => v !== 'ok').map(([k]) => VENDOR[k === 'zfs' ? 'oracle' : k] ?? k) : []
  const asOf = data ? Object.values(data.as_of).sort()[0] : undefined
  const nProblems = count('critical') + count('warning')

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Replication</h1>
          <span className="text-[13px] text-gray-400">
            {data ? `${scoped.length} relationships across Oracle ZFS, Pure and HPE arrays` : 'Replication relationships'}
            {asOf && <> · data as of {fmtDateTime(asOf, SHORT)}</>}
          </span>
        </div>
        <div className="flex flex-wrap gap-2">
          <div role="group" aria-label="Status" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
            {([['all', 'All', scoped.length], ['problems', 'Needs attention', nProblems]] as const).map(([k, label, n]) => (
              <button key={k} aria-pressed={(k === 'problems') === problems} onClick={() => setParam('level', k === 'all' ? null : k)}
                className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', (k === 'problems') === problems ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
                {label}<span className="ml-1.5 text-[11px] tabular-nums text-gray-500">{n}</span>
              </button>
            ))}
          </div>
          <div role="group" aria-label="Vendor" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
            {(['all', 'oracle', 'pure', 'hpe'] as const).map((v) => (
              <button key={v} aria-pressed={vendor === v} onClick={() => setParam('vendor', v === 'all' ? null : v)}
                className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', vendor === v ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
                {v === 'all' ? 'All vendors' : VENDOR[v]}
                {v !== 'all' && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">{byVendor(v)}</span>}
              </button>
            ))}
          </div>
        </div>
      </header>

      <div className="flex flex-wrap items-center gap-2">
        <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[260px]">
          <Search size={14} aria-hidden />
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search array, project, pod or group"
            aria-label="Search replication" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
        </label>
        {arrayFilter && (
          <span className="inline-flex items-center gap-1.5 text-[12.5px] bg-[#1d2633] border border-[#2b3a50] text-gray-200 rounded-full pl-2.5 pr-1.5 py-1">
            Array: <span className="font-mono">{arrayFilter}</span>
            <button onClick={() => setParam('array', null)} className="text-gray-400 hover:text-gray-100" aria-label="Clear array filter"><X size={13} /></button>
          </span>
        )}
      </div>

      {isError ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Replication data is unavailable: {apiErrorMessage(error)}</p>
      ) : isLoading || !data ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))' }}>
            <Tile label="Relationships" value={scoped.length.toLocaleString()}
                  sub={`${byVendor('oracle')} ZFS · ${byVendor('pure')} Pure · ${byVendor('hpe')} HPE`} />
            <Tile label="Critical" value={count('critical').toLocaleString()} tone={count('critical') ? '#f06a6b' : undefined}
                  sub={`failed or ${data.thresholds.crit_hours} h+ behind`} />
            <Tile label="Warning" value={count('warning').toLocaleString()} tone={count('warning') ? '#fbb315' : undefined}
                  sub={`paused or ${data.thresholds.warn_hours} h+ behind`} />
            <Tile label="In sync" value={count('healthy').toLocaleString()} tone={count('healthy') ? '#53c556' : undefined}
                  sub={`longest lag ${fmtLag(healthyMax)}`} />
            <Tile label="Furthest behind" value={worst?.lag_seconds != null ? fmtLag(worst.lag_seconds) : '—'}
                  sub={worst ? `${worst.name ?? worst.kind} on ${worst.source ?? 'unknown'}` : 'nothing behind'} />
          </section>

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[900px] table-fixed text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="w-[10%] font-medium pb-2 pt-1 px-3">Status</th>
                    <th scope="col" className="w-[25%] font-medium pb-2 pt-1 px-3">Source → target array</th>
                    <th scope="col" className="w-[29%] font-medium pb-2 pt-1 px-3">What replicates</th>
                    <th scope="col" className="w-[13%] font-medium pb-2 pt-1 px-3">Mode</th>
                    <th scope="col" className="w-[8%] font-medium pb-2 pt-1 px-3 text-right">Behind</th>
                    <th scope="col" className="w-[15%] font-medium pb-2 pt-1 px-3 text-right">Last synced</th>
                  </tr>
                </thead>
                <tbody>
                  {shown.length === 0 && (
                    <tr><td colSpan={6} className="text-center text-gray-400 py-8">
                      {problems && nProblems === 0 ? 'Every relationship is in sync.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {shown.map((i, n) => {
                    const lv = LEVEL[i.level]
                    return (
                      <tr key={`${i.vendor}-${i.source}-${i.name}-${n}`} className="border-b border-[#1f242d] last:border-0 align-top">
                        <td className="px-3 py-2.5"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                        <td className="px-3 py-2.5">
                          <span className="flex items-center gap-1.5 min-w-0 flex-wrap">
                            <ArrayName name={i.source} monitored={i.source_monitored} />
                            <ArrowRight size={12} className="text-gray-600 shrink-0" aria-hidden />
                            <ArrayName name={i.target} monitored={i.target_monitored} />
                          </span>
                          <span className="block text-[11.5px] text-gray-500">{VENDOR[i.vendor]}</span>
                        </td>
                        <td className="px-3 py-2.5 min-w-0">
                          <span className="block text-gray-100 truncate" title={[i.name, i.target_name].filter(Boolean).join(' → ')}>
                            {i.name}{i.target_name && <span className="text-gray-500"> → {i.target_name}</span>}
                          </span>
                          <span className="block text-[11.5px] text-gray-500">
                            {i.kind}{i.volumes != null && ` · ${i.volumes} volume${i.volumes === 1 ? '' : 's'}`}{i.state && ` · ${i.state}`}
                          </span>
                          {i.level !== 'healthy' && (
                            <span className="block text-[12px] mt-0.5" style={{ color: i.level === 'critical' ? '#f06a6b' : '#fbb315' }}>{i.reason}</span>
                          )}
                        </td>
                        <td className="px-3 py-2.5 text-gray-300">{i.mode}</td>
                        <td className={clsx('px-3 py-2.5 text-right tabular-nums whitespace-nowrap', i.level === 'healthy' ? 'text-gray-300' : 'font-semibold text-gray-100')}>
                          {fmtLag(i.lag_seconds)}
                        </td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-300 whitespace-nowrap" title={i.last_sync ? fmtDateTime(i.last_sync) : undefined}>
                          {i.last_sync ? fmtDateTime(i.last_sync, SHORT) : '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
          </div>

          <p className="text-xs text-gray-500">
            Critical when the last update failed, the target is offline, the relationship is stopped, or the replica is
            {' '}{data.thresholds.crit_hours} h or more behind; Warning when paused or {data.thresholds.warn_hours} h behind.
            {' '}From the storage-ops collection platform, loaded daily
            {Object.keys(data.as_of).length > 0 && <> ({Object.entries(data.as_of).map(([v, t]) => `${VENDOR[v] ?? v} ${fmtDateTime(t, SHORT)}`).join(', ')})</>}.
            {failed.length > 0 && <span className="text-[#fbb315]"> Not available right now: {failed.join(', ')}.</span>}
          </p>
        </>
      )}
    </div>
  )
}
