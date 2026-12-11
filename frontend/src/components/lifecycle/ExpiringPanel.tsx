import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { XCircle, AlertTriangle, Clock, CalendarClock, ShieldCheck, KeyRound, FileBadge, Wrench } from 'lucide-react'
import { lifecycleApi, type LifecycleItem, type LifecycleKind, type LifecycleLevel } from '@/api/lifecycle'
import { fmtDateTime } from '@/utils/time'

// Reserved status colours (same as Backup Operations), always with an icon + label.
const LEVEL: Record<LifecycleLevel, { label: string; color: string; Icon: typeof XCircle }> = {
  expired:  { label: 'Expired',      color: '#dc3c3d', Icon: XCircle },
  critical: { label: 'Within 30 days', color: '#f18a59', Icon: AlertTriangle },
  warning:  { label: 'Coming up',    color: '#fbb315', Icon: Clock },
}

const KIND: Record<LifecycleKind, { label: string; Icon: typeof XCircle }> = {
  certificate: { label: 'Certificate', Icon: FileBadge },
  license:     { label: 'Licence',     Icon: KeyRound },
  support:     { label: 'Support',     Icon: ShieldCheck },
  maintenance: { label: 'Maintenance', Icon: Wrench },
  eosl:        { label: 'End of support', Icon: CalendarClock },
}

const COLLAPSED = 6

function when(i: LifecycleItem): string {
  const d = i.days_left
  if (d < 0) return `${-d} day${d === -1 ? '' : 's'} ago`
  if (d === 0) return 'today'
  return `in ${d} day${d === 1 ? '' : 's'}`
}

function Row({ i }: { i: LifecycleItem }) {
  const lv = LEVEL[i.level]
  const kind = KIND[i.kind]
  return (
    <tr className="hover:bg-gray-800/30">
      <td className="px-3 py-1.5 whitespace-nowrap">
        <span className="inline-flex items-center gap-1.5 text-xs font-medium" style={{ color: lv.color }}>
          <lv.Icon size={13} aria-hidden />{lv.label}
        </span>
      </td>
      <td className="px-3 py-1.5 text-xs text-gray-200">
        <span className="inline-flex items-center gap-1.5">
          <kind.Icon size={12} className="text-gray-500 shrink-0" aria-hidden />
          <span>{i.item}</span>
        </span>
        {i.detail && <span className="block text-[11px] text-gray-500 truncate max-w-[420px]" title={i.detail}>{i.detail}</span>}
      </td>
      <td className="px-3 py-1.5 text-xs text-gray-300 whitespace-nowrap">
        {i.system}
        <span className="block text-[11px] text-gray-500">{i.vendor}{i.array_name ? '' : ' · not an ORBITS array'}</span>
      </td>
      <td className="px-3 py-1.5 text-xs text-gray-300 whitespace-nowrap tabular-nums">
        {fmtDateTime(i.expires_at, { year: 'numeric', month: 'short', day: 'numeric' })}
        <span className="block text-[11px] text-gray-500">{when(i)}</span>
      </td>
    </tr>
  )
}

/** Dashboard panel: licences, support, certificates and EOSL dates expired or expiring soon. */
export default function ExpiringPanel() {
  const [open, setOpen] = useState(false)
  const { data, isError } = useQuery({
    queryKey: ['lifecycle', 'expiring'],
    queryFn: () => lifecycleApi.expiring(),
    staleTime: 10 * 60_000,
    refetchInterval: 30 * 60_000,
  })

  if (isError) {
    return (
      <div className="card text-xs text-red-300 flex items-center gap-2" role="alert">
        <AlertTriangle size={14} aria-hidden /> Expiry dates are unavailable right now; this is not an all-clear.
      </div>
    )
  }
  if (!data || data.items.length === 0) return null

  const failed = Object.entries(data.sources).filter(([, v]) => v !== 'ok').map(([k]) => k)
  const shown = open ? data.items : data.items.slice(0, COLLAPSED)
  const h = data.horizon_days

  return (
    <div className="card">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
        <div className="flex flex-wrap items-center gap-3">
          <h3 className="text-sm font-semibold text-gray-300 inline-flex items-center gap-2">
            <CalendarClock size={15} className="text-blue-400" aria-hidden /> Expiring soon
          </h3>
          {(Object.keys(LEVEL) as LifecycleLevel[]).filter((l) => data.counts[l] > 0).map((l) => {
            const lv = LEVEL[l]
            return (
              <span key={l} className="inline-flex items-center gap-1 text-xs text-gray-300">
                <lv.Icon size={12} style={{ color: lv.color }} aria-hidden />
                <span className="tabular-nums font-medium">{data.counts[l]}</span> {lv.label.toLowerCase()}
              </span>
            )
          })}
        </div>
        {data.items.length > COLLAPSED && (
          <button onClick={() => setOpen((v) => !v)} className="text-xs text-blue-400 hover:underline">
            {open ? 'Show fewer' : `Show all ${data.items.length}`}
          </button>
        )}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-left">
          <thead>
            <tr className="text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
              <th className="px-3 py-1.5 font-medium">Status</th>
              <th className="px-3 py-1.5 font-medium">What</th>
              <th className="px-3 py-1.5 font-medium">System</th>
              <th className="px-3 py-1.5 font-medium">Expires</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/50">
            {shown.map((i, n) => <Row key={`${i.kind}|${i.system}|${i.item}|${i.detail}|${n}`} i={i} />)}
          </tbody>
        </table>
      </div>
      <p className="text-[11px] text-gray-600 mt-2">
        Certificates, licences and support show from {h.certificate} days out, maintenance from {h.maintenance}, end of support from {h.eosl}.
        Sources: array inventory (EOSL / maintenance) and the storage-ops platform (StorageGRID, Pure and ONTAP, refreshed daily).
        {failed.length > 0 && <span className="text-amber-400"> Not available right now: {failed.join(', ')}.</span>}
      </p>
    </div>
  )
}
