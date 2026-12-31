import { useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ReferenceLine, ResponsiveContainer,
} from 'recharts'
import { ExternalLink } from 'lucide-react'
import { clsx } from 'clsx'
import { backupApi, type BackupInsights, type ClientCmdb, type DiskLibrary } from '@/api/backup'
import ErrorState from '@/components/common/ErrorState'
import { Meter, STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { AppList, CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import { formatTB as tb } from '@/utils/formatters'

const LINE = '#2A78D6'
const tooltipStyle = {
  contentStyle: { background: '#111827', border: '1px solid #374151', borderRadius: 8, fontSize: 12 },
  itemStyle: { color: '#e5e7eb' },
  labelStyle: { color: '#9ca3af' },
}
const RANGES = [{ k: 90, label: '90 days' }, { k: 365, label: '1 year' }, { k: 0, label: 'All' }]
const LEVEL: Record<DiskLibrary['level'], { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'Critical' },
  warning: { status: 'warning', label: 'Warning' },
  ok: { status: 'good', label: 'OK' },
}
const fmtMonth = (iso: string | null | undefined) =>
  iso ? new Date(iso + 'T00:00:00Z').toLocaleDateString('en-US', { month: 'short', year: 'numeric', timeZone: 'UTC' }) : '—'
const signed = (v: number | null | undefined) => (v == null ? '—' : `${v > 0 ? '+' : v < 0 ? '−' : ''}${tb(Math.abs(v))}`)

function Kpi({ label, value, sub }: { label: string; value: string; sub?: string }) {
  return (
    <div className="card flex flex-col gap-1 min-w-0">
      <span className="text-xs text-gray-400">{label}</span>
      <span className="text-xl font-semibold tabular-nums text-gray-100 whitespace-nowrap">{value}</span>
      {sub && <span className="text-[11.5px] text-gray-500 truncate" title={sub}>{sub}</span>}
    </div>
  )
}

function Cmdb({ c }: { c: ClientCmdb | null }) {
  if (!c) return <span className="text-[12px] text-gray-600">no CMDB match</span>
  return <>{c.apps.length ? <AppList apps={c.apps} /> : <EnvBadge env={c.environment} />}<CmdbFlags p={c} /></>
}

function IncidentLink({ number, url }: { number: string; url: string | null }) {
  if (!url) return <span className="font-mono text-gray-300">{number}</span>
  return (
    <a href={url} target="_blank" rel="noopener noreferrer"
       className="inline-flex items-center gap-1 font-mono text-brand-400 hover:underline">
      {number}<ExternalLink size={11} aria-hidden />
    </a>
  )
}

function SuccessChart({ s }: { s: NonNullable<BackupInsights['success']> }) {
  const [range, setRange] = useState(365)
  const series = useMemo(() => {
    const pts = s.series.filter((p) => p.success_rate != null)
      .map((p) => ({ t: Date.parse(p.date + 'T00:00:00Z'), v: p.success_rate as number, f: p.failed, c: p.completed }))
    return range ? pts.slice(-range) : pts
  }, [s, range])
  const first = series[0]?.t ?? 0, last = series[series.length - 1]?.t ?? 0
  const long = last - first > 200 * 86400_000
  const yMin = Math.max(0, Math.floor(Math.min(...series.map((p) => p.v), 100) / 5) * 5)
  // Ticks on month starts: every month, every 2 over a year, every quarter beyond that.
  const ticks = useMemo(() => {
    const out: number[] = []
    const span = (last - first) / (30 * 86400_000)
    const step = span > 15 ? 3 : span > 7 ? 2 : 1
    const d = new Date(first)
    let m = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 1))
    while (m.getTime() <= last) {
      if (m.getUTCMonth() % step === 0) out.push(m.getTime())
      m = new Date(Date.UTC(m.getUTCFullYear(), m.getUTCMonth() + 1, 1))
    }
    return out
  }, [first, last])
  return (
    <div className="card">
      <div className="flex flex-wrap items-baseline justify-between gap-2 mb-2">
        <h3 className="text-sm font-semibold text-gray-300">Daily job success rate</h3>
        <div className="flex items-center gap-3">
          <span className="text-xs text-gray-500">dashed line = last 30 days' average</span>
          <div role="group" aria-label="Range" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[12px]">
            {RANGES.map((r) => (
              <button key={r.k} aria-pressed={range === r.k} onClick={() => setRange(r.k)}
                className={clsx('px-2.5 py-1 rounded-md', range === r.k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
                {r.label}
              </button>
            ))}
          </div>
        </div>
      </div>
      <ResponsiveContainer width="100%" height={230}>
        <LineChart data={series} margin={{ top: 8, right: 12, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="#1f2937" vertical={false} />
          <XAxis dataKey="t" type="number" scale="time" domain={['dataMin', 'dataMax']} stroke="#374151" ticks={ticks} interval="preserveStartEnd"
                 tick={{ fill: '#9ca3af', fontSize: 11 }}
                 tickFormatter={(t: number) => new Date(t).toLocaleDateString('en-US', long ? { month: 'short', year: '2-digit', timeZone: 'UTC' } : { month: 'short', timeZone: 'UTC' })} />
          <YAxis domain={[yMin, 100]} ticks={Array.from({ length: Math.floor((100 - yMin) / (100 - yMin > 20 ? 10 : 5)) + 1 }, (_, i) => 100 - i * (100 - yMin > 20 ? 10 : 5)).reverse()} tickFormatter={(v: number) => `${v.toFixed(0)}%`} allowDecimals={false}
                 tick={{ fill: '#9ca3af', fontSize: 11 }} stroke="#374151" width={44} />
          <Tooltip {...tooltipStyle}
                   labelFormatter={(t) => new Date(Number(t)).toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })}
                   formatter={(v: number, _n, item) => {
                     const p = item?.payload as { f?: number; c?: number }
                     return [`${v.toFixed(2)}% · ${(p?.c ?? 0).toLocaleString()} completed, ${(p?.f ?? 0).toLocaleString()} failed`, 'Success rate']
                   }} />
          {s.avg_30d != null && <ReferenceLine y={s.avg_30d} stroke="#6b7280" strokeDasharray="5 4" />}
          <Line type="monotone" dataKey="v" stroke={LINE} strokeWidth={2} dot={false} activeDot={{ r: 4 }} isAnimationActive={false} />
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}

function Spark({ pts }: { pts: { month: string; used_tb: number }[] }) {
  const max = Math.max(...pts.map((p) => p.used_tb), 1)
  const w = 96, h = 24
  const d = pts.map((p, i) => `${i ? 'L' : 'M'}${(i / Math.max(pts.length - 1, 1)) * w},${h - (p.used_tb / max) * (h - 2) - 1}`).join(' ')
  return (
    <svg width={w} height={h} role="img" aria-label={`Consumed space by month: ${pts.map((p) => `${fmtMonth(p.month)} ${tb(p.used_tb)}`).join(', ')}`}>
      <path d={d} fill="none" stroke={LINE} strokeWidth={1.5} />
    </svg>
  )
}

/** Backup trends: multi-year success rate, disk library capacity, repeat failures, incidents, licences. */
export default function BackupTrends() {
  const { data: d, error, isLoading, refetch } = useQuery({
    queryKey: ['backup', 'insights'], queryFn: backupApi.insights, staleTime: 10 * 60_000, retry: false,
  })
  // ?focus=failing|libraries (from Overview's Needs attention) scrolls to that table once loaded.
  const [params] = useSearchParams()
  const focus = params.get('focus')
  useEffect(() => {
    if (!d || !focus) return
    // wait for the chart above to size itself, or the target moves after the scroll
    const t = window.setTimeout(() => document.getElementById(`bk-${focus}`)?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 400)
    return () => window.clearTimeout(t)
  }, [d, focus])
  if (error) return <ErrorState what="backup trends" error={error} onRetry={() => refetch()} />
  if (isLoading || !d) return <p className="text-sm text-gray-500">Loading…</p>

  const s = d.success, lib = d.libraries, lic = d.licenses
  const fail = d.failing_3_days ?? [], inc = d.incidents ?? []
  const years = Object.entries(s?.by_year ?? {})
  const unavailable = Object.entries(d.sources).filter(([, v]) => v !== 'ok').map(([k]) => k.replace(/_/g, ' '))
  const th = d.thresholds
  const libFlag = (lib?.items ?? []).filter((x) => x.level !== 'ok').length
  const growing = (lib?.items ?? []).filter((x) => (x.trend_tb_per_month ?? 0) > 0).length
  const soxFail = fail.filter((x) => x.cmdb?.sox).length
  const noInc = fail.filter((x) => !x.incidents.length).length

  return (
    <div className="space-y-4">
      {unavailable.length > 0 && (
        <p className="text-[12.5px] text-[#fbb315]">Not available right now: {unavailable.join(', ')}.</p>
      )}

      <div className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))' }}>
        <Kpi label="Success rate, last 30 days" value={s?.avg_30d != null ? `${s.avg_30d.toFixed(2)}%` : '—'}
             sub={s?.avg_prev_30d != null ? `${(s.avg_30d! - s.avg_prev_30d) >= 0 ? '+' : '−'}${Math.abs(s.avg_30d! - s.avg_prev_30d).toFixed(2)} pts on the 30 days before` : undefined} />
        <Kpi label="Yearly average" value={years.length ? `${years[years.length - 1][1].toFixed(2)}%` : '—'}
             sub={years.length > 1 ? years.slice(0, -1).map(([y, v]) => `${y} ${v.toFixed(2)}%`).join(' · ') : undefined} />
        <Kpi label="Disk libraries used" value={lib?.used_pct != null ? `${lib.used_pct.toFixed(0)}%` : '—'}
             sub={lib ? `${tb(lib.used_tb)} of ${tb(lib.total_tb)} · ${growing} of ${lib.items.length} growing` : undefined} />
        <Kpi label="Failing 3 days running" value={fail.length.toLocaleString()}
             sub={[soxFail && `${soxFail} on SOX systems`, noInc && `${noInc} without an incident`].filter(Boolean).join(' · ') || 'subclients'} />
        <Kpi label="Backup incidents" value={inc.length.toLocaleString()} sub="raised in ServiceNow by the pipeline" />
      </div>

      {s && s.series.length > 0 && <SuccessChart s={s} />}

      {lib && (
        <section id="bk-libraries" className="card scroll-mt-4" aria-label="Disk libraries">
          <div className="flex flex-wrap items-baseline justify-between gap-2 mb-2">
            <h3 className="text-sm font-semibold text-gray-300">Disk libraries</h3>
            <span className="text-xs text-gray-500">
              {fmtMonth(lib.month)} · {libFlag ? `${libFlag} need attention` : 'none near full'} · trend over the last {th.trend_months} months
            </span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-[13px]">
              <thead>
                <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                  <th className="font-medium pb-2 px-3">Status</th>
                  <th className="font-medium pb-2 px-3">Library</th>
                  <th className="font-medium pb-2 px-3">Used</th>
                  <th className="font-medium pb-2 px-3">Last 12 months</th>
                  <th className="font-medium pb-2 px-3 text-right">Trend</th>
                  <th className="font-medium pb-2 px-3">Forecast</th>
                </tr>
              </thead>
              <tbody>
                {lib.items.map((x) => {
                  const lv = LEVEL[x.level]
                  const pct = x.used_pct ?? 0
                  return (
                    <tr key={x.name} className="border-b border-[#1f242d] last:border-0">
                      <td className="px-3 py-2.5"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                      <td className="px-3 py-2.5 font-mono text-gray-100">{x.name.replace(/^DiskLib_/, '')}</td>
                      <td className="px-3 py-2.5">
                        <div className="flex flex-col gap-1 min-w-[170px]">
                          <div className="flex justify-between gap-2 text-[12.5px] tabular-nums">
                            <span className="text-gray-400">{tb(x.used_tb)} of {tb(x.total_tb)}</span>
                            <span className="text-gray-100">{pct.toFixed(0)}%</span>
                          </div>
                          <Meter pct={pct} tick={th.library_warn_pct} height={5}
                                 color={x.level === 'ok' ? LINE : STATUS[lv.status].fill}
                                 label={`${pct.toFixed(0)}% of ${x.name} used`} />
                        </div>
                      </td>
                      <td className="px-3 py-2.5"><Spark pts={x.series.slice(-12)} /></td>
                      <td className="px-3 py-2.5 text-right tabular-nums text-gray-300 whitespace-nowrap">
                        {x.trend_tb_per_month == null ? '—' : `${signed(x.trend_tb_per_month)} / month`}
                      </td>
                      <td className="px-3 py-2.5 text-gray-300" style={x.level !== 'ok' ? { color: STATUS[lv.status].color } : undefined}>
                        {x.full_in_months != null ? x.reason : 'Not filling'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
          {lib.retired.length > 0 && (
            <p className="text-[11.5px] text-gray-500 mt-2 px-3">
              No longer reported: {lib.retired.map((r) => `${r.name.replace(/^DiskLib_/, '')} (last ${fmtMonth(r.last_month)})`).join(', ')}.
            </p>
          )}
        </section>
      )}

      <div className="grid gap-4" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(460px, 1fr))' }}>
        <section id="bk-failing" className="card min-w-0 scroll-mt-4" aria-label="Failing three days running">
          <h3 className="text-sm font-semibold text-gray-300 mb-2">Failing 3 days running</h3>
          {fail.length === 0 ? <p className="text-xs text-gray-500 py-6 text-center">No subclient has failed three days in a row.</p> : (
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th className="font-medium pb-2 px-3">Client</th>
                    <th className="font-medium pb-2 px-3">Application</th>
                    <th className="font-medium pb-2 px-3">Incident</th>
                  </tr>
                </thead>
                <tbody>
                  {[...fail].sort((a, b) => Number(!!b.cmdb?.sox) - Number(!!a.cmdb?.sox)).map((x) => (
                    <tr key={`${x.client}/${x.agent}/${x.subclient}`} className="border-b border-[#1f242d] last:border-0 align-top">
                      <td className="px-3 py-2 min-w-0">
                        <span className="block font-mono text-gray-100 truncate max-w-[16rem]" title={x.client}>{x.client}</span>
                        <span className="block text-[11.5px] text-gray-500">{x.agent} · {x.subclient}</span>
                      </td>
                      <td className="px-3 py-2 whitespace-nowrap text-gray-300"><Cmdb c={x.cmdb} /></td>
                      <td className="px-3 py-2 whitespace-nowrap">
                        {x.incidents.length ? x.incidents.map((i) => <IncidentLink key={i.number} {...i} />) : <span className="text-gray-600">—</span>}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {lic && (
          <section className="card min-w-0" aria-label="Licensed capacity by agent">
            <div className="flex items-baseline justify-between gap-2 mb-2">
              <h3 className="text-sm font-semibold text-gray-300">Licensed capacity by agent</h3>
              <span className="text-xs text-gray-500">{fmtMonth(lic.month)} · {tb(lic.used_tb)} in all</span>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th className="font-medium pb-2 px-3">Agent</th>
                    <th className="font-medium pb-2 px-3 text-right">Capacity</th>
                    <th className="font-medium pb-2 px-3 text-right">Change</th>
                  </tr>
                </thead>
                <tbody>
                  {lic.items.slice(0, 12).map((x) => (
                    <tr key={x.agent} className="border-b border-[#1f242d] last:border-0">
                      <td className="px-3 py-2 text-gray-200">{x.agent}</td>
                      <td className="px-3 py-2 text-right tabular-nums text-gray-300">{tb(x.used_tb)}</td>
                      <td className="px-3 py-2 text-right tabular-nums text-gray-400" title={`Since ${fmtMonth(x.since)}`}>{signed(x.change_12m_tb)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {lic.items.length > 0 && <p className="text-[11.5px] text-gray-500 mt-2 px-3">Change since {fmtMonth(lic.items[0].since)}.</p>}
          </section>
        )}
      </div>

      {inc.length > 0 && (
        <section className="card" aria-label="Backup incidents">
          <div className="flex items-baseline justify-between gap-2 mb-2">
            <h3 className="text-sm font-semibold text-gray-300">Backup incidents</h3>
            <span className="text-xs text-gray-500">{inc.length} raised by the backup pipeline · links open ServiceNow</span>
          </div>
          <div className="overflow-x-auto max-h-[480px] overflow-y-auto">
            <table className="w-full min-w-[900px] text-[13px]">
              <thead className="sticky top-0 bg-gray-900">
                <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                  <th className="font-medium pb-2 px-3">Incident</th>
                  <th className="font-medium pb-2 px-3">Client</th>
                  <th className="font-medium pb-2 px-3">Failure</th>
                  <th className="font-medium pb-2 px-3">Application</th>
                </tr>
              </thead>
              <tbody>
                {inc.map((x) => (
                  <tr key={x.number} className="border-b border-[#1f242d] last:border-0 align-top">
                    <td className="px-3 py-2 whitespace-nowrap"><IncidentLink number={x.number} url={x.url} /></td>
                    <td className="px-3 py-2 min-w-0">
                      <span className="block font-mono text-gray-100 truncate max-w-[16rem]" title={x.client}>{x.client}</span>
                      <span className="block text-[11.5px] text-gray-500">{x.agent}{x.subclient && x.subclient !== 'default' ? ` · ${x.subclient}` : ''}</span>
                    </td>
                    <td className="px-3 py-2 text-gray-300 max-w-[32rem]"><span className="line-clamp-2" title={x.reason}>{x.reason || '—'}</span></td>
                    <td className="px-3 py-2 whitespace-nowrap text-gray-300"><Cmdb c={x.cmdb} /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}

      <p className="text-xs text-gray-500">
        From the Commvault report tables in the shared database. The success rate is Commvault's daily job summary (one capture a day).
        Library capacity is the latest month's; the trend is a straight-line fit of consumed space over the last {th.trend_months} months,
        and a library is flagged at {th.library_warn_pct}% used ({th.library_crit_pct}% critical) or when the trend fills it within
        {' '}{th.library_full_warn_months} months ({th.library_full_crit_months} critical). Applications and SOX come from the CMDB server
        matching the client name.
      </p>
    </div>
  )
}
