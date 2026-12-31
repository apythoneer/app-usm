import { useMemo, useState } from 'react'
import { useQuery, keepPreviousData } from '@tanstack/react-query'
import { CheckCircle2, AlertTriangle, XCircle, Loader2, Search, ShieldAlert } from 'lucide-react'
import { clsx } from 'clsx'

import { backupApi, type CoverageRow, type CoverageStatus } from '@/api/backup'
import ErrorState from '@/components/common/ErrorState'
import { parseUtc } from '@/utils/time'

// Reserved status colours, always with an icon and a label.
const COV: Record<CoverageStatus, { label: string; color: string; Icon: typeof CheckCircle2; hint: string }> = {
  not_backed_up: { label: 'Not backed up', color: '#dc3c3d', Icon: XCircle,
                   hint: 'No Commvault job for this server since the job data starts' },
  at_risk:       { label: 'At risk',       color: '#f18a59', Icon: AlertTriangle,
                   hint: 'Has Commvault jobs, but none completed cleanly in the window' },
  protected:     { label: 'Protected',     color: '#0aac23', Icon: CheckCircle2,
                   hint: 'A clean Commvault job (Completed / with warnings / Committed) in the window' },
}
const COV_ORDER: CoverageStatus[] = ['not_backed_up', 'at_risk', 'protected']
const DAYS = [1, 3, 7, 14, 30]
const PAGE = 200

const fmtInt = (n?: number | null) => (n ?? 0).toLocaleString('en-US')

function fmtDate(iso?: string | null): string {
  const d = parseUtc(iso)
  return d ? d.toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric' }) : '—'
}

function ago(iso?: string | null): string {
  const d = parseUtc(iso)
  if (!d) return 'never'
  const h = Math.max(0, (Date.now() - d.getTime()) / 3_600_000)
  if (h < 1) return 'within the hour'
  if (h < 48) return `${Math.round(h)} h ago`
  return `${Math.round(h / 24)} days ago`
}

function StatCard({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: CoverageStatus }) {
  const t = tone ? COV[tone] : null
  return (
    <div className="card">
      <p className="text-xs text-gray-500 inline-flex items-center gap-1.5">
        {t && <t.Icon size={12} style={{ color: t.color }} aria-hidden />}{label}
      </p>
      <p className="text-2xl font-semibold mt-1 tabular-nums text-white">{value}</p>
      {sub && <p className="text-xs text-gray-500 mt-0.5">{sub}</p>}
    </div>
  )
}

function Flags({ r }: { r: CoverageRow }) {
  const f = [r.sox && 'SOX', r.bia && 'BIA', r.critical && 'Critical'].filter(Boolean) as string[]
  return (
    <>
      {f.map((x) => (
        <span key={x} className="ml-1 text-[10px] font-semibold px-1 py-px rounded border border-amber-500/40 text-amber-300 bg-amber-500/10">{x}</span>
      ))}
    </>
  )
}

function StatusCell({ s }: { s: CoverageStatus }) {
  const c = COV[s]
  return (
    <span className="inline-flex items-center gap-1.5 text-xs font-medium whitespace-nowrap text-gray-200" title={c.hint}>
      <c.Icon size={13} style={{ color: c.color }} aria-hidden />{c.label}
    </span>
  )
}

/** Gaps (not protected) per owner team, largest first. */
function TeamGaps({ rows }: { rows: CoverageRow[] }) {
  const teams = useMemo(() => {
    const m = new Map<string, { gaps: number; total: number }>()
    for (const r of rows) {
      const k = r.support_group || 'No team in CMDB'
      const t = m.get(k) ?? { gaps: 0, total: 0 }
      t.total += 1
      if (r.status !== 'protected') t.gaps += 1
      m.set(k, t)
    }
    return [...m.entries()].filter(([, t]) => t.gaps > 0).sort((a, b) => b[1].gaps - a[1].gaps).slice(0, 8)
  }, [rows])
  if (teams.length === 0) return null
  const max = teams[0][1].gaps
  return (
    <div className="card">
      <h3 className="text-sm font-semibold text-gray-300 mb-2">Gaps by owner team</h3>
      <ul className="space-y-1.5">
        {teams.map(([team, t]) => (
          <li key={team} className="text-xs">
            <div className="flex justify-between gap-2 text-gray-300">
              <span className="truncate">{team}</span>
              <span className="tabular-nums text-gray-400 whitespace-nowrap">{t.gaps} of {t.total}</span>
            </div>
            <div className="h-1.5 mt-0.5 rounded bg-gray-800">
              <div className="h-1.5 rounded-r" style={{ width: `${(t.gaps / max) * 100}%`, background: COV.not_backed_up.color }} />
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** Commvault backups -> Coverage: are the servers on ORBITS storage backed up? */
export default function BackupCoverage() {
  const [env, setEnv] = useState('PRODUCTION')
  const [days, setDays] = useState(7)
  const [show, setShow] = useState<CoverageStatus[]>(['not_backed_up', 'at_risk'])
  const [flaggedOnly, setFlaggedOnly] = useState(false)
  const [q, setQ] = useState('')
  const [limit, setLimit] = useState(PAGE)

  const { data, error, isLoading, isFetching, refetch } = useQuery({
    queryKey: ['backup', 'coverage', env, days],
    queryFn: () => backupApi.coverage({ env, days }),
    placeholderData: keepPreviousData,
    staleTime: 5 * 60_000,
  })

  const rows = useMemo(() => {
    if (!data) return []
    const needle = q.trim().toLowerCase()
    return data.rows.filter((r) =>
      show.includes(r.status)
      && (!flaggedOnly || r.sox || r.bia || r.critical)
      && (!needle || [r.server, r.support_group, ...r.apps, ...r.arrays, ...r.array_hosts]
        .some((v) => (v || '').toLowerCase().includes(needle))))
  }, [data, show, flaggedOnly, q])

  const toggle = (s: CoverageStatus) => setShow((cur) => (cur.includes(s) ? cur.filter((x) => x !== s) : [...cur, s]))
  const s = data?.summary
  const pct = s && s.servers ? (s.protected / s.servers) * 100 : null
  const envs = data ? ['ALL', ...Object.keys(data.environments)] : ['PRODUCTION', 'ALL']

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-x-5 gap-y-3">
        <label className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Environment (CMDB)</span>
          <select value={env} onChange={(e) => setEnv(e.target.value)}
                  className="bg-gray-900 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-gray-200">
            {envs.map((e) => (
              <option key={e} value={e}>{e === 'ALL' ? 'All environments' : `${e} (${data?.environments[e] ?? '…'})`}</option>
            ))}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Backed up within</span>
          <select value={days} onChange={(e) => setDays(Number(e.target.value))}
                  className="bg-gray-900 border border-gray-700 rounded-lg px-3 py-1.5 text-sm text-gray-200">
            {DAYS.map((d) => <option key={d} value={d}>{d === 1 ? '24 hours' : `${d} days`}</option>)}
          </select>
        </label>
        <label className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Search</span>
          <span className="relative">
            <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-500" aria-hidden />
            <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Server, app, team, array" maxLength={80}
                   className="bg-gray-900 border border-gray-700 rounded-lg pl-8 pr-3 py-1.5 text-sm text-gray-200 w-56" />
          </span>
        </label>
        <div className="flex flex-col gap-1">
          <span className="text-[11px] uppercase tracking-wide text-gray-500 font-medium">Show</span>
          <div className="flex flex-wrap gap-1.5">
            {COV_ORDER.map((st) => {
              const on = show.includes(st)
              const c = COV[st]
              return (
                <button key={st} type="button" onClick={() => toggle(st)} aria-pressed={on}
                        className={clsx('inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition-colors',
                          on ? 'border-gray-500 bg-gray-800 text-white' : 'border-gray-700 text-gray-400 hover:text-gray-200 hover:border-gray-500')}>
                  <c.Icon size={12} style={{ color: c.color }} aria-hidden />{c.label}
                </button>
              )
            })}
            <button type="button" onClick={() => setFlaggedOnly((v) => !v)} aria-pressed={flaggedOnly}
                    className={clsx('inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs transition-colors',
                      flaggedOnly ? 'border-amber-500/50 bg-amber-500/10 text-amber-200' : 'border-gray-700 text-gray-400 hover:text-gray-200 hover:border-gray-500')}>
              <ShieldAlert size={12} aria-hidden />SOX / BIA / critical only
            </button>
          </div>
        </div>
        {isFetching && !isLoading && <Loader2 size={16} className="animate-spin text-gray-500 mb-2" aria-label="Refreshing" />}
      </div>

      {error && !data && <ErrorState what="backup coverage" error={error} onRetry={() => refetch()} />}
      {isLoading && (
        <div className="card text-sm text-gray-500 flex items-center gap-2">
          <Loader2 size={16} className="animate-spin" /> Matching array hosts to the CMDB and Commvault…
        </div>
      )}

      {data && s && (
        <>
          <div className="grid grid-cols-2 md:grid-cols-3 xl:grid-cols-6 gap-3">
            <StatCard label="Servers" value={fmtInt(s.servers)} sub={env === 'ALL' ? 'on monitored storage' : `${env.toLowerCase()}, on monitored storage`} />
            <StatCard label="Protected" tone="protected" value={pct == null ? '—' : `${pct.toFixed(1)}%`} sub={`${fmtInt(s.protected)} servers`} />
            <StatCard label="At risk" tone="at_risk" value={fmtInt(s.at_risk)} sub={`no clean job in ${days === 1 ? '24 h' : `${days} days`}`} />
            <StatCard label="Not backed up" tone="not_backed_up" value={fmtInt(s.not_backed_up)} sub={`no job since ${fmtDate(data.data_since)}`} />
            <StatCard label="SOX gaps" value={fmtInt(s.sox_gaps)} sub="SOX servers not protected" />
            <StatCard label="BIA / critical gaps" value={fmtInt(s.critical_gaps)} sub="critical apps not protected" />
          </div>

          <div className="grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_320px] gap-4 items-start">
            <div className="card overflow-x-auto">
              <div className="flex items-center justify-between mb-2">
                <h3 className="text-sm font-semibold text-gray-300">Servers <span className="text-gray-500 font-normal">({fmtInt(rows.length)})</span></h3>
              </div>
              {rows.length === 0 ? (
                <p className="text-sm text-gray-500 py-4 text-center">No servers match these filters.</p>
              ) : (
                <table className="w-full text-left text-sm">
                  <thead>
                    <tr className="text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
                      <th className="px-3 py-2 font-medium">Status</th>
                      <th className="px-3 py-2 font-medium">Server</th>
                      <th className="px-3 py-2 font-medium">Applications</th>
                      <th className="px-3 py-2 font-medium">Owner team</th>
                      <th className="px-3 py-2 font-medium">Arrays</th>
                      <th className="px-3 py-2 font-medium">Last clean backup</th>
                      <th className="px-3 py-2 font-medium">Last job</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-800/50">
                    {rows.slice(0, limit).map((r) => (
                      <tr key={r.server} className="hover:bg-gray-800/30 align-top">
                        <td className="px-3 py-2"><StatusCell s={r.status} /></td>
                        <td className="px-3 py-2 whitespace-nowrap">
                          <span className="font-mono text-xs text-gray-200">{r.server}</span><Flags r={r} />
                          <span className="block text-[11px] text-gray-500 truncate max-w-[260px]" title={r.os || undefined}>
                            {[r.environment, r.physical_virtual, r.os].filter(Boolean).join(' · ')}
                          </span>
                        </td>
                        <td className="px-3 py-2 text-xs text-gray-300 max-w-[220px]">
                          {r.apps.length ? r.apps.slice(0, 3).join(', ') + (r.apps.length > 3 ? ` +${r.apps.length - 3}` : '') : <span className="text-gray-600">—</span>}
                        </td>
                        <td className="px-3 py-2 text-xs text-gray-400 whitespace-nowrap">{r.support_group || '—'}</td>
                        <td className="px-3 py-2 text-xs text-gray-400" title={`Array hosts: ${r.array_hosts.join(', ')}`}>
                          {r.arrays.slice(0, 3).join(', ')}{r.arrays.length > 3 ? ` +${r.arrays.length - 3}` : ''}
                        </td>
                        <td className="px-3 py-2 text-xs text-gray-300 whitespace-nowrap tabular-nums">
                          {r.last_success ? <>{fmtDate(r.last_success)}<span className="block text-[11px] text-gray-500">{ago(r.last_success)}</span></> : <span className="text-gray-500">never</span>}
                        </td>
                        <td className="px-3 py-2 text-xs text-gray-400 whitespace-nowrap">
                          {r.last_job_status ? <>{r.last_job_status}<span className="block text-[11px] text-gray-500">{ago(r.last_job)}{r.failed_window ? ` · ${r.failed_window} failed in window` : ''}</span></> : '—'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
              {rows.length > limit && (
                <button onClick={() => setLimit((l) => l + PAGE)} className="mt-2 text-xs text-blue-400 hover:underline">
                  Show {Math.min(PAGE, rows.length - limit)} more
                </button>
              )}
            </div>
            <div className="space-y-4">
              <TeamGaps rows={data.rows} />
              <div className="card text-[11px] text-gray-500 space-y-1.5">
                <p className="text-xs font-semibold text-gray-400">How this is worked out</p>
                <p>Each host on a monitored array is matched by name to its CMDB server, then to Commvault backup jobs for that client.</p>
                <p>Covers Commvault only. Databases backed up with native tools (e.g. Oracle RMAN) or cloud snapshots show as gaps, and clustered or VIP clients can too.</p>
                <p>Left out: {fmtInt(s.hypervisors_excluded)} hypervisor hosts (their VMs are backed up instead) and {fmtInt(s.array_hosts_not_in_cmdb)} array hosts with no CMDB match.</p>
                <p>Job data from {fmtDate(data.data_since)}. Refreshed every 10 minutes.</p>
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  )
}
