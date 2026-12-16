import type { ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ArrowDown, ArrowUp, Minus } from 'lucide-react'
import type { ArrayTableRow, DailyTrendResponse, FleetStats } from '@/api/types'
import type { BackupStatusResponse } from '@/api/backup'
import { parseUtc } from '@/utils/time'
import { DeltaChip, SegmentBar, Spark, STATUS, StatusIcon, size } from './ui'

function Tile({ label, chip, to, children, foot }: {
  label: string; chip?: ReactNode; to?: string; children: ReactNode; foot?: ReactNode
}) {
  const body = (
    <>
      <div className="flex justify-between items-center gap-2">
        <span className="text-[12.5px] text-gray-400">{label}</span>{chip}
      </div>
      {children}
      {foot && <span className="mt-auto text-xs text-gray-500 border-t border-gray-800 pt-2">{foot}</span>}
    </>
  )
  const cls = 'bg-gray-900 border border-gray-800 rounded-xl p-4 flex flex-col gap-2.5 min-w-0'
  return to
    ? <Link to={to} className={`${cls} hover:border-gray-700 transition-colors`}>{body}</Link>
    : <div className={cls}>{body}</div>
}

function Big({ value, unit, unitClass = 'text-gray-400' }: { value: string; unit?: ReactNode; unitClass?: string }) {
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 min-w-0">
      <span className="text-[30px] leading-none font-semibold tracking-tight tabular-nums text-gray-100 whitespace-nowrap">{value}</span>
      {unit && <span className={`text-[13px] whitespace-nowrap ${unitClass}`}>{unit}</span>}
    </div>
  )
}

function delta(v: number, fmt: (n: number) => string) {
  const Icon = Math.abs(v) < 1e-9 ? Minus : v < 0 ? ArrowDown : ArrowUp
  return <DeltaChip Icon={Icon} value={fmt(Math.abs(v))} />
}

export default function KpiTiles({ fleet, rows, trend, backup }: {
  fleet?: FleetStats; rows?: ArrayTableRow[]; trend?: DailyTrendResponse; backup?: BackupStatusResponse
}) {
  // Health mix from the per-array rows (the canonical health category).
  const h = { healthy: 0, warning: 0, critical: 0, offline: 0 }
  for (const r of rows ?? []) {
    const k = (r.health || 'offline').toLowerCase() as keyof typeof h
    h[k in h ? k : 'offline']++
  }
  const total = fleet?.total_arrays ?? rows?.length ?? 0

  const pts = trend?.data ?? []
  const effSeries = pts.map((p) => p.effective_utilization_pct).filter((x): x is number => x != null)
  const usedSeries = pts.map((p) => p.total_used_tb)
  const eff = fleet?.effective_utilization_pct ?? null
  const effDelta = effSeries.length > 1 ? effSeries[effSeries.length - 1] - effSeries[0] : null
  const usedDelta = usedSeries.length > 1 ? usedSeries[usedSeries.length - 1] - usedSeries[0] : null
  const days = trend?.days ?? 90

  const crit = fleet?.critical_alerts ?? 0, warn = fleet?.warning_alerts ?? 0, info = fleet?.info_alerts ?? 0
  const topAlerts = [...(rows ?? [])].sort((a, b) => b.active_alert_count - a.active_alert_count)[0]

  const run = backup?.last_run
  const ok = run?.status === 'success'
  const started = parseUtc(run?.started_at), finished = parseUtc(run?.finished_at)
  const secs = started && finished ? Math.round((finished.getTime() - started.getTime()) / 1000) : null

  return (
    <section aria-label="Key figures" className="grid gap-3.5" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))' }}>
      <Tile label="Array health" to="/fleet"
        foot={fleet ? `${fleet.reporting_arrays ?? '—'} reporting · ${fleet.stale_arrays ?? 0} stale > ${fleet.freshness_hours ?? 24} h · ${fleet.never_collected_arrays ?? 0} never collected` : undefined}>
        <Big value={String(total)} unit="arrays" />
        <SegmentBar label={`${h.healthy} healthy, ${h.warning} warning, ${h.critical} critical, ${h.offline} offline`}
          parts={[{ n: h.healthy, color: STATUS.good.fill }, { n: h.warning, color: STATUS.warning.fill },
                  { n: h.critical, color: STATUS.critical.fill }, { n: h.offline, color: STATUS.neutral.fill }]} />
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-gray-300 tabular-nums">
          <span className="inline-flex items-center gap-1"><StatusIcon status="good" size={12} />{h.healthy} healthy</span>
          {h.warning > 0 && <span className="inline-flex items-center gap-1"><StatusIcon status="warning" size={12} />{h.warning} warning</span>}
          {h.critical > 0 && <span className="inline-flex items-center gap-1"><StatusIcon status="critical" size={12} />{h.critical} critical</span>}
          {h.offline > 0 && <span className="inline-flex items-center gap-1"><StatusIcon status="neutral" size={12} />{h.offline} offline</span>}
        </div>
      </Tile>

      <Tile label="Effective utilisation" to="/capacity"
        chip={effDelta != null ? delta(effDelta, (n) => `${n.toFixed(1)} pts`) : undefined}
        foot={`Usable minus ${fleet?.capacity_reserve_pct ?? 25}% reserve${fleet?.eol_arrays ? ' · end-of-life arrays count used only' : ''}`}>
        <Big value={eff != null ? `${eff.toFixed(1)}%` : '—'} unit={fleet?.effective_usable_tb != null ? `of ${size(fleet.effective_usable_tb)}` : undefined} />
        <Spark values={effSeries}
          label={effSeries.length > 1 ? `Effective utilisation, last ${days} days: from ${effSeries[0].toFixed(1)}% to ${effSeries[effSeries.length - 1].toFixed(1)}%` : 'No trend yet'} />
      </Tile>

      <Tile label="Used capacity" to="/capacity"
        chip={usedDelta != null ? delta(usedDelta, (n) => size(n)) : undefined}
        foot={fleet?.avg_data_reduction != null ? `Data reduction ${fleet.avg_data_reduction.toFixed(2)} : 1` : undefined}>
        <Big value={size(fleet?.total_used_tb)} unit={fleet?.total_capacity_tb != null ? `of ${size(fleet.total_capacity_tb)}` : undefined} />
        <Spark values={usedSeries}
          label={usedSeries.length > 1 ? `Used capacity, last ${days} days: from ${size(usedSeries[0])} to ${size(usedSeries[usedSeries.length - 1])}` : 'No trend yet'} />
      </Tile>

      <Tile label="Open alerts" to="/alerts"
        foot={topAlerts && topAlerts.active_alert_count > 0 ? <>Most on <span className="font-mono">{topAlerts.array_name}</span> ({topAlerts.active_alert_count.toLocaleString()})</> : undefined}>
        <Big value={fleet ? fleet.active_alerts.toLocaleString() : '—'}
          unit={crit > 0 ? `${crit.toLocaleString()} critical` : 'none critical'} unitClass={crit > 0 ? 'text-[#f06a6b]' : 'text-gray-400'} />
        <SegmentBar label={`${crit} critical, ${warn} warning, ${info} info`}
          parts={[{ n: crit, color: STATUS.critical.fill }, { n: warn, color: STATUS.warning.fill }, { n: info, color: STATUS.neutral.fill }]} />
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs text-gray-300 tabular-nums">
          <span className="inline-flex items-center gap-1"><StatusIcon status="critical" size={12} />{crit.toLocaleString()}</span>
          <span className="inline-flex items-center gap-1"><StatusIcon status="warning" size={12} />{warn.toLocaleString()}</span>
          <span className="text-gray-400">{info.toLocaleString()} info</span>
        </div>
      </Tile>

      <Tile label="Commvault backup load" to="/backup" foot={backup?.schedule ? `Runs ${backup.schedule}` : undefined}>
        {run ? (
          <div className="flex items-center gap-2">
            <StatusIcon status={ok ? 'good' : 'critical'} size={24} />
            <span className="text-2xl font-semibold text-gray-100">{ok ? 'Succeeded' : run.status === 'running' ? 'Running' : 'Failed'}</span>
          </div>
        ) : (
          <span className="text-2xl font-semibold text-gray-400">No runs yet</span>
        )}
        {started && (
          <span className="text-[13px] text-gray-300">
            Last run {started.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}{secs != null ? ` · ${secs} s` : ''}
          </span>
        )}
        {!ok && run?.error && <span className="text-xs text-[#f06a6b] truncate" title={run.error}>{run.error}</span>}
      </Tile>
    </section>
  )
}
