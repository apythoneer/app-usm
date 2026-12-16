import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, CheckCircle2, KeyRound, XCircle } from 'lucide-react'
import { lifecycleApi, type Pure1Licence, type Pure1Subscription } from '@/api/lifecycle'
import { formatTB as tb } from '@/utils/formatters'
import { fmtDateTime } from '@/utils/time'

// Reserved status colours, always with an icon + label (never colour alone).
const OVER = { label: 'Over reservation', color: '#dc3c3d', Icon: XCircle }
const HIGH = { label: 'Near reservation', color: '#fbb315', Icon: AlertTriangle }
const OK = { label: 'Within reservation', color: '#3fa46a', Icon: CheckCircle2 }

function usageState(pct: number | null) {
  if (pct == null) return null
  return pct > 100 ? OVER : pct >= 85 ? HIGH : OK
}

/** A calendar date ('2028-01-29'), shown as-is: formatting it as a UTC-midnight timestamp
 *  in a US time zone would show the day before. */
function date(d: string | null): string {
  if (!d) return '—'
  const t = new Date(`${d.slice(0, 10)}T00:00:00Z`)
  return isNaN(t.getTime()) ? d : t.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' })
}

function ends(days: number | null): string {
  if (days == null) return ''
  if (days < 0) return `ended ${-days} days ago`
  return `${days} days left`
}

function termClass(days: number | null): string {
  if (days == null) return 'text-gray-500'
  if (days < 0) return 'text-red-400'
  if (days <= 30) return 'text-orange-400'
  if (days <= 90) return 'text-amber-400'
  return 'text-gray-500'
}

/** Reserved vs effective used: a thin bar with a tick at 100% of the reservation. */
function Meter({ l }: { l: Pure1Licence }) {
  const pct = l.used_pct
  const st = usageState(pct)
  if (pct == null || !st) return <span className="text-gray-500">—</span>
  const scale = Math.max(100, pct)          // over 100%, the bar shows how far past the tick
  return (
    <div className="min-w-[180px]">
      <div className="relative h-1.5 rounded bg-gray-800" role="img"
        aria-label={`${pct.toFixed(0)}% of reservation used`}>
        <div className="absolute inset-y-0 left-0 rounded" style={{ width: `${(pct / scale) * 100}%`, background: st.color }} />
        <div className="absolute -top-1 -bottom-1 w-px bg-gray-300" style={{ left: `${(100 / scale) * 100}%` }}
          title="100% of the reservation" />
      </div>
      <span className="mt-1 inline-flex items-center gap-1 text-[11px]" style={{ color: st.color }}>
        <st.Icon size={11} aria-hidden />{pct.toFixed(0)}% · {st.label}
      </span>
    </div>
  )
}

/** Capacity page: Pure Evergreen licences from Pure1 (reserved vs effective used, term).
 *  Renders nothing until the Pure1 job has collected data. */
export default function Pure1LicensesPanel() {
  const { data } = useQuery({
    queryKey: ['pure1-licensing'],
    queryFn: lifecycleApi.pure1,
    staleTime: 10 * 60_000,
    retry: false,
  })
  if (!data || (!data.licenses.length && !data.subscriptions.length)) return null
  const licensedSubs = new Set(data.licenses.map((l) => l.subscription))
  const otherSubs: Pure1Subscription[] = data.subscriptions.filter((s) => !licensedSubs.has(s.name))

  return (
    <div className="card">
      <div className="flex flex-wrap items-baseline justify-between gap-2 mb-3">
        <h3 className="text-sm font-semibold text-gray-300 inline-flex items-center gap-2">
          <KeyRound size={14} className="text-gray-500" aria-hidden />
          Pure Evergreen licences
          <span className="text-xs font-normal text-gray-500">reserved vs effective used, from Pure1</span>
        </h3>
        <span className="text-[11px] text-gray-500">
          {data.collected_at ? `collected ${fmtDateTime(data.collected_at)}` : ''}
        </span>
      </div>

      <div className="overflow-x-auto">
        <table className="w-full text-xs">
          <thead>
            <tr className="text-left text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
              <th className="px-3 py-1.5 font-medium">Licence</th>
              <th className="px-3 py-1.5 font-medium">Term</th>
              <th className="px-3 py-1.5 font-medium text-right">Reserved</th>
              <th className="px-3 py-1.5 font-medium text-right">Effective used</th>
              <th className="px-3 py-1.5 font-medium">Usage</th>
              <th className="px-3 py-1.5 font-medium text-right">On-demand (avg)</th>
              <th className="px-3 py-1.5 font-medium text-right">Data reduction</th>
              <th className="px-3 py-1.5 font-medium text-right">Arrays</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-800/60">
            {data.licenses.map((l) => (
              <tr key={l.name} className="hover:bg-gray-800/30 align-top">
                <td className="px-3 py-2 text-gray-200">
                  {l.name}
                  <span className="block text-[11px] text-gray-500">{l.service_tier ?? '—'} · subscription {l.subscription ?? '—'}</span>
                </td>
                <td className="px-3 py-2 text-gray-300 whitespace-nowrap tabular-nums">
                  {date(l.start_date)} → {date(l.expiration_date)}
                  <span className={`block text-[11px] ${termClass(l.days_left)}`}>{ends(l.days_left)}</span>
                </td>
                <td className="px-3 py-2 text-right text-gray-200 tabular-nums">{tb(l.reserved_tib)}</td>
                <td className="px-3 py-2 text-right text-gray-200 tabular-nums">{tb(l.effective_used_tib)}</td>
                <td className="px-3 py-2"><Meter l={l} /></td>
                <td className="px-3 py-2 text-right text-gray-300 tabular-nums">{l.on_demand_avg_tib ? tb(l.on_demand_avg_tib) : '—'}</td>
                <td className="px-3 py-2 text-right text-gray-300 tabular-nums">{l.data_reduction ? `${l.data_reduction.toFixed(1)}:1` : '—'}</td>
                <td className="px-3 py-2 text-right text-gray-300 tabular-nums" title={l.arrays.join(', ')}>{l.array_count}</td>
              </tr>
            ))}
            {otherSubs.map((s) => (
              <tr key={s.name} className="hover:bg-gray-800/30 align-top">
                <td className="px-3 py-2 text-gray-200">
                  {s.service ?? 'Subscription'}
                  <span className="block text-[11px] text-gray-500">subscription {s.name} · no capacity reservation</span>
                </td>
                <td className="px-3 py-2 text-gray-300 whitespace-nowrap tabular-nums">
                  {date(s.start_date)} → {date(s.expiration_date)}
                  <span className={`block text-[11px] ${termClass(s.days_left)}`}>{ends(s.days_left)}</span>
                </td>
                <td className="px-3 py-2 text-right text-gray-500" colSpan={5}>—</td>
                <td className="px-3 py-2 text-right text-gray-300 tabular-nums">
                  {data.arrays.filter((a) => a.subscription_name === s.name).length || '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-2 text-[11px] text-gray-500">
        Evergreen//One capacity is effective (after data reduction), so it isn't comparable with the physical
        used capacity elsewhere on this page. On-demand is the average capacity billed above the reservation.
      </p>
    </div>
  )
}
