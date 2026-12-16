import { useMemo } from 'react'
import {
  Area, ComposedChart, Line, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis, CartesianGrid,
  type TooltipProps,
} from 'recharts'
import type { DailyTrendResponse } from '@/api/types'
import { parseUtc } from '@/utils/time'
import { formatTBTick } from '@/utils/formatters'
import { ACCENT, Panel, size } from './ui'

const USABLE = '#a1a9b6'
const GAP = '#fbb315'

type Pt = { date: string; used: number; usable: number }

/** Round axis ticks in binary units: steps of 1/2/5 x 10^n TiB or PiB. */
function niceTicks(max: number): number[] {
  if (!(max > 0)) return [0]
  const unit = max >= 2048 ? 1024 : 1
  const raw = max / unit / 4
  const p = 10 ** Math.floor(Math.log10(raw))
  const step = ([1, 2, 5, 10].find((m) => m * p >= raw) ?? 10) * p * unit
  const out: number[] = []
  for (let v = 0; v <= max + step * 0.999; v += step) out.push(v)
  return out
}

function day(d: string, opts: Intl.DateTimeFormatOptions = { day: 'numeric', month: 'short' }) {
  return parseUtc(d)?.toLocaleDateString(undefined, opts) ?? d
}

function Tip({ active, payload }: TooltipProps<number, string>) {
  if (!active || !payload?.length) return null
  const p = payload[0].payload as Pt
  return (
    <div className="bg-[#1d222b] border border-[#2f3643] rounded-lg px-3 py-2 text-xs tabular-nums shadow-xl flex flex-col gap-1">
      <span className="text-gray-400">{day(p.date, { day: 'numeric', month: 'short', year: 'numeric' })}</span>
      <span className="flex justify-between gap-4">
        <span className="flex items-center gap-1.5 text-gray-300"><span className="w-2 h-2 rounded-sm" style={{ background: ACCENT }} />Used</span>
        <b className="font-semibold text-gray-100">{size(p.used)}</b>
      </span>
      <span className="flex justify-between gap-4">
        <span className="flex items-center gap-1.5 text-gray-300"><span className="w-2 border-t-2 border-dashed" style={{ borderColor: USABLE }} />Usable</span>
        <b className="font-semibold text-gray-100">{size(p.usable)}</b>
      </span>
    </div>
  )
}

/** Used (area) vs usable (dashed) over the trend window. A one-day fall of more than 10% in
 *  usable capacity is marked: it is almost always arrays that stopped reporting, not data loss. */
export default function CapacityChart({ trend }: { trend?: DailyTrendResponse }) {
  const data: Pt[] = useMemo(
    () => (trend?.data ?? []).map((p) => ({ date: p.date, used: p.total_used_tb, usable: p.total_capacity_tb })),
    [trend],
  )
  const gaps = useMemo(() => {
    const out: { date: string; drop: number }[] = []
    for (let i = 1; i < data.length; i++) {
      const prev = data[i - 1].usable, cur = data[i].usable
      if (prev > 0 && cur < prev * 0.9) out.push({ date: data[i].date, drop: prev - cur })
    }
    return out
  }, [data])
  const yTicks = useMemo(() => niceTicks(Math.max(0, ...data.map((p) => Math.max(p.used, p.usable)))), [data])
  const first = data[0], last = data[data.length - 1]
  const days = trend?.days ?? 90
  const summary = first && last
    ? `Used capacity went from ${size(first.used)} to ${size(last.used)} and usable from ${size(first.usable)} to ${size(last.usable)} over the last ${days} days`
    : 'No capacity history yet'

  // Month ticks: the first point of each month.
  const ticks = data.filter((p, i) => i === 0 || p.date.slice(0, 7) !== data[i - 1].date.slice(0, 7)).map((p) => p.date).slice(1)

  return (
    <Panel id="cap" title={`Capacity, last ${days} days`} className="flex-[2_1_560px]"
      aside={
        <span className="flex gap-3.5 text-gray-300">
          <span className="flex items-center gap-1.5"><span className="w-3 h-2 rounded-sm" style={{ background: ACCENT }} />Used</span>
          <span className="flex items-center gap-1.5"><span className="w-3.5 border-t-2 border-dashed" style={{ borderColor: USABLE }} />Usable</span>
        </span>
      }>
      {data.length < 2 ? (
        <p className="text-sm text-gray-500 py-16 text-center">Not enough history yet.</p>
      ) : (
        <div className="h-[340px]" role="img" aria-label={summary}>
          <ResponsiveContainer width="100%" height="100%">
            <ComposedChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
              <CartesianGrid vertical={false} stroke="#232833" />
              <XAxis dataKey="date" ticks={ticks} tickFormatter={(d) => day(d, { month: 'short' })}
                tick={{ fill: '#8a93a1', fontSize: 11 }} tickLine={false} axisLine={{ stroke: '#3a414e' }} />
              <YAxis tickFormatter={formatTBTick} width={64} tick={{ fill: '#8a93a1', fontSize: 11 }}
                tickLine={false} axisLine={false} ticks={yTicks} domain={[0, yTicks[yTicks.length - 1]]} />
              <Tooltip content={<Tip />} cursor={{ stroke: '#cfd5de', strokeOpacity: 0.4 }} />
              {gaps.map((g) => (
                <ReferenceLine key={g.date} x={g.date} stroke={GAP} strokeDasharray="3 3"
                  label={{ value: `${day(g.date)} · usable −${size(g.drop)}: arrays stopped reporting?`, position: 'insideTopRight', fill: '#cfd5de', fontSize: 11 }} />
              ))}
              <Area type="monotone" dataKey="used" stroke={ACCENT} strokeWidth={2} fill={ACCENT} fillOpacity={0.22}
                isAnimationActive={false} activeDot={{ r: 4, stroke: '#151820', strokeWidth: 2 }} />
              <Line type="monotone" dataKey="usable" stroke={USABLE} strokeWidth={1.5} strokeDasharray="5 4" dot={false}
                isAnimationActive={false} activeDot={{ r: 3 }} />
            </ComposedChart>
          </ResponsiveContainer>
        </div>
      )}
      {gaps.length > 0 && (
        <p className="text-xs text-gray-500">
          <span style={{ color: GAP }}>Dashed marker</span>: usable capacity fell more than 10% in one day. That is usually
          arrays that stopped reporting (a coverage gap), not capacity removed. Check Fleet for stale arrays.
        </p>
      )}
    </Panel>
  )
}
