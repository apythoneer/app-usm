import { useState } from 'react'
import type { LifecycleResponse } from '@/api/lifecycle'
import { vendorName } from '@/utils/formatters'
import { fmtDay } from '@/utils/time'
import { openArray } from '@/components/arrays/arrayDetail'
import { groupLifecycle, relDays, type LifecycleGroup } from './lifecycleGroups'
import { Panel, StatusLabel, type StatusKey } from './ui'

const COLLAPSED = 8
const LEVEL: Record<LifecycleGroup['level'], { label: string; status: StatusKey }> = {
  expired: { label: 'Expired', status: 'expired' },
  critical: { label: 'Critical', status: 'critical' },
  warning: { label: 'Warning', status: 'warning' },
}

function systems(g: LifecycleGroup) {
  const shown = g.systems.slice(0, 3).join(', ')
  return g.systems.length > 3 ? `${shown} +${g.systems.length - 3}` : shown
}

function ends(g: LifecycleGroup) {
  const a = fmtDay(g.first.expires_at), b = fmtDay(g.last.expires_at)
  if (a === b) return { date: a, rel: relDays(g.first.days_left) }
  // Same year: "14 Jul to 13 Nov 2026"
  const short = g.first.expires_at.slice(0, 4) === g.last.expires_at.slice(0, 4)
    ? fmtDay(g.first.expires_at, { day: 'numeric', month: 'short' }) : a
  const lo = g.first.days_left, hi = g.last.days_left
  const rel = hi < 0 ? `${-hi} to ${-lo} days ago` : lo > 0 ? `in ${lo} to ${hi} days` : `${relDays(lo)} to ${relDays(hi)}`
  return { date: `${short} to ${b}`, rel }
}

/** Overview: licences, support, certificates and end-of-support dates, grouped. */
export default function ExpiringTable({ data, isError }: { data?: LifecycleResponse; isError: boolean }) {
  const [all, setAll] = useState(false)
  const groups = data ? groupLifecycle(data.items) : []
  const shown = all ? groups : groups.slice(0, COLLAPSED)
  const failed = data ? Object.entries(data.sources).filter(([, v]) => v !== 'ok').map(([k]) => k) : []
  const c = data?.counts

  return (
    <Panel id="exp" title="Expiring soon" className="flex-[3_1_660px]"
      aside={c && <span className="tabular-nums">{c.expired} expired · {c.critical} within {data?.critical_days ?? 30} days · {c.warning} later</span>}>
      {isError ? (
        <p className="text-sm text-[#f06a6b]" role="alert">Expiry dates are unavailable right now; this is not an all-clear.</p>
      ) : !data ? (
        <p className="text-sm text-gray-500">Loading…</p>
      ) : groups.length === 0 ? (
        <p className="text-sm text-gray-400">Nothing expired or expiring within the horizon.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[600px] table-fixed text-[13px]">
            <thead>
              <tr className="text-left text-[11px] uppercase tracking-[.04em] text-gray-500 border-b border-gray-800">
                <th scope="col" className="w-[14%] font-medium pb-2 pr-3">Status</th>
                <th scope="col" className="w-[29%] font-medium pb-2 pr-3">What</th>
                <th scope="col" className="w-[30%] font-medium pb-2 pr-3">System</th>
                <th scope="col" className="w-[27%] font-medium pb-2 text-right">Ends</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((g) => {
                const lv = LEVEL[g.level], e = ends(g)
                return (
                  <tr key={g.key} className="border-b border-[#1f242d] last:border-0 align-top">
                    <td className="py-2.5 pr-3"><StatusLabel status={lv.status} className="font-medium">{lv.label}</StatusLabel></td>
                    <td className="py-2.5 pr-3 text-gray-100">
                      {g.title}
                      <span className="block text-[11.5px] text-gray-500 truncate" title={g.detail || undefined}>
                        {vendorName(g.vendor)}{g.detail ? ` · ${g.detail}` : ''}
                      </span>
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-[12.5px] text-gray-200 break-words" title={g.systems.join(', ')}>
                      {g.arrayName
                        ? <button className="hover:text-brand-400 text-left" onClick={() => openArray(g.arrayName!)}>{systems(g)}</button>
                        : systems(g)}
                    </td>
                    <td className="py-2.5 text-right tabular-nums text-gray-200 whitespace-nowrap">
                      {e.date}<span className="block text-[11.5px] text-gray-500">{e.rel}</span>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-gray-500">
        <span>
          Licences, support and certificates from {data?.horizon_days.certificate ?? 90} days out, end of support from {data?.horizon_days.eosl ?? 365}.
          {failed.length > 0 && <span className="text-[#fbb315]"> Not available right now: {failed.join(', ')}.</span>}
        </span>
        {groups.length > COLLAPSED && (
          <button onClick={() => setAll((v) => !v)} className="text-brand-400 hover:text-brand-300">
            {all ? 'Show fewer' : `Show all ${groups.length} (${data?.items.length} items)`}
          </button>
        )}
      </div>
    </Panel>
  )
}
