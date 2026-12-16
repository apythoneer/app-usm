import { Link } from 'react-router-dom'
import type { Pure1Response } from '@/api/lifecycle'
import { fmtDay } from '@/utils/time'
import { relDays } from './lifecycleGroups'
import { Panel, StatusIcon, STATUS, ACCENT, type StatusKey } from './ui'

function state(pct: number): { status: StatusKey; label: string } {
  if (pct > 100) return { status: 'critical', label: 'Over reservation' }
  if (pct >= 85) return { status: 'warning', label: 'Near reservation' }
  return { status: 'good', label: 'Within reservation' }
}

const tib = (n: number) => n.toLocaleString(undefined, { maximumFractionDigits: 0 })

/** Overview: Pure Evergreen licences as meters (reserved vs effective used). */
export default function LicenceMeters({ data }: { data?: Pure1Response }) {
  if (!data || (!data.licenses.length && !data.subscriptions.length)) return null
  const licensed = new Set(data.licenses.map((l) => l.subscription))
  const ending = data.subscriptions.filter((s) => !licensed.has(s.name) && s.days_left != null && s.days_left <= 90)

  return (
    <Panel id="lic" title="Pure Evergreen licences" className="flex-[2_1_380px]"
      aside={<Link to="/capacity" className="text-brand-400 hover:text-brand-300">from Pure1 · details</Link>}>
      <div className="flex flex-col gap-4">
        {data.licenses.map((l) => {
          if (l.used_pct == null || l.reserved_tib == null || l.effective_used_tib == null) return null
          const pct = l.used_pct, scale = Math.max(100, pct), st = state(pct)
          return (
            <div key={l.name} className="flex flex-col gap-2">
              <div className="flex justify-between gap-2 items-baseline text-[13.5px]">
                <span className="flex flex-col min-w-0">
                  <b className="font-semibold text-gray-100 truncate">{l.name}</b>
                  <span className="text-xs text-gray-500">{l.service_tier ?? 'Evergreen//One'} · {l.subscription} · {l.array_count} arrays</span>
                </span>
                {l.expiration_date && (
                  <span className="text-xs text-gray-300 whitespace-nowrap tabular-nums">
                    ends {fmtDay(l.expiration_date)}{l.days_left != null && <span className="text-gray-500"> ({relDays(l.days_left)})</span>}
                  </span>
                )}
              </div>
              <div className="relative h-2.5 rounded-full bg-[#232a35]" role="img" aria-label={`${pct.toFixed(0)}% of reservation used`}>
                <div className="absolute inset-y-0 left-0 rounded-full"
                     style={{ width: `${(pct / scale) * 100}%`, background: pct > 100 ? STATUS.critical.fill : ACCENT }} />
                <div className="absolute w-0.5 bg-gray-100" style={{ left: `${(100 / scale) * 100}%`, top: -4, bottom: -4 }} />
              </div>
              <div className="flex justify-between gap-2 text-xs tabular-nums text-gray-300">
                <span className="inline-flex items-center gap-1.5" style={{ color: STATUS[st.status].color }}>
                  <StatusIcon status={st.status} size={12} />{pct.toFixed(0)}% · {st.label}
                </span>
                <span>{tib(l.effective_used_tib)} of {tib(l.reserved_tib)} TiB reserved</span>
              </div>
            </div>
          )
        })}
        {ending.map((s) => (
          <div key={s.name} className="flex items-center gap-2 text-[12.5px] text-gray-300 border-t border-gray-800 pt-2.5">
            <StatusIcon status={(s.days_left ?? 0) <= 30 ? 'critical' : 'warning'} />
            <span>
              {s.service ?? 'Subscription'} {s.name} ({data.arrays.filter((a) => a.subscription_name === s.name).length} arrays)
              ends {fmtDay(s.expiration_date)}, no capacity reservation
            </span>
          </div>
        ))}
        <span className="text-[11.5px] text-gray-500">
          White tick = 100% of the reservation; usage past it is billed on demand. Effective capacity (after data reduction).
        </span>
      </div>
    </Panel>
  )
}
