import { useEffect, useMemo, useState } from 'react'
import { useQuery, keepPreviousData } from '@tanstack/react-query'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ReferenceLine, ResponsiveContainer,
} from 'recharts'
import {
  CheckCircle2, AlertTriangle, XCircle, CircleDashed, Loader2, Search, ChevronUp, ChevronDown,
  DatabaseBackup, Clock,
} from 'lucide-react'
import { clsx } from 'clsx'

import { backupApi, type BackupJob, type BackupJobsResponse } from '@/api/backup'
import ErrorState from '@/components/common/ErrorState'
import BackupCoverage from '@/pages/BackupCoverage'
import BackupTrends from '@/pages/BackupTrends'
import { formatBytes } from '@/utils/formatters'
import { parseUtc } from '@/utils/time'

// ── Status encoding ──────────────────────────────────────────────────────────
// Reserved STATUS colours (never series colours), always shown with an icon and
// the status text, so colour never carries the meaning alone.
const ST = {
  good: '#0aac23', warning: '#fbb315', serious: '#f18a59', critical: '#dc3c3d',
  info: '#2A78D6', neutral: '#6b7280',
} as const

type StatusDef = { color: string; Icon: typeof CheckCircle2 }
const STATUS: Record<string, StatusDef> = {
  'Completed':               { color: ST.good,     Icon: CheckCircle2 },
  'Completed with warnings': { color: ST.warning,  Icon: AlertTriangle },
  'Completed with errors':   { color: ST.serious,  Icon: AlertTriangle },
  'Partial Success':         { color: ST.serious,  Icon: AlertTriangle },
  'Failed':                  { color: ST.critical, Icon: XCircle },
  'Running':                 { color: ST.info,     Icon: Loader2 },
  'Committed':               { color: ST.neutral,  Icon: CircleDashed },
}
const STATUS_ORDER = Object.keys(STATUS)
const statusDef = (s?: string | null): StatusDef => STATUS[s || ''] ?? { color: ST.neutral, Icon: CircleDashed }

const WINDOWS = [
  { d: 1, label: 'Last 24 hours' },
  { d: 7, label: 'Last 7 days' },
  { d: 30, label: 'Last 30 days' },
  { d: 90, label: 'Last 90 days' },
]

const BAR = '#2A78D6'
const tooltipStyle = {
  contentStyle: { background: '#111827', border: '1px solid #374151', borderRadius: 8, fontSize: 12 },
  itemStyle: { color: '#e5e7eb' },
  labelStyle: { color: '#9ca3af' },
}

// ── Formatting ───────────────────────────────────────────────────────────────
const fmtInt = (n?: number | null) => (n ?? 0).toLocaleString('en-US')
const fmtPct = (v?: number | null, d = 1) => (v == null || !Number.isFinite(v) ? '—' : `${v.toFixed(d)}%`)

function fmtDur(m?: number | null): string {
  if (m == null) return '—'
  if (m < 1) return '<1m'
  const r = Math.round(m)
  return r >= 60 ? `${Math.floor(r / 60)}h ${r % 60}m` : `${r}m`
}

function fmtWhen(iso?: string | null): string {
  const d = parseUtc(iso)
  if (!d) return '—'
  const t = d.toLocaleTimeString('en-US', { hour: '2-digit', minute: '2-digit' })
  const now = new Date()
  if (d.toDateString() === now.toDateString()) return `Today ${t}`
  if (d.toDateString() === new Date(now.getTime() - 86_400_000).toDateString()) return `Yest ${t}`
  return `${d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })} ${t}`
}

function ago(iso?: string | null): string {
  const d = parseUtc(iso)
  if (!d) return 'never'
  const s = Math.max(0, (Date.now() - d.getTime()) / 1000)
  if (s < 90) return 'just now'
  if (s < 5400) return `${Math.round(s / 60)} min ago`
  if (s < 172_800) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} days ago`
}

// ── Pieces ───────────────────────────────────────────────────────────────────
function StatCard({ label, value, sub, alert = false }: {
  label: string; value: string; sub?: string; alert?: boolean
}) {
  return (
    <div className="card">
      <p className="text-xs text-gray-500">{label}</p>
      <p className={clsx('text-2xl font-semibold mt-1 tabular-nums', alert ? 'text-red-400' : 'text-white')}>{value}</p>
      {sub && <p className="text-xs text-gray-500 mt-0.5">{sub}</p>}
    </div>
  )
}

function StatusPill({ status }: { status?: string | null }) {
  const { color, Icon } = statusDef(status)
  return (
    <span className="inline-flex items-center gap-1.5 text-xs font-medium whitespace-nowrap text-gray-200">
      <Icon size={13} style={{ color }} aria-hidden />
      {status || '—'}
    </span>
  )
}

/** Pipeline freshness: last load, last run, and its error when it failed. */
function PipelineStatus() {
  const { data, error } = useQuery({
    queryKey: ['backup', 'status'],
    queryFn: backupApi.status,
    refetchInterval: 120_000,
  })
  if (error) return <span className="text-xs text-gray-500">pipeline status unavailable</span>
  if (!data) return <span className="text-xs text-gray-500">checking pipeline…</span>
  const run = data.last_run
  const failed = run?.status && run.status !== 'success'
  return (
    <div className="flex flex-col items-end gap-0.5 text-xs">
      <span className="inline-flex items-center gap-1.5 text-gray-400">
        <Clock size={12} aria-hidden />
        Last load <span className="text-gray-200">{ago(data.last_loaded_at)}</span>
        <span className="text-gray-600">·</span>
        {data.schedule}
      </span>
      {failed && (
        <span className="inline-flex items-center gap-1.5 text-gray-300 max-w-[560px] truncate"
              title={run?.error || undefined}>
          <XCircle size={12} style={{ color: ST.critical }} aria-hidden />
          Last pipeline run failed {ago(run?.started_at)}{run?.error ? `: ${run.error}` : ''}
        </span>
      )}
    </div>
  )
}

function StatusBreakdown({ data }: { data: BackupJobsResponse }) {
  const total = data.total || 0
  const entries = Object.entries(data.by_status).sort((a, b) => {
    const ia = STATUS_ORDER.indexOf(a[0]), ib = STATUS_ORDER.indexOf(b[0])
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib)
  })
  return (
    <div className="card">
      <div className="flex items-baseline justify-between mb-3">
        <h3 className="text-sm font-semibold text-gray-300">Job status</h3>
        <span className="text-xs text-gray-500">{fmtInt(total)} jobs</span>
      </div>
      {entries.length === 0 && <p className="text-xs text-gray-500">No jobs in this window.</p>}
      <div className="space-y-2.5">
        {entries.map(([s, n]) => {
          const pct = total ? (n / total) * 100 : 0
          const { color, Icon } = statusDef(s)
          return (
            <div key={s} className="grid grid-cols-[1fr_auto_3.5rem] items-center gap-x-3 gap-y-1"
                 title={`${s}: ${fmtInt(n)} jobs (${pct.toFixed(1)}%)`}>
              <span className="inline-flex items-center gap-1.5 text-xs text-gray-300 min-w-0">
                <Icon size={13} style={{ color }} aria-hidden />
                <span className="truncate">{s}</span>
              </span>
              <span className="text-xs text-gray-200 tabular-nums text-right">{fmtInt(n)}</span>
              <span className="text-xs text-gray-500 tabular-nums text-right">{pct.toFixed(1)}%</span>
              <div className="col-span-3 h-1.5 bg-gray-800 rounded-full overflow-hidden">
                <div className="h-full rounded-full" style={{ width: `${Math.max(pct, n ? 0.6 : 0)}%`, background: color }} />
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}

function WorkloadBars({ data }: { data: BackupJobsResponse }) {
  const rows = data.by_workload
  const max = rows.reduce((m, r) => Math.max(m, r.n), 1)
  return (
    <div className="card">
      <div className="flex items-baseline justify-between mb-3">
        <h3 className="text-sm font-semibold text-gray-300">Jobs by workload</h3>
        <span className="text-xs text-gray-500">top {rows.length} · failures in red text</span>
      </div>
      {rows.length === 0 && <p className="text-xs text-gray-500">No jobs in this window.</p>}
      <div className="space-y-2">
        {rows.map((r) => (
          <div key={r.workload || '—'} className="grid grid-cols-[9rem_1fr_auto] items-center gap-3"
               title={`${r.workload || '—'}: ${fmtInt(r.n)} jobs, ${fmtInt(r.failed)} failed`}>
            <span className="text-xs text-gray-300 truncate">{r.workload || '—'}</span>
            <div className="h-3.5 bg-gray-800 rounded overflow-hidden">
              <div className="h-full rounded" style={{ width: `${Math.max((r.n / max) * 100, 0.8)}%`, background: BAR }} />
            </div>
            <span className="text-xs tabular-nums text-gray-300 whitespace-nowrap">
              {fmtInt(r.n)}
              {r.failed > 0 && <span className="text-red-400 font-medium ml-2">{fmtInt(r.failed)} failed</span>}
            </span>
          </div>
        ))}
      </div>
    </div>
  )
}

function DedupeTrend({ data }: { data: BackupJobsResponse }) {
  const byHour = data.bucket === 'hour'
  const series = data.dedup_series
    .map((p) => ({ t: parseUtc(p.bucket)?.getTime() ?? NaN, v: p.avg_dedup, n: p.n }))
    .filter((p) => Number.isFinite(p.t) && Number.isFinite(p.v))
  const tick = (t: number) => byHour
    ? new Date(t).toLocaleTimeString('en-US', { hour: 'numeric' })
    : new Date(t).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
  const label = (t: number) => byHour
    ? new Date(t).toLocaleString('en-US', { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
    : new Date(t).toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' })
  return (
    <div className="card">
      <div className="flex items-baseline justify-between mb-2">
        <h3 className="text-sm font-semibold text-gray-300">Average dedupe savings</h3>
        <span className="text-xs text-gray-500">
          {fmtPct(data.avg_dedup)} avg · {byHour ? 'hourly' : 'daily'} · dashed line = window average
        </span>
      </div>
      {series.length === 0 ? (
        <p className="text-xs text-gray-500 py-10 text-center">No dedupe data in this window.</p>
      ) : (
        <ResponsiveContainer width="100%" height={210}>
          <LineChart data={series} margin={{ top: 8, right: 12, bottom: 0, left: 0 }}>
            <CartesianGrid stroke="#1f2937" vertical={false} />
            <XAxis dataKey="t" type="number" scale="time" domain={['dataMin', 'dataMax']}
                   tickFormatter={tick} tick={{ fill: '#9ca3af', fontSize: 11 }}
                   stroke="#374151" minTickGap={28} />
            <YAxis domain={['auto', 'auto']} tickFormatter={(v: number) => `${v.toFixed(0)}%`}
                   tick={{ fill: '#9ca3af', fontSize: 11 }} stroke="#374151" width={44} />
            <Tooltip {...tooltipStyle}
                     labelFormatter={(t) => label(Number(t))}
                     formatter={(v: number, _n, item) => [
                       `${v.toFixed(1)}% · ${fmtInt((item?.payload as { n?: number })?.n)} jobs`, 'Dedupe savings']} />
            {data.avg_dedup != null && (
              <ReferenceLine y={data.avg_dedup} stroke="#6b7280" strokeDasharray="5 4" />
            )}
            <Line type="monotone" dataKey="v" stroke={BAR} strokeWidth={2} isAnimationActive={false}
                  dot={series.length <= 40 ? { r: 3, fill: BAR, stroke: '#111827', strokeWidth: 2 } : false}
                  activeDot={{ r: 5 }} />
          </LineChart>
        </ResponsiveContainer>
      )}
    </div>
  )
}

type SortKey = 'job_id' | 'client_name' | 'workload' | 'start_time' | 'duration_mins' | 'data_bytes' | 'job_status'
const COLS: { k: SortKey | 'failure_reason'; t: string; num?: boolean }[] = [
  { k: 'job_id', t: 'Job ID', num: true },
  { k: 'client_name', t: 'Client' },
  { k: 'workload', t: 'Workload' },
  { k: 'start_time', t: 'Start' },
  { k: 'duration_mins', t: 'Duration', num: true },
  { k: 'data_bytes', t: 'Data', num: true },
  { k: 'job_status', t: 'Status' },
  { k: 'failure_reason', t: 'Failure reason' },
]

function JobsTable({ data }: { data: BackupJobsResponse }) {
  const [sort, setSort] = useState<{ k: SortKey; dir: 1 | -1 }>({ k: 'start_time', dir: -1 })
  const rows = useMemo(() => {
    const out = data.rows.slice()
    const { k, dir } = sort
    out.sort((a: BackupJob, b: BackupJob) => {
      if (k === 'start_time') return ((parseUtc(a.start_time)?.getTime() ?? 0) - (parseUtc(b.start_time)?.getTime() ?? 0)) * dir
      if (k === 'job_id' || k === 'duration_mins' || k === 'data_bytes') return (((a[k] as number) ?? 0) - ((b[k] as number) ?? 0)) * dir
      return String(a[k] ?? '').localeCompare(String(b[k] ?? '')) * dir
    })
    return out
  }, [data.rows, sort])

  const onSort = (k: SortKey) =>
    setSort((s) => (s.k === k ? { k, dir: (s.dir * -1) as 1 | -1 }
      : { k, dir: ['start_time', 'duration_mins', 'data_bytes', 'job_id'].includes(k) ? -1 : 1 }))

  return (
    <div className="card p-0 overflow-hidden">
      <div className="flex items-baseline justify-between px-4 pt-4 pb-3">
        <h3 className="text-sm font-semibold text-gray-300">Backup jobs</h3>
        <span className="text-xs text-gray-500">
          newest {fmtInt(rows.length)} of {fmtInt(data.total)}
        </span>
      </div>
      <div className="overflow-x-auto max-h-[560px] overflow-y-auto">
        <table className="w-full text-sm min-w-[860px]">
          <thead className="sticky top-0 bg-gray-900 z-10">
            <tr className="border-b border-gray-800">
              {COLS.map((c) => {
                const sortable = c.k !== 'failure_reason'
                const active = sortable && sort.k === c.k
                return (
                  <th key={c.k}
                      className={clsx('px-4 py-2 text-xs text-gray-500 uppercase tracking-wide font-medium select-none',
                        c.num ? 'text-right' : 'text-left', sortable && 'cursor-pointer hover:text-gray-300')}
                      onClick={sortable ? () => onSort(c.k as SortKey) : undefined}
                      aria-sort={active ? (sort.dir < 0 ? 'descending' : 'ascending') : undefined}>
                    <span className="inline-flex items-center gap-1">
                      {c.t}
                      {active && (sort.dir < 0 ? <ChevronDown size={12} /> : <ChevronUp size={12} />)}
                    </span>
                  </th>
                )
              })}
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && (
              <tr><td colSpan={COLS.length} className="px-4 py-10 text-center text-gray-500">No jobs match these filters.</td></tr>
            )}
            {rows.map((j) => {
              const running = j.job_status === 'Running' || !j.end_time
              return (
                <tr key={`${j.job_id}`} className="border-b border-gray-800/60 hover:bg-gray-800/40">
                  <td className="px-4 py-2 text-right font-mono text-xs text-gray-400 tabular-nums">{j.job_id}</td>
                  <td className="px-4 py-2">
                    <div className="font-medium text-gray-100">{j.client_name || '—'}</div>
                    <div className="text-[11px] text-gray-500">
                      {j.agent || ''}{j.subclient ? ` · ${j.subclient}` : ''}
                    </div>
                  </td>
                  <td className="px-4 py-2 text-gray-300 whitespace-nowrap">{j.workload || '—'}</td>
                  <td className="px-4 py-2 text-gray-300 whitespace-nowrap tabular-nums">{fmtWhen(j.start_time)}</td>
                  <td className="px-4 py-2 text-right text-gray-300 tabular-nums whitespace-nowrap">
                    {running ? <span className="text-blue-400">running</span> : fmtDur(j.duration_mins)}
                  </td>
                  <td className="px-4 py-2 text-right text-gray-300 tabular-nums whitespace-nowrap">{formatBytes(j.data_bytes)}</td>
                  <td className="px-4 py-2"><StatusPill status={j.job_status} /></td>
                  <td className="px-4 py-2 text-xs text-gray-400 max-w-[320px]">
                    <span className="line-clamp-2" title={j.failure_reason || undefined}>{j.failure_reason || '—'}</span>
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </div>
  )
}

// ── Page ─────────────────────────────────────────────────────────────────────
type Tab = 'jobs' | 'trends' | 'coverage'

export default function BackupOps() {
  const [tab, setTab] = useState<Tab>(() => {
    const t = new URLSearchParams(window.location.search).get('tab')
    return t === 'coverage' || t === 'trends' ? t : 'jobs'
  })
  const pick = (t: Tab) => {
    setTab(t)
    const u = new URL(window.location.href)
    if (t === 'jobs') u.searchParams.delete('tab'); else u.searchParams.set('tab', t)
    window.history.replaceState(null, '', u.toString())
  }
  return (
    <div className="space-y-4">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-white inline-flex items-center gap-2">
            <DatabaseBackup size={20} className="text-brand-400" aria-hidden />
            Commvault backups
          </h1>
          <p className="text-xs text-gray-500 mt-0.5">
            Backup jobs, trends and server coverage from CommServe uscomvlt1, loaded by the cvlt-backup-summary pipeline
          </p>
        </div>
        <PipelineStatus />
      </div>

      <div className="flex gap-1 border-b border-gray-800" role="tablist">
        {([['jobs', 'Jobs'], ['trends', 'Trends'], ['coverage', 'Coverage']] as [Tab, string][]).map(([t, label]) => (
          <button key={t} role="tab" aria-selected={tab === t} onClick={() => pick(t)}
                  className={clsx('px-4 py-2 text-sm font-medium border-b-2 -mb-px transition-colors',
                    tab === t ? 'border-brand-500 text-blue-400' : 'border-transparent text-gray-500 hover:text-gray-300')}>
            {label}
          </button>
        ))}
      </div>

      {tab === 'jobs' ? <JobsView /> : tab === 'trends' ? <BackupTrends /> : <BackupCoverage />}
    </div>
  )
}

function JobsView() {
  const [windowDays, setWindowDays] = useState(1)
  const [clientInput, setClientInput] = useState('')
  const [client, setClient] = useState('')
  // Empty set = all statuses (no filter sent).
  const [statuses, setStatuses] = useState<string[]>([])

  useEffect(() => {
    const t = setTimeout(() => setClient(clientInput.trim()), 350)
    return () => clearTimeout(t)
  }, [clientInput])

  const statusParam = statuses.length ? [...statuses].sort().join(',') : undefined
  const { data, error, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['backup', 'jobs', windowDays, client, statusParam],
    queryFn: () => backupApi.jobs({ window: windowDays, client: client || undefined, status: statusParam }),
    placeholderData: keepPreviousData,
    refetchInterval: 300_000,
  })

  const toggleStatus = (s: string) =>
    setStatuses((cur) => (cur.includes(s) ? cur.filter((x) => x !== s) : [...cur, s]))

  const total = data?.total ?? 0
  const completed = data?.by_status['Completed'] ?? 0
  const failed = data?.by_status['Failed'] ?? 0
  const successRate = total ? (completed / total) * 100 : null

  return (
    <div className="space-y-4">
      {/* Filters — one row above the charts */}
      <div className="flex flex-wrap items-end gap-x-5 gap-y-3">
        <label className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Window</span>
          <select value={windowDays} onChange={(e) => setWindowDays(Number(e.target.value))}
                  className="bg-gray-900 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-gray-200">
            {WINDOWS.map((w) => <option key={w.d} value={w.d}>{w.label}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Client</span>
          <span className="relative">
            <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-500" aria-hidden />
            <input value={clientInput} onChange={(e) => setClientInput(e.target.value)}
                   placeholder="All clients" maxLength={80}
                   className="bg-gray-900 border border-gray-700 rounded-lg pl-8 pr-3 py-1.5 text-sm text-gray-200 w-56" />
          </span>
        </label>
        <div className="flex flex-col gap-1 flex-1 min-w-[280px]">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">
            Status {statuses.length > 0 && (
              <button type="button" onClick={() => setStatuses([])}
                      className="normal-case tracking-normal text-brand-400 hover:underline ml-1">show all</button>
            )}
          </span>
          <div className="flex flex-wrap gap-1.5">
            {STATUS_ORDER.map((s) => {
              const on = statuses.includes(s)
              const { color, Icon } = STATUS[s]
              return (
                <button key={s} type="button" onClick={() => toggleStatus(s)} aria-pressed={on}
                        className={clsx('inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition-colors',
                          on ? 'border-gray-500 bg-gray-800 text-white' : 'border-gray-700 text-gray-400 hover:text-gray-200 hover:border-gray-500')}>
                  <Icon size={12} style={{ color }} aria-hidden />
                  {s}
                </button>
              )
            })}
          </div>
        </div>
        {isFetching && !isLoading && <Loader2 size={16} className="animate-spin text-gray-500 mb-2" aria-label="Refreshing" />}
      </div>

      {error && !data && <ErrorState what="backup jobs" error={error} onRetry={() => refetch()} />}
      {isLoading && (
        <div className="card text-sm text-gray-500 flex items-center gap-2">
          <Loader2 size={16} className="animate-spin" /> Loading backup jobs…
        </div>
      )}

      {data && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3">
            <StatCard label="Total jobs" value={fmtInt(total)} sub={WINDOWS.find((w) => w.d === windowDays)?.label.toLowerCase()} />
            <StatCard label="Success rate" value={fmtPct(successRate)} sub={`${fmtInt(completed)} completed clean`} />
            <StatCard label="Failed" value={fmtInt(failed)} alert={failed > 0}
                      sub={total ? `${((failed / total) * 100).toFixed(1)}% of jobs` : undefined} />
            <StatCard label="Data protected" value={formatBytes(data.data_bytes)} sub="application size" />
            <StatCard label="Data written" value={formatBytes(data.written_bytes)} sub="to media, after dedupe" />
            <StatCard label="Clients" value={fmtInt(data.clients)} sub="distinct client names" />
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-[minmax(0,360px)_minmax(0,1fr)] gap-4">
            <StatusBreakdown data={data} />
            <WorkloadBars data={data} />
          </div>

          <DedupeTrend data={data} />
          <JobsTable data={data} />
        </>
      )}
    </div>
  )
}
