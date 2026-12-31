import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { AlertTriangle, Download, Server } from 'lucide-react'
import { arraysApi } from '@/api/arrays'
import { lifecycleApi } from '@/api/lifecycle'
import { backupApi } from '@/api/backup'
import { schedulerApi, collectorReach } from '@/api/scheduler'
import { replicationApi } from '@/api/replication'
import { quotasApi } from '@/api/quotas'
import { pathsApi } from '@/api/paths'
import { objectStorageApi } from '@/api/objectStorage'
import { sanApi } from '@/api/san'
import { protectionApi } from '@/api/protection'
import { inventoryApi } from '@/api/inventory'
import { fmtDateTime } from '@/utils/time'
import KpiTiles from '@/components/overview/KpiTiles'
import CapacityChart from '@/components/overview/CapacityChart'
import NeedsAttention from '@/components/overview/NeedsAttention'
import { SiteUse, FullestArrays, CollectorReachPanel } from '@/components/overview/FleetPanels'
import ExpiringTable from '@/components/overview/ExpiringTable'
import LicenceMeters from '@/components/overview/LicenceMeters'
import { siteOf } from '@/components/overview/ui'

/** Overview: what needs attention today, fleet health and capacity at a glance.
 *  The full array list lives on the Fleet page. */
export default function Dashboard() {
  const fleetQ = useQuery({ queryKey: ['fleet-stats'], queryFn: () => arraysApi.fleetStats() })
  const rowsQ = useQuery({ queryKey: ['arrays-table'], queryFn: () => arraysApi.table() })
  const trendQ = useQuery({ queryKey: ['daily-trend', 90], queryFn: () => arraysApi.dailyTrend(90), refetchInterval: false, staleTime: 10 * 60_000 })
  const breakdownQ = useQuery({ queryKey: ['capacity-breakdown'], queryFn: () => arraysApi.capacityBreakdown() })
  const lifeQ = useQuery({ queryKey: ['lifecycle', 'expiring'], queryFn: () => lifecycleApi.expiring(), staleTime: 10 * 60_000, refetchInterval: 30 * 60_000 })
  const pure1Q = useQuery({ queryKey: ['pure1-licensing'], queryFn: lifecycleApi.pure1, staleTime: 10 * 60_000, retry: false })
  const backupQ = useQuery({ queryKey: ['backup', 'status'], queryFn: backupApi.status, retry: false })
  const schedQ = useQuery({ queryKey: ['scheduler'], queryFn: schedulerApi.status })
  const replQ = useQuery({ queryKey: ['replication'], queryFn: replicationApi.list, staleTime: 5 * 60_000, retry: false })
  const quotaQ = useQuery({ queryKey: ['quota-summary'], queryFn: quotasApi.summary, staleTime: 5 * 60_000, retry: false })
  const pathQ = useQuery({ queryKey: ['paths-summary'], queryFn: pathsApi.summary, staleTime: 5 * 60_000, retry: false })
  const objQ = useQuery({ queryKey: ['object-storage'], queryFn: objectStorageApi.get, staleTime: 5 * 60_000, retry: false })
  const sanQ = useQuery({ queryKey: ['san-summary'], queryFn: sanApi.summary, staleTime: 5 * 60_000, retry: false })
  const invQ = useQuery({ queryKey: ['inventory-summary'], queryFn: inventoryApi.summary, staleTime: 5 * 60_000, retry: false })
  const protQ = useQuery({ queryKey: ['protection-summary'], queryFn: protectionApi.summary, staleTime: 5 * 60_000, retry: false })
  const bkInsQ = useQuery({ queryKey: ['backup', 'insights'], queryFn: backupApi.insights, staleTime: 10 * 60_000, retry: false })
  const [exporting, setExporting] = useState(false)

  const fleet = fleetQ.data, rows = rowsQ.data
  const reach = collectorReach(schedQ.data)
  const vendors = new Set((rows ?? []).map((r) => r.vendor)).size
  const sites = [...new Set((rows ?? []).map((r) => siteOf(r.group)))]
  const dcs = sites.filter((s) => !['AWS', 'Azure', 'GCP', 'Cloud', 'Unassigned'].includes(s)).length
  const clouds = sites.filter((s) => ['AWS', 'Azure', 'GCP'].includes(s))
  const asOf = trendQ.data?.last_collected

  const exportXlsx = async () => {
    setExporting(true)
    try { await arraysApi.exportCapacityXlsx() } catch { toast.error('Capacity report download failed') } finally { setExporting(false) }
  }

  return (
    <div className="flex flex-col gap-[18px]">
      <header className="flex flex-wrap items-end justify-between gap-3.5">
        <div className="flex flex-col gap-1">
          <h1 className="text-2xl font-semibold tracking-tight text-gray-100">Fleet overview</h1>
          <span className="text-[13px] text-gray-400">
            {fleet ? `${fleet.total_arrays} arrays` : 'Loading…'}
            {vendors > 0 && ` · ${vendors} vendors`}
            {dcs > 0 && ` · ${dcs} data centres${clouds.length ? ` + ${clouds.join(', ')}` : ''}`}
            {asOf && ` · data as of ${fmtDateTime(asOf, { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}`}
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <Link to="/fleet" className="flex items-center gap-2 bg-gray-900 border border-gray-800 hover:border-gray-700 rounded-lg px-3 py-2 text-[13px] text-gray-300">
            <Server size={14} aria-hidden />All arrays
          </Link>
          <button onClick={exportXlsx} disabled={exporting}
                  className="flex items-center gap-2 bg-gray-900 border border-gray-800 hover:border-gray-700 rounded-lg px-3 py-2 text-[13px] text-gray-300 disabled:opacity-60">
            <Download size={14} aria-hidden />{exporting ? 'Preparing…' : 'Capacity report (Excel)'}
          </button>
        </div>
      </header>

      {/* An outage must never render as an empty, all-clear fleet. */}
      {(fleetQ.isError || rowsQ.isError) && (
        <div role="alert" className="flex items-center gap-2 text-xs px-3 py-2 rounded-lg border border-red-500/30 bg-red-500/10 text-red-300">
          <AlertTriangle size={14} className="shrink-0" aria-hidden />
          {fleetQ.isError ? 'Fleet stats are unavailable' : 'The array list is unavailable'}: the figures below may be stale or incomplete, not a healthy fleet.
        </div>
      )}

      <KpiTiles fleet={fleet} rows={rows} trend={trendQ.data} backup={backupQ.data} />

      <div className="flex flex-wrap gap-3.5">
        <CapacityChart trend={trendQ.data} />
        <NeedsAttention fleet={fleet} rows={rows} lifecycle={lifeQ.data} pure1={pure1Q.data} reach={reach} replication={replQ.data}
          quotas={quotaQ.data} objects={objQ.data} paths={pathQ.data} san={sanQ.data} inventory={invQ.data} protection={protQ.data}
          backup={bkInsQ.data} />
      </div>

      <div className="grid gap-3.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))' }}>
        <SiteUse breakdown={breakdownQ.data} />
        <FullestArrays rows={rows} />
        <CollectorReachPanel reach={reach} />
      </div>

      <div className="flex flex-wrap gap-3.5">
        <ExpiringTable data={lifeQ.data} isError={lifeQ.isError} />
        <LicenceMeters data={pure1Q.data} />
      </div>
    </div>
  )
}
