import { useState, useEffect, useMemo } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Search, Filter, ChevronUp, ChevronDown, X, Download, Copy, Check } from 'lucide-react'
import ErrorState from '@/components/common/ErrorState'
import Pagination from '@/components/common/Pagination'
import VendorBadge from '@/components/common/VendorBadge'
import { arraysApi } from '@/api/arrays'
import { hostsApi } from '@/api/hosts'
import type { ArraySummary, Host, CmdbProfile } from '@/api/types'
import { AppList, CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import SanPathSection from '@/components/san/SanPathSection'

const PAGE_SIZE = 50

// ── Sort header ───────────────────────────────────────────────────────────────

function SortHeader({ label, field, sortBy, sortDir, onSort, align = 'left' }: {
  label: string; field: string; sortBy: string; sortDir: string
  onSort: (field: string) => void; align?: 'left' | 'right'
}) {
  const active = sortBy === field
  return (
    <th
      className={`px-4 py-2 text-xs text-gray-500 uppercase tracking-wide cursor-pointer hover:text-gray-300 select-none ${
        align === 'right' ? 'text-right' : 'text-left'
      }`}
      onClick={() => onSort(field)}
    >
      <span className="inline-flex items-center gap-1">
        {label}
        {active ? (
          sortDir === 'asc' ? <ChevronUp size={12} /> : <ChevronDown size={12} />
        ) : (
          <span className="w-3" />
        )}
      </span>
    </th>
  )
}

// ── CMDB context ──────────────────────────────────────────────────────────────

function initiators(h: Host): string {
  const n = (v?: string) => (v ? v.split(',').filter((x) => x.trim()).length : 0)
  const parts = [n(h.wwn) && `FC ${n(h.wwn)}`, n(h.iqn) && `iSCSI ${n(h.iqn)}`, n(h.nqn) && `NVMe ${n(h.nqn)}`].filter(Boolean)
  return parts.length ? parts.join(' · ') : '—'
}

function CmdbSection({ p }: { p?: CmdbProfile | null }) {
  if (p === undefined) return null
  return (
    <div className="bg-gray-800 rounded-lg p-3">
      <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">CMDB</h4>
      {p === null ? (
        <p className="text-xs text-gray-500">No CMDB record matches this host name.</p>
      ) : (
        <>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
            <dt className="text-gray-500">Server</dt><dd className="text-gray-200 font-mono text-xs">{p.cmdb_name || '—'}<CmdbFlags p={p} /></dd>
            <dt className="text-gray-500">Environment</dt><dd><EnvBadge env={p.environment} /></dd>
            <dt className="text-gray-500">Owner team</dt><dd className="text-gray-200">{p.support_group || '—'}</dd>
            <dt className="text-gray-500">Type</dt><dd className="text-gray-200">{[p.physical_virtual, p.server_function].filter(Boolean).join(' · ') || '—'}</dd>
            <dt className="text-gray-500">OS</dt><dd className="text-gray-200 text-xs">{p.os || '—'}</dd>
            {p.sox_in_scope && <><dt className="text-gray-500">SOX audit</dt><dd className="text-amber-300 text-xs">In scope (ASR)</dd></>}
          </dl>
          <h5 className="text-xs text-gray-500 mt-3 mb-1">Applications ({p.apps.length})</h5>
          {p.apps.length === 0 ? <p className="text-xs text-gray-600">None linked</p> : (
            <ul className="space-y-1">
              {p.apps.map((a) => (
                <li key={a.acronym} className="text-xs text-gray-300">
                  <span className="font-medium text-gray-200">{a.acronym}</span><CmdbFlags p={a} />
                  <span className="text-gray-500"> · {a.name}{a.tier ? ` · ${a.tier}` : ''}</span>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
    </div>
  )
}

// ── Host detail modal ─────────────────────────────────────────────────────────

function HostModal({ host, onClose }: { host: Host; onClose: () => void }) {
  function formatText() {
    const lines = [
      `Host: ${host.host_name}`,
      `Array: ${host.array_name}`,
      `Vendor: ${host.vendor}`,
      `Host Group: ${host.host_group || 'None'}`,
      `IQN: ${host.iqn || 'None'}`,
      `WWN: ${host.wwn || 'None'}`,
      `NQN: ${host.nqn || 'None'}`,
      ...(host.cmdb ? [
        `CMDB server: ${host.cmdb.cmdb_name || 'None'}`,
        `Environment: ${host.cmdb.environment || 'None'}`,
        `Owner team: ${host.cmdb.support_group || 'None'}`,
        `Applications: ${host.cmdb.apps.map((a) => a.acronym).join(', ') || 'None'}`,
      ] : []),
      '',
      `Volumes (${(host.volumes ?? []).length}):`,
      ...(host.volumes ?? []).map((v) => `  - ${v}`),
    ]
    return lines.join('\n')
  }

  function handleDownload() {
    const blob = new Blob([formatText()], { type: 'text/plain' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `${host.array_name}_${host.host_name}.txt`
    a.click()
    URL.revokeObjectURL(url)
  }

  const [copied, setCopied] = useState(false)
  function handleCopy() {
    navigator.clipboard.writeText(formatText())
    setCopied(true)
    setTimeout(() => setCopied(false), 2000)
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm" onClick={onClose}>
      <div className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-2xl mx-4 max-h-[90vh] overflow-y-auto shadow-2xl" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between p-4 border-b border-gray-700">
          <div>
            <h2 className="text-white font-semibold text-lg truncate">{host.host_name}</h2>
            <p className="text-xs text-gray-500 mt-0.5">{host.array_name} · {host.vendor}</p>
          </div>
          <div className="flex items-center gap-2">
            <button onClick={handleCopy} className="text-gray-400 hover:text-white p-1" title="Copy">
              {copied ? <Check size={16} className="text-green-400" /> : <Copy size={16} />}
            </button>
            <button onClick={handleDownload} className="text-gray-400 hover:text-white p-1" title="Download">
              <Download size={16} />
            </button>
            <button onClick={onClose} className="text-gray-400 hover:text-white p-1"><X size={18} /></button>
          </div>
        </div>
        <div className="p-4 space-y-4">
          {/* Volumes */}
          <div>
            <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">
              Mapped Volumes ({(host.volumes ?? []).length})
            </h4>
            {(host.volumes ?? []).length === 0 ? (
              <p className="text-gray-600 text-xs">No volumes mapped</p>
            ) : (
              (host.volumes ?? []).map((v, idx) => (
                <span key={idx} className="inline-block mr-2 mb-1 px-2 py-0.5 bg-gray-800 text-gray-300 rounded text-xs font-mono">
                  {v}
                </span>
              ))
            )}
          </div>

          <CmdbSection p={host.cmdb} />

          {(host.wwn || host.vendor?.toLowerCase() === 'hitachi') && <SanPathSection array={host.array_name} host={host.host_name} />}

          {/* Connection details */}
          <div className="bg-gray-800 rounded-lg p-3">
            <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">Connection Details</h4>
            <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
              <dt className="text-gray-500">Host Group</dt><dd className="text-gray-200">{host.host_group || '—'}</dd>
              <dt className="text-gray-500">iSCSI IQN</dt><dd className="text-gray-200 font-mono text-xs truncate">{host.iqn || '—'}</dd>
              <dt className="text-gray-500">FC WWN</dt><dd className="text-gray-200 font-mono text-xs truncate">{host.wwn || '—'}</dd>
              <dt className="text-gray-500">NVMe NQN</dt><dd className="text-gray-200 font-mono text-xs truncate">{host.nqn || '—'}</dd>
              <dt className="text-gray-500">Last Updated</dt><dd className="text-gray-200">{host.last_updated || '—'}</dd>
            </dl>
          </div>
        </div>
      </div>
    </div>
  )
}

// ── Summary tile (click toggles the matching filter) ──────────────────────────

function Tile({ label, value, sub, tone, active, onClick, hint }: {
  label: string; value: string; sub?: string; tone?: 'amber' | 'red'
  active?: boolean; onClick?: () => void; hint?: string
}) {
  const valueClass = tone === 'amber' ? 'text-amber-300' : tone === 'red' ? 'text-red-300' : 'text-white'
  return (
    <button type="button" onClick={onClick} title={hint} aria-pressed={active}
            className={`card text-left transition-colors hover:border-gray-500 ${active ? 'ring-1 ring-brand-500 border-brand-500/60' : ''}`}>
      <div className="text-xs text-gray-500 uppercase tracking-wide">{label}</div>
      <div className={`text-2xl font-semibold mt-1 ${valueClass}`}>{value}</div>
      {sub && <div className="text-[11px] text-gray-500 mt-0.5">{sub}</div>}
    </button>
  )
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function Hosts() {
  // Deep links (array details, Dashboard): /hosts?array=02yl&sox=1&env=PRODUCTION&owner=…&decom=1&q=…
  const [params] = useSearchParams()
  const [search, setSearch] = useState(params.get('q') || '')
  const [debouncedSearch, setDebouncedSearch] = useState(params.get('q') || '')
  const [arrayFilter, setArrayFilter] = useState(params.get('array') || '')
  const [vendorFilter, setVendorFilter] = useState(params.get('vendor') || '')
  const [envFilter, setEnvFilter] = useState(params.get('env') || '')
  const [ownerFilter, setOwnerFilter] = useState(params.get('owner') || '')
  const [soxOnly, setSoxOnly] = useState(params.get('sox') === '1')
  const [decomOnly, setDecomOnly] = useState(params.get('decom') === '1')
  const [offset, setOffset] = useState(0)
  const [sortBy, setSortBy] = useState('')
  const [sortDir, setSortDir] = useState('asc')
  const [selectedHost, setSelectedHost] = useState<Host | null>(null)

  useEffect(() => {
    const t = setTimeout(() => { setDebouncedSearch(search); setOffset(0) }, 300)
    return () => clearTimeout(t)
  }, [search])

  useEffect(() => { setOffset(0) }, [arrayFilter, vendorFilter, envFilter, ownerFilter, soxOnly, decomOnly])

  const { data: arrays = [] } = useQuery<ArraySummary[]>({
    queryKey: ['arrays'],
    queryFn: () => arraysApi.list(),
    staleTime: 60_000,
  })

  const uniqueArrays = useMemo(() => [...new Set(arrays.map((a) => a.array_name))].sort(), [arrays])
  const uniqueVendors = useMemo(() => [...new Set(arrays.map((a) => a.vendor))].sort(), [arrays])

  // Who depends on the hosts in view (array / vendor scope): tiles + filter options.
  const { data: summary } = useQuery({
    queryKey: ['hosts', 'cmdb-summary', arrayFilter, vendorFilter],
    queryFn: () => hostsApi.cmdbSummary({ array_name: arrayFilter || undefined, vendor: vendorFilter || undefined }),
    staleTime: 5 * 60_000,
  })

  function handleSort(field: string) {
    if (sortBy === field) {
      setSortDir(sortDir === 'asc' ? 'desc' : 'asc')
    } else {
      setSortBy(field)
      setSortDir('asc')
    }
    setOffset(0)
  }

  const { data: result, isLoading, isError, error, refetch } = useQuery({
    queryKey: ['hosts', arrayFilter, debouncedSearch, vendorFilter, envFilter, ownerFilter, soxOnly, decomOnly, offset, sortBy, sortDir],
    queryFn: () => hostsApi.list({
      array_name: arrayFilter || undefined,
      search: debouncedSearch || undefined,
      vendor: vendorFilter || undefined,
      environment: envFilter || undefined,
      owner: ownerFilter || undefined,
      sox: soxOnly || undefined,
      decom: decomOnly || undefined,
      limit: PAGE_SIZE,
      offset,
      sort_by: sortBy || undefined,
      sort_dir: sortDir,
    }),
  })

  const hosts = result?.data ?? []
  const total = result?.total ?? 0
  const cmdbOff = result != null && result.cmdb_available === false
  const cmdbFiltered = !!(envFilter || ownerFilter || soxOnly || decomOnly)
  const sel = 'bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg px-3 py-1.5 focus:outline-none focus:border-brand-500 appearance-none cursor-pointer'

  return (
    <div className="space-y-4">
      <div className="flex flex-col sm:flex-row items-start sm:items-center justify-between gap-3">
        <h2 className="text-xl font-semibold text-white">
          Hosts <span className="text-gray-500 text-sm ml-2">({total.toLocaleString()})</span>
        </h2>
        <div className="flex flex-wrap gap-2">
          <div className="relative">
            <Filter size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-500" />
            <select
              value={vendorFilter}
              onChange={(e) => setVendorFilter(e.target.value)}
              className="bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg pl-8 pr-3 py-1.5 focus:outline-none focus:border-brand-500 appearance-none cursor-pointer"
            >
              <option value="">All vendors</option>
              {uniqueVendors.map((v) => <option key={v} value={v}>{v}</option>)}
            </select>
          </div>
          <select
            value={arrayFilter}
            onChange={(e) => setArrayFilter(e.target.value)}
            className="bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg px-3 py-1.5 focus:outline-none focus:border-brand-500 w-52 appearance-none cursor-pointer"
          >
            <option value="">All arrays</option>
            {uniqueArrays.map((a) => <option key={a} value={a}>{a}</option>)}
          </select>
          <div className="relative">
            <Search size={14} className="absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-500" />
            <input
              type="text"
              placeholder="Search hosts, apps, owners…"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg pl-8 pr-3 py-1.5 focus:outline-none focus:border-brand-500 w-56"
            />
          </div>
        </div>
      </div>

      {summary?.available && (
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <Tile label="Servers in the CMDB" value={summary.match_pct != null ? `${summary.match_pct}%` : '—'}
                sub={`${(summary.matched ?? 0).toLocaleString()} of ${((summary.matched ?? 0) + (summary.unmatched ?? 0)).toLocaleString()} servers${summary.hypervisors ? ` · ${summary.hypervisors.toLocaleString()} hypervisors not counted` : ''}`}
                active={envFilter === 'none'} onClick={() => setEnvFilter(envFilter === 'none' ? '' : 'none')}
                hint="Show hosts with no CMDB match" />
          <Tile label="Production" value={(summary.environments?.find((e) => e.environment === 'PRODUCTION')?.servers ?? 0).toLocaleString()}
                sub="servers" active={envFilter === 'PRODUCTION'}
                onClick={() => setEnvFilter(envFilter === 'PRODUCTION' ? '' : 'PRODUCTION')} hint="Show production hosts" />
          <Tile label="SOX servers" value={(summary.sox_servers ?? 0).toLocaleString()}
                sub={`${(summary.critical_servers ?? 0).toLocaleString()} run a critical app`} tone="amber"
                active={soxOnly} onClick={() => setSoxOnly(!soxOnly)} hint="Show SOX hosts" />
          <Tile label="Being decommissioned" value={(summary.decom_servers ?? 0).toLocaleString()}
                sub="still mapped to storage: reclaim candidates" tone={summary.decom_servers ? 'red' : undefined}
                active={decomOnly} onClick={() => setDecomOnly(!decomOnly)} hint="Show hosts whose server the CMDB is decommissioning" />
        </div>
      )}

      {summary?.available && (
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <select value={envFilter} onChange={(e) => setEnvFilter(e.target.value)} className={sel} aria-label="Environment">
            <option value="">All environments</option>
            {(summary.environments ?? []).map((e) => (
              <option key={e.environment} value={e.environment}>{e.environment} ({e.servers.toLocaleString()})</option>
            ))}
            <option value="none">Not in the CMDB</option>
          </select>
          <select value={ownerFilter} onChange={(e) => setOwnerFilter(e.target.value)} className={`${sel} max-w-[16rem]`} aria-label="Owner team">
            <option value="">All owner teams</option>
            {(summary.owners ?? []).map((o) => (
              <option key={o.team} value={o.team}>{o.team} ({o.servers.toLocaleString()})</option>
            ))}
          </select>
          <label className="inline-flex items-center gap-1.5 text-xs text-gray-300 cursor-pointer select-none">
            <input type="checkbox" checked={soxOnly} onChange={(e) => setSoxOnly(e.target.checked)} className="accent-amber-500" /> SOX only
          </label>
          <label className="inline-flex items-center gap-1.5 text-xs text-gray-300 cursor-pointer select-none">
            <input type="checkbox" checked={decomOnly} onChange={(e) => setDecomOnly(e.target.checked)} className="accent-red-500" /> Being decommissioned
          </label>
          {cmdbFiltered && (
            <button onClick={() => { setEnvFilter(''); setOwnerFilter(''); setSoxOnly(false); setDecomOnly(false) }}
                    className="text-xs text-brand-400 hover:text-brand-300 inline-flex items-center gap-1"><X size={12} /> Clear CMDB filters</button>
          )}
        </div>
      )}

      <div className="card overflow-x-auto">
        {isError ? (
          // Checked before the empty branch — see ErrorState for why an outage
          // must not render as "No hosts found".
          <ErrorState what="hosts" error={error} onRetry={() => refetch()} />
        ) : isLoading ? (
          <p className="text-gray-500 text-sm">Loading...</p>
        ) : hosts.length === 0 ? (
          <p className="text-gray-500 text-sm py-4 text-center">{cmdbFiltered ? 'No hosts match these CMDB filters' : 'No hosts found'}</p>
        ) : (
          <>
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-700/50 bg-gray-800/40">
                  <SortHeader label="Host" field="host_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Array" field="array_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Vendor" field="vendor" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Host Group" field="host_group" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Environment" field="environment" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Application" field="app" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Owner team" field="support_group" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <th className="px-4 py-2 text-left text-xs text-gray-500 uppercase tracking-wide" title="FC WWNs, iSCSI IQNs and NVMe NQNs registered on the array (full list in the host details)">Initiators</th>
                  <th className="px-4 py-2 text-right text-xs text-gray-500 uppercase tracking-wide">Volumes</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-800/50">
                {hosts.map((h) => (
                  <tr
                    key={`${h.array_name}/${h.host_name}`}
                    className="hover:bg-gray-800/30 cursor-pointer transition-colors"
                    onClick={() => setSelectedHost(h)}
                  >
                    <td className="px-4 py-2 font-mono text-xs text-gray-200 hover:text-brand-400">{h.host_name}</td>
                    <td className="px-4 py-2 text-xs text-gray-400">{h.array_name}</td>
                    <td className="px-4 py-2 text-xs">
                      <VendorBadge vendor={h.vendor} />
                    </td>
                    <td className="px-4 py-2 text-xs text-gray-400">{h.host_group || '—'}</td>
                    <td className="px-4 py-2 text-xs"><EnvBadge env={h.cmdb?.environment} /></td>
                    <td className="px-4 py-2 text-xs text-gray-300 whitespace-nowrap">
                      <AppList apps={h.cmdb?.apps ?? []} />
                      {h.cmdb && <CmdbFlags p={h.cmdb} />}
                    </td>
                    <td className="px-4 py-2 text-xs text-gray-400 whitespace-nowrap">{h.cmdb?.support_group || '—'}</td>
                    <td className="px-4 py-2 text-xs text-gray-500 whitespace-nowrap" title={[h.wwn && `WWN ${h.wwn}`, h.iqn && `IQN ${h.iqn}`, h.nqn && `NQN ${h.nqn}`].filter(Boolean).join('\n') || undefined}>{initiators(h)}</td>
                    <td className="px-4 py-2 text-right text-gray-400 text-xs">{(h.volumes ?? []).length}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <Pagination total={total} offset={offset} limit={PAGE_SIZE} onChange={setOffset} />
            <p className="text-[11px] text-gray-600 mt-2">
              {cmdbOff
                ? 'Environment, application and owner team come from the CMDB, which is not available right now.'
                : 'Environment, application and owner team come from the CMDB, matched by host name (about 90% of non-ESX hosts match).'}
            </p>
          </>
        )}
      </div>

      {selectedHost && (
        <HostModal host={selectedHost} onClose={() => setSelectedHost(null)} />
      )}
    </div>
  )
}
