import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { History } from 'lucide-react'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, Legend, ResponsiveContainer,
} from 'recharts'

import { longHistoryApi, type LongHistoryPoint, type LongHistoryResponse } from '@/api/longHistory'
import { formatTB as tb, formatTBSigned as tbSigned, formatTBTick as tbTick, vendorName } from '@/utils/formatters'

// Capacity since 2020: month-end values from the storage-ops platform's daily pool
// capacity, scaled per array to ORBITS (GET /analytics/long-history).

function monthLabel(m: string, long = false): string {
  const [y, mo] = m.split('-').map(Number)
  if (!y || !mo) return m
  return new Date(y, mo - 1, 1).toLocaleDateString([], { month: long ? 'long' : 'short', year: 'numeric' })
}

const COLORS = { used: '#3b82f6', usable: '#6b7280', effective: '#9ca3af' }

function ChartTooltip({ active, payload, fleet }: {
  active?: boolean; payload?: { payload: LongHistoryPoint }[]; fleet: boolean
}) {
  const p = payload?.[0]?.payload
  if (!active || !p) return null
  const pct = p.usable_tb ? (p.used_tb / p.usable_tb) * 100 : 0
  const filled = Number(p.filled) || 0
  const capped = Number(p.capped) || 0
  return (
    <div className="rounded-lg border border-gray-700 bg-gray-900 px-3 py-2 text-xs shadow-lg">
      <p className="text-gray-400 mb-1">{monthLabel(p.month, true)}</p>
      <p className="text-gray-200"><span className="inline-block w-2.5 h-0.5 align-middle mr-1.5" style={{ background: COLORS.used }} />Used {tb(p.used_tb)} <span className="text-gray-500">({pct.toFixed(0)}% of usable)</span></p>
      <p className="text-gray-200"><span className="inline-block w-2.5 h-0.5 align-middle mr-1.5" style={{ background: COLORS.usable }} />Usable {tb(p.usable_tb)}</p>
      <p className="text-gray-200"><span className="inline-block w-2.5 h-0.5 align-middle mr-1.5" style={{ background: COLORS.effective }} />Effective usable {tb(p.effective_usable_tb)}</p>
      {fleet && <p className="text-gray-500 mt-1">{p.arrays} array{p.arrays === 1 ? '' : 's'} reporting</p>}
      {filled > 0 && (
        <p className="text-gray-400 mt-0.5">
          {fleet ? `${filled} array${filled === 1 ? '' : 's'} carried forward` : 'Carried forward'} over a gap in the source data
        </p>
      )}
      {capped > 0 && (
        <p className="text-gray-500 mt-0.5">
          {fleet ? `${capped} array${capped === 1 ? '' : 's'}: used` : 'Used'} capped at usable
        </p>
      )}
    </div>
  )
}

function YearTable({ data, fleet }: { data: LongHistoryResponse; fleet: boolean }) {
  const thisYear = new Date().getFullYear()
  const rows = [...data.yearly].reverse()
  if (!rows.length) return null
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="text-gray-500 border-b border-gray-800">
            <th className="text-left font-medium py-2 pr-3">Year</th>
            <th className="text-right font-medium py-2 px-3">Used at year end</th>
            <th className="text-right font-medium py-2 px-3" title="Arrays with a value at both the start and the end of the year">
              Growth in used{fleet ? ', like for like' : ''}
            </th>
            {fleet && (
              <th className="text-right font-medium py-2 px-3" title="Arrays that first appear in the source data during the year">
                Arrays added
              </th>
            )}
            <th className="text-right font-medium py-2 pl-3">Usable at year end</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((y) => {
            const span = y.year === thisYear ? 'to date'
              : y.partial ? `from ${monthLabel(y.from_month).split(' ')[0]}` : ''
            const neg = y.growth_tb < 0
            return (
              <tr key={y.year} className="border-b border-gray-800/60 last:border-0">
                <td className="py-2 pr-3 text-gray-200 tabular-nums">
                  {y.year}{span && <span className="text-gray-500"> ({span})</span>}
                </td>
                <td className="py-2 px-3 text-right text-gray-200 tabular-nums">{tb(y.used_end_tb)}</td>
                <td className={`py-2 px-3 text-right tabular-nums ${neg ? 'text-gray-400' : 'text-gray-200'}`}>
                  {tbSigned(y.growth_tb)}
                  {y.growth_pct != null && <span className="text-gray-500"> ({y.growth_pct > 0 ? '+' : ''}{y.growth_pct.toFixed(1)}%)</span>}
                </td>
                {fleet && (
                  <td className="py-2 px-3 text-right text-gray-400 tabular-nums">
                    {y.joined_arrays ? <>{y.joined_arrays} · {tb(y.joined_tb)} used</> : '—'}
                  </td>
                )}
                <td className="py-2 pl-3 text-right text-gray-400 tabular-nums">{tb(y.usable_end_tb)}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function LongHistoryPanel() {
  const [array, setArray] = useState('')

  const fleetQ = useQuery({
    queryKey: ['long-history', ''],
    queryFn: () => longHistoryApi.get(),
    staleTime: 60 * 60_000,
  })
  const arrayQ = useQuery({
    queryKey: ['long-history', array],
    queryFn: () => longHistoryApi.get(array),
    enabled: !!array,
    staleTime: 60 * 60_000,
  })

  const fleet = fleetQ.data
  const data = array ? arrayQ.data : fleet
  const loading = array ? arrayQ.isLoading : fleetQ.isLoading
  const error = (array ? arrayQ.error : fleetQ.error) as { response?: { status?: number } } | null
  const points = data?.points ?? []
  const isFleet = !array

  // One tick per January (plus the first month), labelled with the year.
  const ticks = useMemo(() => {
    const t = points.filter((p) => p.month.endsWith('-01-01')).map((p) => p.month)
    return points.length && !t.includes(points[0].month) ? [points[0].month, ...t] : t
  }, [points])

  const arrays = fleet?.arrays ?? []
  const excluded = fleet?.excluded ?? []

  if (error?.response?.status === 503) return null   // not on the Postgres database

  return (
    <div className="card">
      <div className="flex flex-wrap items-start justify-between gap-3 mb-4">
        <div>
          <h3 className="text-sm font-semibold text-gray-300 flex items-center gap-2">
            <History className="w-4 h-4 text-gray-500" />
            Capacity since {fleet?.first_month ? monthLabel(fleet.first_month).split(' ')[1] : '2020'}
          </h3>
          <p className="text-xs text-gray-500 mt-0.5">
            Month-end used and usable, from the storage-ops platform's daily pool capacity
            {isFleet && arrays.length > 0 && <> · today's {arrays.length} arrays with history</>}
          </p>
        </div>
        <select
          value={array}
          onChange={(e) => setArray(e.target.value)}
          className="bg-gray-800 border border-gray-700 text-xs text-gray-200 rounded-lg px-2.5 py-1.5 focus:outline-none focus:border-brand-500"
          aria-label="Array"
        >
          <option value="">Whole fleet</option>
          {arrays.map((a) => (
            <option key={a.array_name} value={a.array_name}>
              {a.array_name} · {vendorName(a.vendor)}
            </option>
          ))}
        </select>
      </div>

      {loading && <p className="text-gray-500 text-sm py-10 text-center">Loading history…</p>}
      {!loading && error && (
        <p className="text-gray-500 text-sm py-10 text-center">History is not available right now.</p>
      )}
      {!loading && data && data.available === false && (
        <p className="text-gray-500 text-sm py-10 text-center">No history for {data.array_name}: {data.reason}.</p>
      )}

      {!loading && points.length > 0 && data && (
        <div className="space-y-5">
          <ResponsiveContainer width="100%" height={300}>
            <LineChart data={points} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#374151" vertical={false} />
              <XAxis dataKey="month" ticks={ticks} interval={0}
                tick={{ fill: '#6b7280', fontSize: 10 }}
                tickFormatter={(m: string) => m.slice(0, 4)} />
              <YAxis tick={{ fill: '#6b7280', fontSize: 10 }} tickFormatter={tbTick} width={64} />
              <Tooltip content={<ChartTooltip fleet={isFleet} />} cursor={{ stroke: '#4b5563' }} />
              <Legend wrapperStyle={{ fontSize: 11 }} />
              <Line type="linear" dataKey="usable_tb" name="Usable" stroke={COLORS.usable}
                strokeDasharray="4 3" dot={false} strokeWidth={1.5} isAnimationActive={false} />
              <Line type="linear" dataKey="effective_usable_tb" name="Effective usable" stroke={COLORS.effective}
                strokeDasharray="1 3" dot={false} strokeWidth={1.5} isAnimationActive={false} />
              <Line type="linear" dataKey="used_tb" name="Used" stroke={COLORS.used}
                dot={false} strokeWidth={2} isAnimationActive={false} />
            </LineChart>
          </ResponsiveContainer>

          <YearTable data={data} fleet={isFleet} />

          <div className="text-xs text-gray-500 space-y-1.5 border-t border-gray-800 pt-3">
            <p>
              Collected history starts in June 2026; earlier months come from the storage-ops
              platform, which has recorded every pool daily since {fleet?.first_month ? monthLabel(fleet.first_month) : '2020'}.
              Each array's history is scaled by the ratio between collected data and the platform over the
              last {data.rules.calibration_days} days, so it ends at the collected numbers
              {!isFleet && data.k_usable != null && data.k_used != null && (
                <> (here: usable ×{data.k_usable.toFixed(2)}, used ×{data.k_used.toFixed(2)})</>
              )}.
              {isFleet && <> The fleet line rises partly because arrays join the platform's data over time;
                the table separates growth on existing arrays from arrays added.</>}
            </p>
            <p>
              A gap of up to {data.rules.max_fill_months} months in the source data is bridged with the
              last known value. Effective usable keeps today's {data.capacity_reserve_pct}% reserve.
            </p>
            {isFleet && excluded.length > 0 && (
              <details className="group">
                <summary className="cursor-pointer text-gray-400 hover:text-gray-300 select-none">
                  {excluded.length} enabled array{excluded.length === 1 ? '' : 's'} not included
                </summary>
                <table className="mt-2 w-full text-xs">
                  <tbody>
                    {excluded.map((e) => (
                      <tr key={e.array_name} className="border-b border-gray-800/60 last:border-0">
                        <td className="py-1 pr-3 text-gray-300 whitespace-nowrap">{e.array_name}</td>
                        <td className="py-1 pr-3 text-gray-500 whitespace-nowrap">{vendorName(e.vendor)}</td>
                        <td className="py-1 text-gray-500">{e.reason}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </details>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
