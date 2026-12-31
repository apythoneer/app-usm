import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { X } from 'lucide-react'
import HardwareDiagram from '@/components/hardware/HardwareDiagram'
import CapacityReserveInfo from '@/components/common/CapacityReserveInfo'
import AppsOwnersPanel from './AppsOwnersPanel'
import { AppList, CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import { arraysApi } from '@/api/arrays'
import { volumesApi } from '@/api/volumes'
import { hostsApi } from '@/api/hosts'
import type { ArrayMetrics } from '@/api/types'
import { formatBytes, formatIOPS, formatLatency, formatPct, formatReduction } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'
import { capacityTextClass } from '@/utils/capacity'
import { closeArray, useOpenArray } from './arrayDetail'

// ── Array drilldown modal ─────────────────────────────────────────────────────

export type DrilldownTab = 'overview' | 'hardware' | 'volumes' | 'hosts' | 'apps'

export function ArrayModal({ arrayName, initialTab = 'overview', onClose }: {
  arrayName: string; initialTab?: DrilldownTab; onClose: () => void
}) {
  const [tab, setTab] = useState<DrilldownTab>(initialTab)

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  const { data, isLoading } = useQuery<ArrayMetrics>({
    queryKey: ['array', arrayName],
    queryFn: () => arraysApi.get(arrayName),
  })

  const { data: volResult } = useQuery({
    queryKey: ['volumes', 'drilldown', arrayName],
    queryFn: () => volumesApi.list({ array_name: arrayName, limit: 200 }),
    enabled: tab === 'volumes',
  })

  const { data: hostResult } = useQuery({
    queryKey: ['hosts', 'drilldown', arrayName],
    queryFn: () => hostsApi.list({ array_name: arrayName, limit: 200 }),
    enabled: tab === 'hosts',
  })

  const volumes = volResult?.data ?? []
  const hosts = hostResult?.data ?? []

  const tabs: { key: DrilldownTab; label: string; count?: number }[] = [
    { key: 'overview', label: 'Overview' },
    { key: 'hardware', label: 'Hardware' },
    { key: 'volumes', label: 'Volumes', count: volResult?.total },
    { key: 'hosts', label: 'Hosts', count: hostResult?.total },
    { key: 'apps', label: 'Apps & owners' },
  ]

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 backdrop-blur-sm"
      onClick={onClose}
    >
      <div
        className={`bg-gray-900 border border-gray-700 rounded-xl w-full ${tab === 'hardware' ? 'max-w-6xl' : 'max-w-3xl'} mx-4 max-h-[90vh] overflow-y-auto shadow-2xl transition-[max-width]`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between p-4 border-b border-gray-700">
          <div>
            <h2 className="text-white font-semibold text-lg truncate font-mono">{arrayName}</h2>
            {data && <p className="text-xs text-gray-500 mt-0.5">{data.vendor} · {data.model || 'Unknown model'}</p>}
          </div>
          <button onClick={onClose} className="text-gray-400 hover:text-white p-1" aria-label="Close">
            <X size={18} />
          </button>
        </div>

        {/* Tab bar */}
        <div className="flex gap-1 px-4 pt-3 border-b border-gray-800">
          {tabs.map((t) => (
            <button
              key={t.key}
              onClick={() => setTab(t.key)}
              className={`px-4 py-2 text-xs font-medium rounded-t-lg transition-colors ${
                tab === t.key
                  ? 'bg-gray-800 text-white border border-gray-700 border-b-0'
                  : 'text-gray-500 hover:text-gray-300'
              }`}
            >
              {t.label}
              {t.count != null && <span className="ml-1 text-gray-600">({t.count})</span>}
            </button>
          ))}
        </div>

        {/* Tab content */}
        <div className="p-4">
          {isLoading ? (
            <p className="text-gray-500 text-sm py-4 text-center">Loading…</p>
          ) : !data ? (
            <p className="text-gray-500 text-sm py-4 text-center">No data available</p>
          ) : tab === 'overview' ? (
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              {/* Identity */}
              <div className="col-span-2 bg-gray-800 rounded-lg p-3">
                <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">Identity</h4>
                <dl className="grid grid-cols-2 gap-x-6 gap-y-1.5 text-sm">
                  <dt className="text-gray-500">Array</dt><dd className="text-gray-200 font-mono text-xs">{data.array_name}</dd>
                  <dt className="text-gray-500">Vendor</dt><dd className="text-gray-200 capitalize">{data.vendor}</dd>
                  <dt className="text-gray-500">Model</dt><dd className="text-gray-200">{data.model || '—'}</dd>
                  <dt className="text-gray-500">Firmware</dt><dd className="text-gray-200">{data.firmware_version || '—'}</dd>
                  <dt className="text-gray-500">Data</dt>
                  <dd className={data.data_status === 'stale' ? 'text-amber-400 text-xs' : 'text-gray-200 text-xs'}>
                    {data.data_status === 'stale'
                      ? `Stale — last collected ${fmtDateTime(data.collected_at)}; figures are last known values, not counted in fleet totals`
                      : data.data_status === 'never'
                        ? 'Never collected — no metrics received yet; check credentials and reachability in Settings'
                        : `Reporting — last collected ${fmtDateTime(data.collected_at)}`}
                  </dd>
                  <dt className="text-gray-500">Status</dt>
                  <dd className="text-gray-200" title={data.health_reason || data.array_status || ''}>
                    {(() => { const sc = healthClasses(data.health); return (
                      <span className={`text-xs px-2 py-0.5 rounded-full border ${sc.pill}`}>{sc.label}</span>
                    ) })()}
                  </dd>
                  <dt className="text-gray-500">Uptime</dt><dd className="text-gray-200">{data.uptime_str || '—'}</dd>
                </dl>
              </div>
              {/* Performance */}
              <div className="bg-gray-800 rounded-lg p-3">
                <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">Performance</h4>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
                  <dt className="text-gray-500">Read IOPS</dt><dd className="text-gray-200">{formatIOPS(data.read_iops)}</dd>
                  <dt className="text-gray-500">Write IOPS</dt><dd className="text-gray-200">{formatIOPS(data.write_iops)}</dd>
                  <dt className="text-gray-500">Read Latency</dt><dd className="text-gray-200">{formatLatency(data.read_latency_us)}</dd>
                  <dt className="text-gray-500">Write Latency</dt><dd className="text-gray-200">{formatLatency(data.write_latency_us)}</dd>
                </dl>
              </div>
              {/* Capacity */}
              <div className="bg-gray-800 rounded-lg p-3">
                <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">Capacity</h4>
                <dl className="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
                  <dt className="text-gray-500">Usable (vendor)</dt><dd className="text-gray-200">{formatBytes(data.capacity_total_bytes)}</dd>
                  <dt className="text-gray-500">Effective usable <CapacityReserveInfo size={11} /></dt><dd className="text-gray-200">{formatBytes(data.effective_usable_bytes)}</dd>
                  <dt className="text-gray-500">Used</dt><dd className="text-gray-200">{formatBytes(data.capacity_used_bytes)}</dd>
                  <dt className="text-gray-500">Utilization</dt>
                  <dd className={capacityTextClass(data.effective_util_pct)}
                      title={`${formatPct(data.capacity_used_pct)} of vendor usable`}>
                    {formatPct(data.effective_util_pct)} <span className="text-gray-500 font-normal">of effective</span>
                  </dd>
                  <dt className="text-gray-500">Data Reduction</dt><dd className="text-gray-200">{formatReduction(data.data_reduction)}</dd>
                  <dt className="text-gray-500">Snapshots</dt><dd className="text-gray-200">{formatBytes(data.snapshot_space_bytes)}</dd>
                  <dt className="text-gray-500">Volumes</dt><dd className="text-gray-200">{formatBytes(data.volume_space_bytes)}</dd>
                </dl>
              </div>
            </div>
          ) : tab === 'hardware' ? (
            <HardwareDiagram arrayName={arrayName} />
          ) : tab === 'apps' ? (
            <AppsOwnersPanel arrayName={arrayName} />
          ) : tab === 'volumes' ? (
            <div>
              {volumes.length === 0 ? (
                <p className="text-gray-500 text-sm text-center py-4">No volumes found</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b border-gray-700/50 bg-gray-800/40">
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Volume</th>
                        <th className="px-3 py-1.5 text-right text-xs text-gray-500 uppercase">Size</th>
                        <th className="px-3 py-1.5 text-right text-xs text-gray-500 uppercase">Used</th>
                        <th className="px-3 py-1.5 text-right text-xs text-gray-500 uppercase">Reduction</th>
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Hosts</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-800/50">
                      {volumes.map((v) => (
                        <tr key={v.volume_name} className="hover:bg-gray-800/30">
                          <td className="px-3 py-1.5 text-xs text-gray-200 font-mono truncate max-w-[200px]">{v.volume_name}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-300 text-right">{formatBytes(v.size_bytes)}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-300 text-right">{formatBytes(v.used_bytes)}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-300 text-right">{formatReduction(v.data_reduction)}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-500 truncate max-w-[150px]">
                            {(v.hosts ?? []).slice(0, 2).join(', ') || '—'}
                            {(v.hosts ?? []).length > 2 && ` +${(v.hosts ?? []).length - 2}`}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          ) : (
            /* hosts tab */
            <div>
              {hosts.length === 0 ? (
                <p className="text-gray-500 text-sm text-center py-4">No hosts found</p>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="border-b border-gray-700/50 bg-gray-800/40">
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Host</th>
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Group</th>
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Environment</th>
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Application</th>
                        <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">WWN</th>
                        <th className="px-3 py-1.5 text-right text-xs text-gray-500 uppercase">Volumes</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-800/50">
                      {hosts.map((h) => (
                        <tr key={h.host_name} className="hover:bg-gray-800/30">
                          <td className="px-3 py-1.5 text-xs text-gray-200 font-mono">{h.host_name}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-400">{h.host_group || '—'}</td>
                          <td className="px-3 py-1.5 text-xs"><EnvBadge env={h.cmdb?.environment} /></td>
                          <td className="px-3 py-1.5 text-xs text-gray-300 whitespace-nowrap"><AppList apps={h.cmdb?.apps ?? []} />{h.cmdb && <CmdbFlags p={h.cmdb} />}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-500 font-mono truncate max-w-[200px]">{h.wwn || h.iqn || '—'}</td>
                          <td className="px-3 py-1.5 text-xs text-gray-400 text-right">{(h.volumes ?? []).length}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  )
}

// Single source of truth for the unified health category → colour. The backend
// computes `health` (healthy | warning | critical | offline); the raw vendor
// `array_status` is kept only as a fallback tooltip. Four states, one palette:
//   healthy → green · warning → yellow · critical → red · offline → gray.
export function healthClasses(health?: string): { dot: string; pill: string; label: string } {
  switch ((health || '').trim().toLowerCase()) {
    case 'healthy':
      return { dot: 'bg-green-400', pill: 'bg-green-500/10 text-green-400 border-green-500/20', label: 'Healthy' }
    case 'warning':
      return { dot: 'bg-yellow-400', pill: 'bg-yellow-500/10 text-yellow-400 border-yellow-500/20', label: 'Warning' }
    case 'critical':
      return { dot: 'bg-red-400', pill: 'bg-red-500/10 text-red-400 border-red-500/20', label: 'Critical' }
    case 'offline':
      return { dot: 'bg-gray-500', pill: 'bg-gray-500/10 text-gray-400 border-gray-500/20', label: 'Offline' }
    default:
      return { dot: 'bg-gray-600', pill: 'bg-gray-500/10 text-gray-500 border-gray-500/20', label: 'Unknown' }
  }
}

/** Renders the array detail dialog for whatever openArray() last asked for (one per app). */
export default function ArrayModalHost() {
  const open = useOpenArray()
  if (!open) return null
  return <ArrayModal key={`${open.name}:${open.tab}`} arrayName={open.name} initialTab={open.tab} onClose={closeArray} />
}
