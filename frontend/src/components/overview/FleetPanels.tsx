import { Link } from 'react-router-dom'
import type { ArrayTableRow, CapacityBreakdown } from '@/api/types'
import type { CollectorReach } from '@/api/scheduler'
import { vendorName } from '@/utils/formatters'
import { CAPACITY_CRIT_PCT, CAPACITY_WARN_PCT } from '@/utils/capacity'
import { openArray } from '@/components/arrays/arrayDetail'
import { Meter, Panel, StatusLabel, StatusIcon, STATUS, ACCENT, siteOf, size } from './ui'

/** Status flag for an effective-utilisation figure (same thresholds as every page). */
function Flag({ pct }: { pct: number }) {
  if (pct >= 100) return <StatusLabel status="critical" className="text-[11.5px]">Over</StatusLabel>
  if (pct >= CAPACITY_CRIT_PCT) return <StatusLabel status="critical" className="text-[11.5px]">High</StatusLabel>
  if (pct >= CAPACITY_WARN_PCT) return <StatusLabel status="warning" className="text-[11.5px]">Watch</StatusLabel>
  return null
}

const barColor = (pct: number) => pct >= CAPACITY_CRIT_PCT ? STATUS.critical.fill : pct >= CAPACITY_WARN_PCT ? STATUS.warning.fill : ACCENT

export function SiteUse({ breakdown }: { breakdown?: CapacityBreakdown }) {
  const groups = new Map<string, { eff: number; used: number; n: number }>()
  for (const b of breakdown?.by_cloud ?? []) {
    const k = siteOf(b.cloud)
    const g = groups.get(k) ?? { eff: 0, used: 0, n: 0 }
    g.eff += b.effective_usable_tb ?? 0
    g.used += b.used_tb ?? 0
    g.n += b.arrays ?? 0
    groups.set(k, g)
  }
  const rows = [...groups.entries()].filter(([, g]) => g.eff > 0).sort((a, b) => b[1].eff - a[1].eff)
  const scale = Math.max(120, ...rows.map(([, g]) => (g.used / g.eff) * 100))
  return (
    <Panel id="site" title="Effective use by site" aside={`tick = ${CAPACITY_CRIT_PCT}%`}>
      {rows.length === 0 && <p className="text-sm text-gray-500">No reporting arrays.</p>}
      {rows.map(([k, g]) => {
        const pct = (g.used / g.eff) * 100
        return (
          <div key={k} className="flex flex-col gap-1.5">
            <div className="flex items-center gap-2 text-[13px] tabular-nums min-w-0">
              <span className="font-medium text-gray-100">{k}</span>
              <span className="text-xs text-gray-500 truncate">{g.n} arrays · {size(g.used)} used</span>
              <span className="ml-auto flex items-center gap-2 shrink-0"><Flag pct={pct} /><b className="font-semibold text-gray-100">{pct.toFixed(0)}%</b></span>
            </div>
            <Meter pct={pct} scale={scale} tick={CAPACITY_CRIT_PCT} color={barColor(pct)} />
          </div>
        )
      })}
      <span className="mt-auto text-xs text-gray-500">Used over effective usable (usable minus the reserve), reporting arrays only.</span>
    </Panel>
  )
}

export function FullestArrays({ rows }: { rows?: ArrayTableRow[] }) {
  const top = (rows ?? [])
    .filter((r) => r.effective_util_pct != null && (r.data_status ?? 'reporting') === 'reporting')
    .sort((a, b) => (b.effective_util_pct ?? 0) - (a.effective_util_pct ?? 0))
    .slice(0, 6)
  const scale = Math.max(120, ...top.map((r) => r.effective_util_pct ?? 0))
  return (
    <Panel id="full" title="Fullest arrays" aside={<Link to="/fleet?view=capacity" className="text-brand-400 hover:text-brand-300">Capacity risk on Fleet</Link>}>
      {top.length === 0 && <p className="text-sm text-gray-500">No reporting arrays.</p>}
      {top.map((r) => {
        const pct = r.effective_util_pct ?? 0
        return (
          <button key={r.array_name} onClick={() => openArray(r.array_name)}
                  className="flex flex-col gap-1.5 text-left rounded-md -mx-1.5 px-1.5 py-1 hover:bg-gray-800/50">
            <div className="flex items-start gap-2 text-[13px] tabular-nums w-full min-w-0">
              <span className="flex flex-col min-w-0">
                <span className="font-mono font-medium text-gray-100 break-all">{r.array_name}</span>
                <span className="text-[11.5px] text-gray-500 truncate">
                  {vendorName(r.vendor)} {r.model ?? ''} · {siteOf(r.group)} · {size((r.capacity_used_bytes ?? 0) / 1024 ** 4)} used
                </span>
              </span>
              <span className="ml-auto flex items-center gap-2 shrink-0"><Flag pct={pct} /><b className="font-semibold text-gray-100">{pct.toFixed(0)}%</b></span>
            </div>
            <div className="w-full"><Meter pct={pct} scale={scale} tick={CAPACITY_CRIT_PCT} color={barColor(pct)} /></div>
          </button>
        )
      })}
    </Panel>
  )
}

export function CollectorReachPanel({ reach }: { reach: CollectorReach[] }) {
  const rows = [...reach].sort((a, b) => (b.ok / b.total) - (a.ok / a.total) || b.total - a.total)
  return (
    <Panel id="reach" title="Collector reach" aside="arrays answering / configured">
      {rows.length === 0 && <p className="text-sm text-gray-500">Waiting for the first collection run.</p>}
      {rows.map((r) => {
        const full = r.ok >= r.total
        return (
          <div key={r.vendor} className="grid items-center gap-2.5 text-[13px]" style={{ gridTemplateColumns: '112px minmax(0,1fr) 52px' }}>
            <span className="flex items-center gap-1.5 min-w-0">
              <StatusIcon status={full ? 'good' : 'warning'} /><span className="truncate">{vendorName(r.vendor)}</span>
            </span>
            <div className="flex gap-0.5" role="img" aria-label={`${r.ok} of ${r.total} arrays answering`}>
              {r.total <= 40
                ? Array.from({ length: r.total }, (_, i) => (
                    <span key={i} className="flex-1 h-2 rounded-sm" style={{ background: i < r.ok ? STATUS.good.fill : '#3a414e' }} />
                  ))
                : <div className="flex-1"><Meter pct={(r.ok / r.total) * 100} color={STATUS.good.fill} height={8} /></div>}
            </div>
            <span className="text-right tabular-nums" style={{ color: full ? '#cfd5de' : STATUS.warning.color }}>{r.ok}/{r.total}</span>
          </div>
        )
      })}
      <span className="mt-auto text-xs text-gray-500">Last metrics run per vendor. Arrays not reached keep their last data and turn stale.</span>
    </Panel>
  )
}
