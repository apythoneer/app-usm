import { useQuery } from '@tanstack/react-query'
import { KeyRound } from 'lucide-react'
import { lifecycleApi, type CvoLicence } from '@/api/lifecycle'
import { Meter, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { openArray } from '@/components/arrays/arrayDetail'
import { formatTB as tb } from '@/utils/formatters'
import { fmtDay } from '@/utils/time'

const LEVEL: Record<string, { status: StatusKey; label: string }> = {
  expired: { status: 'critical', label: 'Expired' },
  critical: { status: 'critical', label: 'Renew now' },
  warning: { status: 'warning', label: 'Renew soon' },
  ok: { status: 'good', label: 'Current' },
}

function Term({ c }: { c: CvoLicence }) {
  const l = c.licence
  if (!l || !l.expires_at) {
    return <span className="text-gray-500">not read yet</span>
  }
  const lv = LEVEL[l.level ?? 'ok']
  const d = l.days_left ?? 0
  return (
    <span className="flex flex-col gap-0.5">
      <span className="text-gray-200 tabular-nums">{fmtDay(l.expires_at)}{l.evaluation ? ' · evaluation' : ''}</span>
      <StatusLabel status={lv.status} className="text-[11px]">
        {lv.label} · {d < 0 ? `ended ${-d} days ago` : `${d} days left`}
      </StatusLabel>
    </span>
  )
}

function Used({ c }: { c: CvoLicence }) {
  if (c.used_pct == null) return <span className="text-gray-500">—</span>
  return (
    <div className="min-w-[150px]">
      <Meter pct={c.used_pct} label={`${c.used_pct.toFixed(0)}% of usable used`} />
      <span className="mt-1 block text-[11px] text-gray-400 tabular-nums">
        {tb(c.used_tib)} of {tb(c.usable_tib)} · {c.used_pct.toFixed(0)}%
      </span>
    </div>
  )
}

/** Capacity page: Cloud Volumes ONTAP licence term per CVO (read from ONTAP by the
 *  collector) beside each CVO's own capacity. Renders nothing until a CVO is known. */
export default function CvoLicensesPanel() {
  const { data } = useQuery({ queryKey: ['cvo-licensing'], queryFn: lifecycleApi.cvo, staleTime: 10 * 60_000, retry: false })
  const live = (data?.items ?? []).filter((i) => i.enabled)   // disabled CVOs are left out
  if (!data || !live.length) return null
  const due = data.counts.expired + data.counts.critical + data.counts.warning

  return (
    <div className="card">
      <div className="flex flex-wrap items-baseline justify-between gap-2 mb-3">
        <h3 className="text-sm font-semibold text-gray-300 inline-flex items-center gap-2">
          <KeyRound size={14} className="text-gray-500" aria-hidden />
          Cloud Volumes ONTAP licences
          <span className="text-xs font-normal text-gray-500">licence term from ONTAP, capacity from ORBITS</span>
        </h3>
        <span className="text-[11px] text-gray-500">
          {live.length} CVOs · {due ? `${due} to renew within ${data.warn_days} days` : 'none due within 90 days'}
          {data.counts.unknown ? ` · ${data.counts.unknown} not read yet` : ''}
        </span>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-left text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
              <th className="px-3 py-1.5 font-medium">CVO</th>
              <th className="px-3 py-1.5 font-medium">Licence ends</th>
              <th className="px-3 py-1.5 font-medium text-right">Nodes</th>
              <th className="px-3 py-1.5 font-medium">Used of usable</th>
              <th className="px-3 py-1.5 font-medium text-right">Provisioned</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/60">
            {live.map((c) => (
              <tr key={c.array_name} className="hover:bg-gray-800/30 align-top">
                <td className="px-3 py-2">
                  <button onClick={() => openArray(c.array_name)} className="font-mono text-gray-200 hover:text-brand-300 text-left">
                    {c.array_name}
                  </button>
                  <span className="block text-[11px] text-gray-500">
                    {c.site ?? '—'}{!c.reporting ? ' · not reporting' : ''}
                  </span>
                </td>
                <td className="px-3 py-2"><Term c={c} /></td>
                <td className="px-3 py-2 text-right text-gray-300 tabular-nums">{c.licence?.nodes ?? '—'}</td>
                <td className="px-3 py-2"><Used c={c} /></td>
                <td className="px-3 py-2 text-right text-gray-200 tabular-nums whitespace-nowrap">
                  {tb(c.provisioned_tib)}
                  {c.provisioned_pct != null && (
                    <span className="block text-[11px] text-gray-500">{c.provisioned_pct.toFixed(0)}% of usable</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
          <tfoot>
            <tr className="border-t border-gray-800 text-gray-400">
              <td className="px-3 py-2 font-medium" colSpan={3}>All enabled CVOs</td>
              <td className="px-3 py-2 tabular-nums">{tb(data.totals.used_tib)} of {tb(data.totals.usable_tib)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{tb(data.totals.provisioned_tib)}</td>
            </tr>
          </tfoot>
        </table>
      </div>
      <p className="mt-2 text-[11px] text-gray-500">
        The licence end date is the CVO licence (ONTAP "cloud" package) read from each CVO every collection cycle.
        Licensed capacity isn't reported by ONTAP; it is held in the NetApp Console's Digital Wallet, which ORBITS
        can't read yet. Provisioned is the total size of the CVO's volumes; it can exceed usable because volumes are
        thin and cold data tiers to object storage.
      </p>
    </div>
  )
}
