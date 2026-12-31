import { Fragment, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { ChevronDown, ChevronRight, Search } from 'lucide-react'
import { clsx } from 'clsx'
import { KIND_LABEL, sanApi, type SanAlert, type SanKind } from '@/api/san'
import { apiErrorMessage } from '@/api/client'
import { openArray } from '@/components/arrays/arrayDetail'
import { STATUS, StatusLabel } from '@/components/overview/ui'
import { fmtDateTime } from '@/utils/time'

const SHORT = { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' } as const
type View = 'affecting' | 'critical' | 'all' | 'single_fabric'
const VIEWS: [View, string][] = [['affecting', 'Affecting monitored'], ['critical', 'Critical'], ['all', 'All alerts'], ['single_fabric', 'Single-fabric hosts']]
const KINDS: SanKind[] = ['optics', 'maps', 'switch_health', 'hw_event']

function Tile({ label, value, sub, tone, onClick }: { label: string; value: string; sub?: string; tone?: string; onClick?: () => void }) {
  const C = onClick ? 'button' : 'div'
  return (
    <C onClick={onClick} className={clsx('bg-gray-900 border border-gray-800 rounded-xl px-4 py-3 flex flex-col gap-1 min-w-0 text-left', onClick && 'hover:border-gray-600')}>
      <span className="text-xs text-gray-400">{label}</span>
      <span className="text-xl font-semibold tabular-nums whitespace-nowrap" style={{ color: tone ?? '#e7e9ee' }}>{value}</span>
      {sub && <span className="text-[11.5px] text-gray-500 truncate" title={sub}>{sub}</span>}
    </C>
  )
}

function ArrayChips({ arrays }: { arrays: string[] }) {
  if (!arrays.length) return <span className="text-gray-600">—</span>
  return (
    <span className="flex flex-wrap gap-1">
      {arrays.slice(0, 4).map((a) => (
        <button key={a} onClick={(e) => { e.stopPropagation(); openArray(a) }}
          className="font-mono text-[11.5px] px-1.5 py-0.5 rounded bg-[#1d2633] border border-[#2b3a50] text-gray-200 hover:text-white">{a}</button>
      ))}
      {arrays.length > 4 && <span className="text-[11.5px] text-gray-500">+{arrays.length - 4}</span>}
    </span>
  )
}

/** SAN fabric alerts (optics, MAPS, switch health, hardware) and the ORBITS hosts and arrays behind them. */
export default function SanFabric() {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const view = (params.get('view') as View) || 'affecting'
  const kind = params.get('kind') as SanKind | null
  const [search, setSearch] = useState(params.get('q') ?? '')
  const [open, setOpen] = useState<Set<string>>(new Set())
  const q = useQuery({ queryKey: ['san-alerts'], queryFn: sanApi.alerts, staleTime: 5 * 60_000 })
  const sf = useQuery({ queryKey: ['san-hosts', 'single_fabric'], queryFn: () => sanApi.hosts('single_fabric'),
    staleTime: 5 * 60_000, enabled: view === 'single_fabric' })

  const setParam = (k: string, v: string | null) => {
    const p = new URLSearchParams(params)
    if (v == null) p.delete(k); else p.set(k, v)
    setParams(p, { replace: true })
  }
  const d = q.data
  const all = d?.items ?? []
  const s = search.trim().toLowerCase()
  const inView = (a: SanAlert, v: View) => v === 'all' || (v === 'critical' ? a.level === 'critical' : a.arrays.length > 0)
  const items = all.filter((a) => inView(a, view) && (!kind || a.kind === kind)
    && (!s || a.switch.toLowerCase().includes(s) || (a.port ?? '').toLowerCase().includes(s) || a.title.toLowerCase().includes(s)
      || a.arrays.some((x) => x.toLowerCase().includes(s)) || a.hosts.some((h) => h.host_name.toLowerCase().includes(s))))
  const hostRows = (sf.data?.items ?? []).filter((h) => !s || h.host_name.toLowerCase().includes(s) || h.array_name.toLowerCase().includes(s))
  const toggle = (id: string) => setOpen((o) => { const x = new Set(o); if (x.has(id)) x.delete(id); else x.add(id); return x })
  const cov = d?.coverage

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">SAN fabric</h1>
          <span className="text-[13px] text-gray-400">
            {d ? `${d.switches.total} Brocade and Cisco switches · fabric alerts and the monitored hosts and arrays behind them`
              : 'Fabric alerts and the monitored hosts and arrays behind them'}
            {d && <> · as of {fmtDateTime(d.generated_at, SHORT)}</>}
          </span>
        </div>
        <div role="group" aria-label="Show" className="flex bg-gray-900 border border-gray-800 rounded-lg p-0.5 text-[13px]">
          {VIEWS.map(([k, label]) => (
            <button key={k} aria-pressed={view === k} onClick={() => setParam('view', k === 'affecting' ? null : k)}
              className={clsx('px-3 py-1.5 rounded-md whitespace-nowrap', view === k ? 'bg-[#262d3a] text-gray-100' : 'text-gray-400 hover:text-gray-200')}>
              {label}
              {d && <span className="ml-1.5 text-[11px] tabular-nums text-gray-500">
                {k === 'single_fabric' ? d.coverage.single_fabric_hosts : all.filter((a) => inView(a, k)).length}
              </span>}
            </button>
          ))}
        </div>
      </header>

      {q.error ? (
        <p className="text-sm text-[#f06a6b]" role="alert">SAN fabric data is unavailable: {apiErrorMessage(q.error)}</p>
      ) : !d || !cov ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : (
        <>
          <section aria-label="Totals" className="grid gap-3" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(175px, 1fr))' }}>
            <Tile label="Host WWNs on the fabric" value={`${Math.round(cov.logged_in / Math.max(1, cov.host_wwns) * 100)}%`}
                  sub={`${cov.logged_in.toLocaleString()} of ${cov.host_wwns.toLocaleString()} WWNs logged in`} />
            <Tile label="Critical" value={String(d.counts.critical)} tone={d.counts.critical ? STATUS.critical.color : undefined}
                  sub="alarm optics, dropped frames, hardware" onClick={() => setParam('view', 'critical')} />
            <Tile label="Affecting monitored" value={`${d.affected.arrays} arrays`} tone={d.affected.arrays ? STATUS.warning.color : undefined}
                  sub={`${d.affected.hosts} hosts behind alerting ports`} onClick={() => setParam('view', null)} />
            <Tile label="Single-fabric hosts" value={cov.single_fabric_hosts.toLocaleString()} tone={cov.single_fabric_hosts ? STATUS.warning.color : undefined}
                  sub={`no fabric redundancy (of ${cov.multi_wwn_hosts.toLocaleString()})`} onClick={() => setParam('view', 'single_fabric')} />
            <Tile label="Marginal switches" value={`${d.switches.marginal} of ${d.switches.total}`} tone={d.switches.marginal ? STATUS.warning.color : undefined}
                  sub="Brocade switch health monitors" onClick={() => { setParam('view', 'all'); setParam('kind', 'switch_health') }} />
          </section>

          <div className="flex flex-wrap items-center gap-2">
            <label className="flex items-center gap-2 bg-gray-900 border border-gray-800 rounded-lg px-2.5 py-1.5 text-gray-500 focus-within:border-brand-600 min-w-[260px]">
              <Search size={14} aria-hidden />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search switch, port, array or host"
                aria-label="Search" className="flex-1 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none" />
            </label>
            {view !== 'single_fabric' && KINDS.map((k) => (
              <button key={k} aria-pressed={kind === k} onClick={() => setParam('kind', kind === k ? null : k)}
                className={clsx('text-[12.5px] rounded-full px-2.5 py-1 border', kind === k ? 'bg-[#1d2633] border-[#2b3a50] text-gray-100' : 'border-gray-800 text-gray-400 hover:text-gray-200')}>
                {KIND_LABEL[k]} <span className="tabular-nums text-gray-500">{d.by_kind[k] ?? 0}</span>
              </button>
            ))}
            <span className="text-[12px] text-gray-500 ml-auto">
              {view === 'single_fabric' ? `${hostRows.length} host${hostRows.length === 1 ? '' : 's'}` : `${items.length} alert${items.length === 1 ? '' : 's'}`}
            </span>
          </div>

          {view === 'single_fabric' ? (
            <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0 overflow-x-auto">
              <table className="w-full min-w-[760px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th className="font-medium pb-2 pt-1 px-3">Host</th><th className="font-medium pb-2 pt-1 px-3">Array</th>
                    <th className="font-medium pb-2 pt-1 px-3 text-right">WWNs logged in</th><th className="font-medium pb-2 pt-1 px-3">Switches (one fabric)</th>
                  </tr>
                </thead>
                <tbody>
                  {sf.isLoading && <tr><td colSpan={4} className="text-center text-gray-500 py-8">Loading…</td></tr>}
                  {hostRows.map((h) => (
                    <tr key={`${h.array_name}|${h.host_name}`} className="border-b border-[#1f242d] last:border-0">
                      <td className="px-3 py-2">
                        <button onClick={() => navigate(`/hosts?q=${encodeURIComponent(h.host_name)}&array=${encodeURIComponent(h.array_name)}`)} className="font-mono text-gray-100 hover:text-brand-400">{h.host_name}</button>
                      </td>
                      <td className="px-3 py-2"><ArrayChips arrays={[h.array_name]} /></td>
                      <td className="px-3 py-2 text-right tabular-nums text-gray-300">{h.logged_in} of {h.wwns}</td>
                      <td className="px-3 py-2 font-mono text-[12.5px] text-gray-300">{h.switches.join(', ')}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="bg-gray-900 border border-gray-800 rounded-xl px-2 pt-3 pb-1 min-w-0 overflow-x-auto">
              <table className="w-full min-w-[960px] text-[13px]">
                <thead>
                  <tr className="border-b border-gray-800 text-left text-[11px] uppercase tracking-[.04em] text-gray-500">
                    <th className="font-medium pb-2 pt-1 px-3 w-[110px]">Status</th>
                    <th className="font-medium pb-2 pt-1 px-3">Alert</th>
                    <th className="font-medium pb-2 pt-1 px-3 w-[190px]">Switch · port</th>
                    <th className="font-medium pb-2 pt-1 px-3 w-[230px]">Monitored arrays</th>
                    <th className="font-medium pb-2 pt-1 px-3 w-[80px] text-right">Hosts</th>
                    <th className="font-medium pb-2 pt-1 px-3 w-[120px] text-right">Last seen</th>
                  </tr>
                </thead>
                <tbody>
                  {items.length === 0 && (
                    <tr><td colSpan={6} className="text-center text-gray-400 py-8">
                      {view === 'affecting' && !s && !kind ? 'No fabric alert touches a monitored host or array.' : 'Nothing matches these filters.'}
                    </td></tr>
                  )}
                  {items.map((a) => {
                    const isOpen = open.has(a.id)
                    const Chevron = isOpen ? ChevronDown : ChevronRight
                    const st = a.level === 'critical' ? 'critical' : 'warning'
                    return (
                      <Fragment key={a.id}>
                        <tr onClick={() => toggle(a.id)} aria-expanded={isOpen}
                          className={clsx('border-b border-[#1f242d] align-top cursor-pointer', isOpen ? 'bg-[#161b23]' : 'hover:bg-[#161b23]')}>
                          <td className="px-3 py-2.5"><StatusLabel status={st} className="font-medium">{a.level === 'critical' ? 'Critical' : 'Warning'}</StatusLabel></td>
                          <td className="px-3 py-2.5 min-w-0">
                            <span className="flex items-center gap-1.5 text-gray-100">
                              <Chevron size={13} className="text-gray-500 shrink-0" aria-hidden />{a.title}
                              <span className="text-[11px] text-gray-500">{KIND_LABEL[a.kind]}</span>
                            </span>
                            <span className="block text-[12px] text-gray-400 pl-[19px]">{a.detail}</span>
                          </td>
                          <td className="px-3 py-2.5">
                            <span className="font-mono text-gray-200">{a.switch}</span>
                            {a.port && <span className="font-mono text-gray-400"> {a.port}</span>}
                            <span className="block text-[11.5px] text-gray-500">{a.switch_vendor === 'cisco' ? 'Cisco' : 'Brocade'}{a.site ? ` · ${a.site}` : ''}{a.port ? '' : ' · whole switch'}</span>
                          </td>
                          <td className="px-3 py-2.5"><ArrayChips arrays={a.arrays} /></td>
                          <td className="px-3 py-2.5 text-right tabular-nums text-gray-300">{a.hosts_total || <span className="text-gray-600">—</span>}</td>
                          <td className="px-3 py-2.5 text-right text-gray-400 whitespace-nowrap">{fmtDateTime(a.last_seen, SHORT)}</td>
                        </tr>
                        {isOpen && (
                          <tr className="border-b border-[#1f242d] bg-[#161b23]">
                            <td colSpan={6} className="px-3 pb-3 pt-1">
                              <div className="pl-[19px] flex flex-col gap-2 text-[12.5px]">
                                {a.array_ports.length > 0 && <p className="text-gray-300">Array ports behind it: <span className="font-mono">{a.array_ports.join(', ')}</span></p>}
                                {a.hosts.length > 0 ? (
                                  <div className="flex flex-wrap gap-1.5">
                                    {a.hosts.map((h) => (
                                      <button key={`${h.array_name}|${h.host_name}`} onClick={() => navigate(`/hosts?q=${encodeURIComponent(h.host_name)}&array=${encodeURIComponent(h.array_name)}`)}
                                        className="font-mono text-[12px] px-1.5 py-0.5 rounded bg-gray-800 text-gray-300 hover:text-white">
                                        {h.host_name} <span className="text-gray-500">on {h.array_name}</span>
                                      </button>
                                    ))}
                                    {a.hosts_total > a.hosts.length && <span className="text-gray-500">+{a.hosts_total - a.hosts.length} more</span>}
                                  </div>
                                ) : <p className="text-gray-500">{a.isl ? 'An inter-switch link: it carries traffic between switches, not one host.' : 'No monitored host is logged in behind it.'}</p>}
                                {a.rule && <p className="text-gray-500">MAPS rule <span className="font-mono">{a.rule}</span></p>}
                                {a.port_name && <p className="text-gray-500">Port name <span className="font-mono">{a.port_name}</span></p>}
                              </div>
                            </td>
                          </tr>
                        )}
                      </Fragment>
                    )
                  })}
                </tbody>
              </table>
            </div>
          )}

          <p className="text-xs text-gray-500">
            An SFP is Critical past its alarm threshold and Warning past its warning threshold, on Online ports with a login only
            (unused optics are skipped). MAPS violations of the last {d.maps_hours} hours are Warning; frame loss and Class 3
            timeouts (dropped frames) are Critical. MARGINAL switches are Warning; open hardware events keep their severity
            (<Link to="/alerts?scope=hardware&status=all" className="text-brand-300 hover:underline">history in Alerts</Link>).
            Hosts and arrays are matched by the WWNs logged in behind each port. A host is single-fabric when it has two or more
            WWNs and every login is on one fabric. Data from the storage-ops collection platform.
          </p>
        </>
      )}
    </div>
  )
}
