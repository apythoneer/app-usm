import type { ReactNode } from 'react'
import { CheckCircle2, AlertTriangle, XCircle, MinusCircle, Clock, type LucideIcon } from 'lucide-react'
import { clsx } from 'clsx'

// Status colours (reserved; never used for series). Always shown with an icon and a label.
export const STATUS = {
  good:     { color: '#53c556', fill: '#0aac23', Icon: CheckCircle2 },
  warning:  { color: '#fbb315', fill: '#fbb315', Icon: AlertTriangle },
  critical: { color: '#f06a6b', fill: '#dc3c3d', Icon: XCircle },
  neutral:  { color: '#a1a9b6', fill: '#4a515e', Icon: MinusCircle },
  expired:  { color: '#a1a9b6', fill: '#4a515e', Icon: Clock },
} as const
export type StatusKey = keyof typeof STATUS

export const ACCENT = '#338ced'

/** A titled panel: the Overview's card. */
export function Panel({ title, aside, children, className, id }: {
  title: ReactNode; aside?: ReactNode; children: ReactNode; className?: string; id?: string
}) {
  const hid = id ? `${id}-h` : undefined
  return (
    <section aria-labelledby={hid} className={clsx('bg-gray-900 border border-gray-800 rounded-xl px-[18px] py-4 flex flex-col gap-3 min-w-0', className)}>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 id={hid} className="panel-title">{title}</h2>
        {aside && <div className="text-xs text-gray-500">{aside}</div>}
      </div>
      {children}
    </section>
  )
}

export function StatusIcon({ status, size = 13, className }: { status: StatusKey; size?: number; className?: string }) {
  const s = STATUS[status]
  return <s.Icon size={size} style={{ color: s.color }} className={clsx('shrink-0', className)} aria-hidden />
}

/** Icon + label in the status colour ("Over", "High", "Critical"...). */
export function StatusLabel({ status, children, className }: { status: StatusKey; children: ReactNode; className?: string }) {
  return (
    <span className={clsx('inline-flex items-center gap-1 whitespace-nowrap', className)} style={{ color: STATUS[status].color }}>
      <StatusIcon status={status} size={12} />{children}
    </span>
  )
}

/** Thin horizontal meter with an optional threshold tick. `pct` may exceed 100. */
export function Meter({ pct, scale = 100, tick, color = ACCENT, height = 6, label }: {
  pct: number; scale?: number; tick?: number; color?: string; height?: number; label?: string
}) {
  const w = Math.max(0, Math.min(pct, scale)) / scale * 100
  return (
    <div className="relative rounded-full bg-[#232a35]" style={{ height }} role={label ? 'img' : undefined} aria-label={label}>
      <div className="absolute inset-y-0 left-0 rounded-full" style={{ width: `${w}%`, background: color }} />
      {tick != null && (
        <div className="absolute w-px bg-gray-500" style={{ left: `${(tick / scale) * 100}%`, top: -3, bottom: -3 }} />
      )}
    </div>
  )
}

/** Segmented bar (health / severity mix): one segment per non-zero part, 2px gaps. */
export function SegmentBar({ parts, label, height = 8 }: {
  parts: { n: number; color: string }[]; label: string; height?: number
}) {
  const shown = parts.filter((p) => p.n > 0)
  return (
    <div role="img" aria-label={label} className="flex gap-0.5 rounded overflow-hidden" style={{ height }}>
      {shown.length === 0 ? <span className="flex-1 bg-[#232a35]" />
        : shown.map((p, i) => <span key={i} style={{ flex: p.n, background: p.color }} />)}
    </div>
  )
}

/** Small change chip: arrow + value. Neutral colour: a change isn't good or bad by itself. */
export function DeltaChip({ value, Icon }: { value: string; Icon: LucideIcon }) {
  return (
    <span className="inline-flex items-center gap-1 text-[11.5px] tabular-nums text-gray-300 bg-[#1f2530] rounded-full px-2 py-0.5 whitespace-nowrap">
      <Icon size={11} aria-hidden />{value}
    </span>
  )
}

/** One-line spark path (0..w, 0..h) for a numeric series. */
export function sparkPath(values: number[], w = 120, h = 32, pad = 2, zero = false): string {
  const v = values.filter((x) => Number.isFinite(x))
  if (v.length < 2) return ''
  const lo = zero ? 0 : Math.min(...v), hi = Math.max(...v)
  const span = hi - lo || 1
  return v.map((x, i) => {
    const px = (i / (v.length - 1)) * w
    const py = pad + (1 - (x - lo) / span) * (h - pad * 2)
    return `${i ? 'L' : 'M'}${px.toFixed(1)} ${py.toFixed(1)}`
  }).join('')
}

/** zero: draw from a zero baseline, so a flat series looks flat (default: fit min..max). */
export function Spark({ values, label, zero }: { values: number[]; label: string; zero?: boolean }) {
  const d = sparkPath(values, 120, 32, 2, zero)
  if (!d) return <div className="h-8" />
  return (
    <svg viewBox="0 0 120 32" preserveAspectRatio="none" className="w-full h-8" role="img" aria-label={label}>
      <path d={d} fill="none" stroke={ACCENT} strokeWidth={2} vectorEffect="non-scaling-stroke" strokeLinejoin="round" />
    </svg>
  )
}

/** Site label for an array group: cloud providers collapse to AWS / Azure / GCP. */
export function siteOf(group?: string | null): string {
  if (!group) return 'Unassigned'
  const g = group.toLowerCase()
  if (g.startsWith('cloud-aws') || g === 'aws') return 'AWS'
  if (g.startsWith('cloud-azu') || g === 'azure') return 'Azure'
  if (g.startsWith('cloud-gcp') || g === 'gcp') return 'GCP'
  if (g.startsWith('cloud-')) return 'Cloud'
  return group
}

/** Capacity in TiB -> "13.1 PiB" / "985 TiB". */
export function size(tib?: number | null): string {
  if (tib == null || !Number.isFinite(tib)) return '—'
  const a = Math.abs(tib)
  return a >= 1024 ? `${(tib / 1024).toFixed(1)} PiB` : `${tib.toLocaleString(undefined, { maximumFractionDigits: 0 })} TiB`
}
