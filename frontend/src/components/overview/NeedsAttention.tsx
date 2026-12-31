import { useNavigate } from 'react-router-dom'
import { ChevronRight } from 'lucide-react'
import type { ArrayTableRow, FleetStats } from '@/api/types'
import type { LifecycleResponse, Pure1Response } from '@/api/lifecycle'
import type { CollectorReach } from '@/api/scheduler'
import { fmtLag, type ReplicationResponse } from '@/api/replication'
import type { QuotaSummary } from '@/api/quotas'
import type { PathsSummary } from '@/api/paths'
import type { ObjectStorageResponse } from '@/api/objectStorage'
import type { SanSummary } from '@/api/san'
import { zoneLabel, type InventorySummary } from '@/api/inventory'
import type { ProtectionSummary } from '@/api/protection'
import type { BackupInsights } from '@/api/backup'
import { vendorName } from '@/utils/formatters'
import { fmtDay } from '@/utils/time'
import { openArray } from '@/components/arrays/arrayDetail'
import { groupLifecycle, relDays } from './lifecycleGroups'
import { Panel, StatusIcon, STATUS, siteOf, type StatusKey } from './ui'

type Item = { rank: number; status: StatusKey; label: string; title: React.ReactNode; sub: string; go: () => void }

const LABEL: Record<StatusKey, string> = { critical: 'Critical', warning: 'Warning', expired: 'Expired', good: 'OK', neutral: 'Info' }

/** Overview: the few things to act on today, merged from lifecycle dates, full arrays,
 *  alerts, licences and collector reach, most urgent first. */
export default function NeedsAttention({ fleet, rows, lifecycle, pure1, reach, replication, quotas, objects, paths, san, inventory, protection, backup }: {
  fleet?: FleetStats; rows?: ArrayTableRow[]; lifecycle?: LifecycleResponse; pure1?: Pure1Response; reach: CollectorReach[]
  replication?: ReplicationResponse; quotas?: QuotaSummary; objects?: ObjectStorageResponse
  paths?: PathsSummary; san?: SanSummary; inventory?: InventorySummary; protection?: ProtectionSummary
  backup?: BackupInsights
}) {
  const navigate = useNavigate()
  const items: Item[] = []
  const groups = lifecycle ? groupLifecycle(lifecycle.items) : []

  // Upcoming critical dates (within the critical window), soonest first.
  for (const g of groups.filter((x) => x.level === 'critical').slice(0, 2)) {
    items.push({
      rank: 10 + g.first.days_left / 100, status: 'critical', label: 'Critical',
      title: <>{g.title} ends {relDays(g.first.days_left)}</>,
      sub: `${vendorName(g.vendor)} · ${g.systems.slice(0, 3).join(', ')}${g.systems.length > 3 ? ` +${g.systems.length - 3}` : ''} · ${fmtDay(g.first.expires_at)}`,
      go: () => (g.arrayName ? openArray(g.arrayName) : document.getElementById('exp-h')?.scrollIntoView({ behavior: 'smooth' })),
    })
  }

  // Arrays past their effective capacity.
  const over = (rows ?? []).filter((r) => (r.effective_util_pct ?? 0) >= 100 && (r.data_status ?? 'reporting') === 'reporting')
    .sort((a, b) => (b.effective_util_pct ?? 0) - (a.effective_util_pct ?? 0))
  for (const r of over.slice(0, 2)) {
    items.push({
      rank: 20, status: 'critical', label: 'Critical',
      title: <><span className="font-mono">{r.array_name}</span> at {(r.effective_util_pct ?? 0).toFixed(0)}% of effective capacity</>,
      sub: `${vendorName(r.vendor)} ${r.model ?? ''} · ${siteOf(r.group)} · ${(r.capacity_used_pct ?? 0).toFixed(0)}% of vendor usable`,
      go: () => navigate(`/fleet?view=capacity&array=${encodeURIComponent(r.array_name)}`),
    })
  }
  if (over.length > 2) {
    items.push({ rank: 21, status: 'critical', label: 'Critical', title: <>{over.length - 2} more arrays over effective capacity</>,
      sub: 'Sorted by utilisation on the Fleet page', go: () => navigate('/fleet?view=capacity') })
  }

  // Replication relationships failing or a day behind (the API lists them worst first).
  const replCrit = (replication?.items ?? []).filter((i) => i.level === 'critical')
  if (replCrit.length) {
    const w = replCrit[0]
    items.push({
      rank: 25, status: 'critical', label: 'Critical',
      title: <>{replCrit.length} replication relationship{replCrit.length === 1 ? '' : 's'} not keeping up</>,
      sub: `Furthest behind: ${w.name ?? w.kind} on ${w.source ?? 'unknown'}, ${fmtLag(w.lag_seconds)}`,
      go: () => navigate('/replication?level=problems'),
    })
  }

  // NAS tree quotas full or about to fill (writes into them fail at the hard limit).
  const qc = quotas?.counts.critical ?? 0
  if (qc) {
    const w = quotas!.worst[0]
    items.push({
      rank: 27, status: 'critical', label: 'Critical',
      title: <>{qc} NAS quota{qc === 1 ? '' : 's'} full or nearly full</>,
      sub: w ? `Worst: ${w.name} on ${w.system}, ${w.reason.charAt(0).toLowerCase()}${w.reason.slice(1)}` : 'See NAS quotas',
      go: () => navigate('/quotas'),
    })
  }

  // Hosts with one path to their array (a single failure cuts them off).
  const pc = paths?.available ? paths.counts.critical : 0
  if (pc) {
    const top = paths!.arrays.find((a) => a.critical) ?? paths!.arrays[0]
    items.push({
      rank: 28, status: 'critical', label: 'Critical',
      title: <>{pc} host{pc === 1 ? '' : 's'} with one path to the array</>,
      sub: `${paths!.sox_at_risk ? `${paths!.sox_at_risk} run SOX apps · ` : ''}most on ${top.array_name} (${top.critical})`,
      go: () => navigate('/paths'),
    })
  }
  // Hitachi pools subscribed past the warning level.
  const hp = (paths?.pools ?? []).filter((p) => p.level !== 'healthy')
  if (hp.length) {
    items.push({
      rank: hp.some((p) => p.level === 'critical') ? 29 : 46, status: hp.some((p) => p.level === 'critical') ? 'critical' : 'warning',
      label: hp.some((p) => p.level === 'critical') ? 'Critical' : 'Warning',
      title: hp.length === 1
        ? <>Hitachi pool on {hp[0].array_name} {(hp[0].subscription_pct ?? 0).toFixed(0)}% subscribed</>
        : <>{hp.length} Hitachi pools {paths!.thresholds?.pool_sub_warn_pct ?? 85}%+ subscribed</>,
      sub: hp.map((p) => `${p.array_name} ${(p.subscription_pct ?? 0).toFixed(0)}%`).join(' · '),
      go: () => navigate('/paths'),
    })
  }

  // StorageGRID tenants at or near their quota (the API lists them worst first).
  for (const lvl of ['critical', 'warning'] as const) {
    const ts = (objects?.tenants ?? []).filter((t) => t.level === lvl)
    if (!ts.length) continue
    const w = ts[0]
    items.push({
      rank: lvl === 'critical' ? 26 : 45, status: lvl, label: LABEL[lvl],
      title: ts.length === 1
        ? <>StorageGRID tenant {w.name} at {(w.quota_pct ?? 0).toFixed(0)}% of its quota</>
        : <>{ts.length} StorageGRID tenants near their quota</>,
      sub: ts.length === 1 ? `${w.grid_label} grid · ${w.reason}` : `Highest: ${w.name} (${w.grid_label}), ${(w.quota_pct ?? 0).toFixed(0)}% of quota`,
      go: () => navigate('/object-storage?level=problems'),
    })
  }

  // Critical SAN fabric alerts on ports that carry ORBITS arrays or hosts (the API lists them worst first).
  const sanHit = (san?.worst ?? []).filter((a) => a.level === 'critical' && a.arrays.length)
  if (sanHit.length) {
    const w = sanHit[0]
    items.push({
      rank: 29, status: 'critical', label: 'Critical',
      title: <>{w.title} on {w.switch}{w.port ? ` ${w.port}` : ''}</>,
      sub: `Serves ${w.arrays.slice(0, 3).join(', ')}${w.arrays.length > 3 ? ` +${w.arrays.length - 3}` : ''}${w.hosts_total ? ` · ${w.hosts_total} host${w.hosts_total === 1 ? '' : 's'}` : ''} · ${w.detail}`,
      go: () => navigate('/san?view=critical'),
    })
  }

  // Open critical switch / filer hardware events with no monitored array behind them (those with
  // arrays are already in the fabric item above).
  const hwCrit = (san?.hardware?.critical ?? []).filter((e) => !e.arrays.length)
  if (hwCrit.length) {
    const w = hwCrit[0]
    items.push({
      rank: 31, status: 'critical', label: 'Critical',
      title: hwCrit.length === 1 ? <>{w.title} on {w.system}</> : <>{hwCrit.length} critical hardware events on switches and filers</>,
      sub: `${hwCrit.length > 1 ? `${w.title} on ${w.system} · ` : ''}${w.detail || w.component || ''}${w.first_seen ? ` · since ${fmtDay(w.first_seen)}` : ''}`,
      go: () => navigate('/alerts?scope=hardware&severity=critical'),
    })
  }

  // Snapshot schedules that stopped producing snapshots; SOX volumes with no snapshot protection.
  if (protection?.available && protection.counts.critical) {
    const w = protection.worst[0]
    const n = protection.counts.critical
    items.push({
      rank: 30, status: 'critical', label: 'Critical',
      title: n === 1 && w ? <>Snapshot schedule stopped for {w.volume}</> : <>{n} volumes whose snapshot schedule stopped</>,
      sub: w ? `${w.array_name} · ${w.reason}${protection.sox.critical ? ` · ${protection.sox.critical} on SOX systems` : ''}` : 'See Snapshot coverage',
      go: () => navigate('/snapshots?view=critical'),
    })
  }
  if (protection?.available && protection.sox.warning) {
    const n = protection.sox.warning
    items.push({
      rank: 47, status: 'warning', label: 'Warning',
      title: <>{n} SOX volume{n === 1 ? '' : 's'} without working snapshots</>,
      sub: 'No snapshot schedule or policy, or snapshots stopped',
      go: () => navigate('/snapshots?view=warning&sox=1'),
    })
  }

  // Commvault disk libraries near full or filling fast (the API rates them).
  for (const lvl of ['critical', 'warning'] as const) {
    const libs = (backup?.libraries?.items ?? []).filter((l) => l.level === lvl)
    if (!libs.length) continue
    const w = [...libs].sort((a, b) => (b.used_pct ?? 0) - (a.used_pct ?? 0))[0]
    items.push({
      rank: lvl === 'critical' ? 23 : 44, status: lvl, label: LABEL[lvl],
      title: libs.length === 1
        ? <>Backup disk library {w.name} {w.used_pct != null ? `${w.used_pct.toFixed(0)}% full` : 'filling'}</>
        : <>{libs.length} backup disk libraries near full</>,
      sub: libs.length === 1 ? w.reason : `Fullest: ${w.name}${w.used_pct != null ? ` ${w.used_pct.toFixed(0)}%` : ''} · ${w.reason}`,
      go: () => navigate('/backup?tab=trends&focus=libraries'),
    })
  }

  // Backups failing three days running that nobody has raised an incident for: data is going
  // unprotected and no one is working on it, so this ranks just after full arrays.
  const silent = (backup?.failing_3_days ?? []).filter((f) => !f.incidents.length)
  if (silent.length) {
    const sox = silent.filter((f) => f.cmdb?.sox).length
    const names = [...new Set(silent.map((f) => f.client))]
    items.push({
      rank: 22, status: 'critical', label: 'Critical',
      title: <>{silent.length} backup{silent.length === 1 ? '' : 's'} failing 3 days running with no incident</>,
      sub: `${sox ? `${sox} on SOX systems · ` : ''}${names.slice(0, 3).join(', ')}${names.length > 3 ? ` +${names.length - 3}` : ''}`,
      go: () => navigate('/backup?tab=trends&focus=failing'),
    })
  }

  // Arrays whose own collector zone can't reach them although another runner can (fix: move zone).
  const wz = (inventory?.worst ?? []).filter((w) => w.wrong_zone)
  if (inventory?.wrong_zone) {
    items.push({
      rank: 24, status: 'critical', label: 'Critical',
      title: <>{inventory.wrong_zone} array{inventory.wrong_zone === 1 ? '' : 's'} polled from a zone that can't reach {inventory.wrong_zone === 1 ? 'it' : 'them'}</>,
      sub: wz[0] ? `${wz[0].array_name}: ${wz[0].reason}` : `See Inventory health (${zoneLabel(inventory.home_zone)} is the home zone)`,
      go: () => navigate('/inventory'),
    })
  }

  // Critical alerts.
  const crit = fleet?.critical_alerts ?? 0
  if (crit > 0) {
    const top = [...(rows ?? [])].sort((a, b) => b.active_alert_count - a.active_alert_count)[0]
    items.push({
      rank: 30, status: 'critical', label: 'Critical', title: <>{crit.toLocaleString()} critical alerts open</>,
      sub: top && top.active_alert_count > 0 ? `Most on ${top.array_name} (${top.active_alert_count.toLocaleString()} open alerts)` : 'See Alerts',
      go: () => navigate('/alerts?severity=critical'),
    })
  }

  // Pure licences over their reservation.
  for (const l of (pure1?.licenses ?? []).filter((x) => (x.used_pct ?? 0) > 100)) {
    items.push({
      rank: 40, status: 'warning', label: 'Warning', title: <>{l.name} Evergreen licence at {(l.used_pct ?? 0).toFixed(0)}% of reservation</>,
      sub: `${Math.round(l.reserved_tib ?? 0).toLocaleString()} TiB reserved, ${Math.round(l.effective_used_tib ?? 0).toLocaleString()} TiB used${l.expiration_date ? ` · ends ${fmtDay(l.expiration_date)}` : ''}`,
      go: () => navigate('/capacity'),
    })
  }

  // Arrays not reporting.
  const stale = (fleet?.stale_arrays ?? 0) + (fleet?.never_collected_arrays ?? 0)
  if (stale > 0) {
    const partial = reach.filter((r) => r.ok < r.total).map((r) => `${vendorName(r.vendor)} ${r.ok}/${r.total}`)
    const net = inventory?.offline_explained ?? 0
    items.push({
      rank: 50, status: 'warning', label: 'Warning',
      title: <>{stale} arrays have not reported in {fleet?.freshness_hours ?? 24} h</>,
      sub: net ? `${net} not reachable on the network from any runner${inventory?.offline_reachable ? ` · ${inventory.offline_reachable} reachable (credentials or collector)` : ''}`
        : partial.length ? `Collector reach: ${partial.join(', ')}` : `${fleet?.never_collected_arrays ?? 0} never collected`,
      go: () => navigate(net ? '/inventory?view=offline' : '/fleet?view=stale'),
    })
  }

  // Everything already expired, as one line.
  const expired = groups.filter((g) => g.level === 'expired')
  if (expired.length) {
    const n = expired.reduce((s, g) => s + g.count, 0)
    items.push({
      rank: 60, status: 'expired', label: 'Expired', title: <>{n} expired item{n === 1 ? '' : 's'}</>,
      sub: expired.slice(0, 3).map((g) => g.title).join(' · '),
      go: () => document.getElementById('exp-h')?.scrollIntoView({ behavior: 'smooth' }),
    })
  }

  const shown = items.sort((a, b) => a.rank - b.rank).slice(0, 6)
  return (
    <Panel id="att" title="Needs attention" className="flex-[1_1_360px] gap-1">
      {shown.length === 0 && (
        <p className="flex items-center gap-2 text-sm text-gray-300 py-4"><StatusIcon status="good" size={16} />Nothing needs attention right now.</p>
      )}
      {shown.map((it, i) => (
        <button key={i} onClick={it.go} className="flex gap-2.5 px-2 py-2 -mx-2 rounded-lg text-left hover:bg-gray-800/50">
          <StatusIcon status={it.status} size={16} className="mt-0.5" />
          <span className="flex flex-col gap-0.5 min-w-0">
            <span className="text-[13.5px] text-gray-100">
              <span className="font-semibold" style={{ color: STATUS[it.status].color }}>{LABEL[it.status]}</span> · {it.title}
            </span>
            <span className="text-xs text-gray-500 truncate">{it.sub}</span>
          </span>
        </button>
      ))}
      {lifecycle && lifecycle.items.length > 0 && (
        <button onClick={() => document.getElementById('exp-h')?.scrollIntoView({ behavior: 'smooth' })}
                className="mt-auto self-start flex items-center gap-1 px-0 py-2 text-[13px] text-brand-400 hover:text-brand-300">
          See all {lifecycle.items.length} lifecycle items<ChevronRight size={13} aria-hidden />
        </button>
      )}
    </Panel>
  )
}
