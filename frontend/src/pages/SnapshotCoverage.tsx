import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Search } from 'lucide-react'
import { clsx } from 'clsx'
import { ageText, protectionApi, type ProtectionFilter, type ProtectionItem, type ProtectionLevel } from '@/api/protection'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { Meter, STATUS, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { AppList, CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import { formatTB as tb, vendorName } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const
const PAGE = 100
const COVER = '#338ced'

const LEVEL: Record<ProtectionLevel, { status: StatusKey; label: string }> = {
  critical: { status: 'critical', label: 'Schedule stopped' },
  warning: { status: 'warning', label: 'Unprotected' },
  none: { status: 'neutral', label: 'No snapshots' },
  ok: { status: 'good', label: 'Covered' },
}
const VIEWS: [ProtectionFilter, string][] = [['problems', 'Needs attention'], ['none', 'No snapshots'], ['all', 'All volumes']]
const VENDOR_ORDER = ['pure', 'netapp', 'oracle', 'dell', 'hpe', 'hitachi']
const NOUN: Record<string, string> = { netapp: 'volumes', oracle: 'shares', dell: 'file systems', hitachi: 'LDEVs' }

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

function LastSnap({ x }: { x: ProtectionItem }) {
  if (x.vendor === 'netapp') return <span className="text-gray-500">policy only</span>
  if (!x.last_snapshot) return <span className="text-gray-500">never</span>
  return (
    <span className="tabular-nums text-gray-300" title={fmtDateTime(x.last_snapshot)}>
      {ageText(x.age_hours)}
      <span className="block text-[11.5px] text-gray-500">{x.snapshots.toLocaleString()} kept</span>
    </span>
  )
}

/** Volumes with no working snapshot protection, and the apps (and SOX systems) on them. */
export default function SnapshotCoverage() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('view') as ProtectionFilter | null
  const view: ProtectionFilter = raw && ['critical', 'warning', 'none', 'ok', 'all'].includes(raw) ? raw : 'problems'
  const vendor = params.get('vendor') ?? ''
  const array = params.get('array') ?? ''
  const soxOnly = params.get('sox') === '1'
  const [search, setSearch] = useState(params.get('q') ?? '')
  const [q, setQ] = useState(search.trim())
  const [limit, setLimit] = useState(PAGE)
  useEffect(() => { const t = setTimeout(() => setQ(search.trim()), 300); return () => clearTimeout(t) }, [search])
  useEffect(() => setLimit(PAGE), [view, vendor, array, soxOnly, q])

  const sumQ = useQuery({ queryKey: ['protection-summary'], queryFn: protectionApi.summary, staleTime: 5 * 60_000, retry: false })
  const s = sumQ.data
  const listQ = useQuery({
    queryKey: ['protection', view, vendor, array, soxOnly, q, limit],
    queryFn: () => protectionApi.list({ level: view, vendor, array, sox: soxOnly, q, limit }),
    staleTime: 5 * 60_000, retry: false, placeholderData: keepPreviousData, enabled: !!s?.available,
  })
  const d = listQ.data
  const rows = d?.items ?? []

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (!v) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }
  const setView = (v: ProtectionFilter) => setParam('view', v === 'problems' ? null : v)

  const c = s?.counts
  const vendors = VENDOR_ORDER.filter((v) => s?.by_vendor[v])
  const arrays = (s?.arrays ?? []).map((a) => a.array_name).sort((a, b) => a.localeCompare(b))
  const unavailable = Object.entries(s?.sources ?? {}).filter(([, v]) => v !== 'ok').map(([k]) => vendorName(k))
  const staleH = s?.thresholds.stale_hours ?? 48
  const sel = 'bg-gray-900 border border-gray-800 text-[13px] text-gray-200 rounded-lg px-2.5 py-1.5 focus:outline-none focus:border-brand-600'
  const filtered = !!(q || vendor || array || soxOnly)

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Snapshot coverage</h1>
          <span className="text-[13px] text-gray-400">
            Which volumes have no working snapshots, and which applications run on them?
            {s?.generated_at && <> · checked {fmtDateTime(s.generated_at, SHORT)}</>}
          </span>
        </div>
        <div role="group" aria-label="Show" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {VIEWS.map(([k, label]) => {
            const on = view === k || (k === 'problems' && (view === 'critical' || view === 'warning'))
            return (
              <button key={k} aria-pressed={on} onClick={() => setView(k)}
                className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', on ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
                {label}
                {c && k !== 'all' && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">
                  {(k === 'problems' ? c.critical + c.warning : c.none).toLocaleString()}
                </span>}
              </button>
            )
          })}
        </div>
      </header>

      {sumQ.error ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Snapshot data is unavailable: {apiErrorMessage(sumQ.error)}</p>
      ) : !s ? (
        <p className="text-sm text-gray-500">Loading… (the first check reads every volume and takes a few seconds)</p>
      ) : !s.available ? (
        <p className="text-sm text-gray-400">Snapshot data comes from the storage-ops platform tables, which are not available here.</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))' }}>
            <Tile label="Schedule stopped" value={c!.critical.toLocaleString()} tone={c!.critical ? STATUS.critical.color : undefined}
                  sub={s.sox.critical ? `${s.sox.critical} on SOX systems` : 'scheduled, but no recent snapshot'}
                  active={view === 'critical'} onClick={() => setView(view === 'critical' ? 'problems' : 'critical')} />
            <Tile label="Unprotected" value={c!.warning.toLocaleString()} tone={c!.warning ? STATUS.warning.color : undefined}
                  sub={s.sox.warning ? `${s.sox.warning} on SOX systems` : 'no schedule, or snapshots stopped'}
                  active={view === 'warning'} onClick={() => setView(view === 'warning' ? 'problems' : 'warning')} />
            <Tile label="No snapshots (HPE, Hitachi)" value={c!.none.toLocaleString()}
                  sub={s.sox.none ? `${s.sox.none.toLocaleString()} on SOX systems` : 'protected by replication and backup'}
                  active={view === 'none'} onClick={() => setView('none')} />
            <Tile label="Covered" value={c!.ok.toLocaleString()} tone={STATUS.good.color}
                  sub={`recent snapshot or snapshot policy`} active={view === 'ok'} onClick={() => setView('ok')} />
          </section>

          <section aria-label="Coverage by vendor" className="bg-gray-900 border border-gray-800 rounded-xl px-4 py-3">
            <h2 className="text-[13px] font-semibold text-gray-200 mb-2">Coverage by vendor</h2>
            <div className="grid gap-x-6 gap-y-2.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))' }}>
              {vendors.map((v) => {
                const t = s.by_vendor[v]
                const pct = t.coverage_pct ?? 0
                return (
                  <button key={v} onClick={() => { setParam('vendor', vendor === v ? null : v) }}
                    aria-pressed={vendor === v}
                    className={clsx('flex flex-col gap-1 text-left rounded-md px-1.5 py-1 -mx-1.5', vendor === v ? 'bg-[#1c222c]' : 'hover:bg-[#161b23]')}>
                    <div className="flex justify-between gap-2 text-[12.5px]">
                      <span className="text-gray-200">{vendorName(v)}{v === 'oracle' ? ' ZFS' : v === 'dell' ? ' Unity' : ''}
                        <span className="text-gray-500"> · {t.ok.toLocaleString()} of {t.total.toLocaleString()} {NOUN[v] ?? 'volumes'}</span></span>
                      <span className="tabular-nums text-gray-100 font-medium">{pct.toFixed(pct < 10 && pct > 0 ? 1 : 0)}%</span>
                    </div>
                    <Meter pct={pct} color={COVER} height={5} label={`${pct.toFixed(1)}% of ${vendorName(v)} ${NOUN[v] ?? 'volumes'} covered`} />
                    {(t.critical > 0 || t.warning > 0) && (
                      <span className="text-[11.5px]">
                        {t.critical > 0 && <span style={{ color: STATUS.critical.color }}>{t.critical} stopped</span>}
                        {t.critical > 0 && t.warning > 0 && <span className="text-gray-600"> · </span>}
                        {t.warning > 0 && <span style={{ color: STATUS.warning.color }}>{t.warning} unprotected</span>}
                      </span>
                    )}
                  </button>
                )
              })}
            </div>
          </section>

          {unavailable.length > 0 && (
            <p className="text-[12.5px] text-[#fbb315]">Not available right now: {unavailable.join(', ')}. The counts leave those out.</p>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[310px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search volume, array, app or owner"
                aria-label="Search volumes" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            <select value={vendor} onChange={(e) => setParam('vendor', e.target.value || null)} className={sel} aria-label="Vendor">
              <option value="">All vendors</option>
              {vendors.map((v) => <option key={v} value={v}>{vendorName(v)}</option>)}
            </select>
            <select value={array} onChange={(e) => setParam('array', e.target.value || null)} className={sel} aria-label="Array">
              <option value="">All arrays</option>
              {arrays.map((a) => <option key={a} value={a}>{a}</option>)}
            </select>
            <label className="inline-flex items-center gap-1.5 text-[12.5px] text-gray-300 cursor-pointer select-none">
              <input type="checkbox" checked={soxOnly} onChange={(e) => setParam('sox', e.target.checked ? '1' : null)} className="accent-amber-500" /> SOX only
            </label>
            <span className="text-[12px] text-gray-500 ml-auto">
              {listQ.isFetching && !d ? 'Loading…' : `${(d?.total ?? 0).toLocaleString()} volume${d?.total === 1 ? '' : 's'}`}
            </span>
          </div>

          {listQ.error && <p className="text-sm text-[#f06a6b]" role="alert">{apiErrorMessage(listQ.error)}</p>}

          <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0">
            <div className="overflow-x-auto">
              <table className="w-full min-w-[1080px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Status</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Volume</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Last snapshot</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Schedule or policy</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3 text-right">Size</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Application</th>
                    <th scope="col" className="font-medium pb-2 pt-1 px-3">Owner team</th>
                  </tr>
                </thead>
                <tbody>
                  {d && rows.length === 0 && (
                    <tr><td colSpan={7} className="text-center text-gray-400 py-8">
                      {view === 'problems' && !filtered ? 'Every volume with a snapshot schedule or policy has recent snapshots.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {rows.map((x) => {
                    const lv = LEVEL[x.level]
                    return (
                      <tr key={`${x.key}/${x.volume}`} className="border-b border-[#1f242d] last:border-0 align-top">
                        <td className="px-3 py-2.5 whitespace-nowrap"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                        <td className="px-3 py-2.5 min-w-0 max-w-[24rem]">
                          <span className="block font-mono text-gray-100 truncate" title={x.volume}>{x.volume}</span>
                          <span className="block text-[11.5px] text-gray-500">
                            <button onClick={() => openArray(x.array_name)} className="font-mono hover:text-brand-400">{x.array_name}</button>
                            {' · '}{vendorName(x.vendor)}
                          </span>
                          <span className="block text-[12px] mt-0.5"
                                style={{ color: x.level === 'critical' || x.level === 'warning' ? STATUS[lv.status].color : '#a1a9b6' }}>{x.reason}</span>
                        </td>
                        <td className="px-3 py-2.5 whitespace-nowrap"><LastSnap x={x} /></td>
                        <td className="px-3 py-2.5 text-gray-300 max-w-[18rem]">
                          <span className="block truncate" title={x.policy ?? undefined}>{x.policy ?? <span className="text-gray-600">—</span>}</span>
                          {x.anti_ransomware && x.anti_ransomware !== 'disabled' && (
                            <span className="block text-[11.5px] text-gray-500">anti-ransomware {x.anti_ransomware}</span>
                          )}
                        </td>
                        <td className="px-3 py-2.5 text-right tabular-nums text-gray-300 whitespace-nowrap">{x.size_tb != null ? tb(x.size_tb) : '—'}</td>
                        <td className="px-3 py-2.5 text-gray-300 whitespace-nowrap"
                            title={x.cmdb ? `${x.cmdb.servers} server${x.cmdb.servers === 1 ? '' : 's'}${x.cmdb.via === 'volume group' ? ' (from the volume group name)' : ''}` : undefined}>
                          {x.level === 'ok' ? <span className="text-[12px] text-gray-600">—</span>
                            : x.cmdb === null ? <span className="text-[12px] text-gray-600">no CMDB match</span>
                            : <>{x.cmdb.apps.length ? <AppList apps={x.cmdb.apps} /> : <EnvBadge env={x.cmdb.environments[0]} />}<CmdbFlags p={x.cmdb} /></>}
                        </td>
                        <td className="px-3 py-2.5 text-gray-400 max-w-[14rem] truncate" title={x.cmdb?.owners.join(', ')}>{x.cmdb?.owners[0] ?? '—'}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            {d && d.total > rows.length && (
              <div className="flex justify-center py-3">
                <button onClick={() => setLimit((n) => n + PAGE)} disabled={listQ.isFetching}
                  className="text-[12.5px] text-gray-300 border border-gray-700 rounded-lg px-3 py-1.5 hover:border-gray-500 disabled:opacity-60">
                  {listQ.isFetching ? 'Loading…' : `Show ${Math.min(PAGE, d.total - rows.length)} more of ${(d.total - rows.length).toLocaleString()}`}
                </button>
              </div>
            )}
          </div>

          <p className="text-xs text-gray-500">
            From the storage-ops platform, loaded daily. A Pure volume in a scheduled protection group is flagged when its last
            snapshot is older than two schedule intervals. Pure volumes outside a schedule, ZFS shares, Unity file systems and
            HPE / Hitachi volumes that had snapshots are flagged when the last one is older than {staleH} hours. ONTAP volumes are
            rated on their snapshot policy. HPE and Hitachi volumes that never had a snapshot are listed separately: those arrays
            rely on replication and backup. Applications and SOX come from the CMDB servers the volume is mapped to.
          </p>
        </>
      )}
    </div>
  )
}
