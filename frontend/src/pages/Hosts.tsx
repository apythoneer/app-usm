import { useState, useEffect, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Search, Filter, ChevronUp, ChevronDown, X, Download, Copy, Check } from 'lucide-react'
import ErrorState from '@/components/common/ErrorState'
import Pagination from '@/components/common/Pagination'
import VendorBadge from '@/components/common/VendorBadge'
import { arraysApi } from '@/api/arrays'
import { hostsApi } from '@/api/hosts'
import type { ArraySummary, Host, CmdbProfile } from '@/api/types'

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

function CmdbFlags({ p }: { p: { sox?: boolean; bia?: boolean; critical?: boolean } }) {
  const f = [p.sox && 'SOX', p.bia && 'BIA', p.critical && 'Critical'].filter(Boolean) as string[]
  return (
    <>
      {f.map((x) => (
        <span key={x} className="ml-1 text-[10px] font-semibold px-1 py-px rounded border border-amber-500/40 text-amber-300 bg-amber-500/10">{x}</span>
      ))}
    </>
  )
}

function EnvBadge({ env }: { env?: string | null }) {
  if (!env) return <span className="text-gray-600">—</span>
  const prod = env === 'PRODUCTION'
  return (
    <span className={`text-[10px] font-semibold px-1.5 py-0.5 rounded border ${prod
      ? 'border-blue-500/40 text-blue-300 bg-blue-500/10' : 'border-gray-600 text-gray-300 bg-gray-800'}`}>{env}</span>
  )
}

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

// ── Main page ─────────────────────────────────────────────────────────────────

export default function Hosts() {
  const [search, setSearch] = useState('')
  const [debouncedSearch, setDebouncedSearch] = useState('')
  const [arrayFilter, setArrayFilter] = useState('')
  const [vendorFilter, setVendorFilter] = useState('')
  const [offset, setOffset] = useState(0)
  const [sortBy, setSortBy] = useState('')
  const [sortDir, setSortDir] = useState('asc')
  const [selectedHost, setSelectedHost] = useState<Host | null>(null)

  useEffect(() => {
    const t = setTimeout(() => { setDebouncedSearch(search); setOffset(0) }, 300)
    return () => clearTimeout(t)
  }, [search])

  useEffect(() => { setOffset(0) }, [arrayFilter, vendorFilter])

  const { data: arrays = [] } = useQuery<ArraySummary[]>({
    queryKey: ['arrays'],
    queryFn: () => arraysApi.list(),
    staleTime: 60_000,
  })

  const uniqueArrays = useMemo(() => [...new Set(arrays.map((a) => a.array_name))].sort(), [arrays])
  const uniqueVendors = useMemo(() => [...new Set(arrays.map((a) => a.vendor))].sort(), [arrays])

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
    queryKey: ['hosts', arrayFilter, debouncedSearch, vendorFilter, offset, sortBy, sortDir],
    queryFn: () => hostsApi.list({
      array_name: arrayFilter || undefined,
      search: debouncedSearch || undefined,
      vendor: vendorFilter || undefined,
      limit: PAGE_SIZE,
      offset,
      sort_by: sortBy || undefined,
      sort_dir: sortDir,
    }),
  })

  const hosts = result?.data ?? []
  const total = result?.total ?? 0
  const cmdbOff = result != null && result.cmdb_available === false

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
              placeholder="Search hosts..."
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg pl-8 pr-3 py-1.5 focus:outline-none focus:border-brand-500 w-48"
            />
          </div>
        </div>
      </div>

      <div className="card overflow-x-auto">
        {isError ? (
          // Checked before the empty branch — see ErrorState for why an outage
          // must not render as "No hosts found".
          <ErrorState what="hosts" error={error} onRetry={() => refetch()} />
        ) : isLoading ? (
          <p className="text-gray-500 text-sm">Loading...</p>
        ) : hosts.length === 0 ? (
          <p className="text-gray-500 text-sm py-4 text-center">No hosts found</p>
        ) : (
          <>
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-700/50 bg-gray-800/40">
                  <SortHeader label="Host" field="host_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Array" field="array_name" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Vendor" field="vendor" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <SortHeader label="Host Group" field="host_group" sortBy={sortBy} sortDir={sortDir} onSort={handleSort} />
                  <th className="px-4 py-2 text-left text-xs text-gray-500 uppercase tracking-wide" title="CMDB environment of the server behind this host">Environment</th>
                  <th className="px-4 py-2 text-left text-xs text-gray-500 uppercase tracking-wide" title="Applications linked to the server in the CMDB">Application</th>
                  <th className="px-4 py-2 text-left text-xs text-gray-500 uppercase tracking-wide" title="Owning support team in the CMDB">Owner team</th>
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
                    <td className="px-4 py-2 text-xs text-gray-300 whitespace-nowrap"
                        title={h.cmdb?.apps.map((a) => `${a.acronym}: ${a.name}`).join('\n') || undefined}>
                      {h.cmdb?.apps.length
                        ? <>{h.cmdb.apps.slice(0, 2).map((a) => a.acronym).join(', ')}{h.cmdb.apps.length > 2 && <span className="text-gray-500"> +{h.cmdb.apps.length - 2}</span>}</>
                        : <span className="text-gray-600">—</span>}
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
