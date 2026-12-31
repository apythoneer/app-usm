import { NavLink } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import type { LucideIcon } from 'lucide-react'
import { clsx } from 'clsx'
import { arraysApi } from '@/api/arrays'
import { schedulerApi, lastCollection } from '@/api/scheduler'
import { settingsApi } from '@/api/settings'
import { replicationApi } from '@/api/replication'
import { quotasApi } from '@/api/quotas'
import { pathsApi } from '@/api/paths'
import { objectStorageApi } from '@/api/objectStorage'
import { sanApi } from '@/api/san'
import { protectionApi } from '@/api/protection'
import { inventoryApi } from '@/api/inventory'
import { ago, parseUtc } from '@/utils/time'
import SearchBox from './SearchBox'
import { PAGES } from './nav'

export type NavItem = { to: string; icon: LucideIcon; label: string; count?: number; alert?: boolean; title?: string }


export function OrbitsMark({ size = 28 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 28 28" aria-hidden="true">
      <circle cx="14" cy="14" r="5" fill="#338ced" />
      <ellipse cx="14" cy="14" rx="12.5" ry="5.5" fill="none" stroke="#7db4f5" strokeWidth="1.6" transform="rotate(-28 14 14)" />
    </svg>
  )
}

function envLabel(): string {
  const h = window.location.hostname
  if (h === 'localhost' || h === '127.0.0.1') return 'local'
  return /nonprod|dev/.test(h) ? 'dev' : 'prod'
}

function NavItemLink({ to, icon: Icon, label, count, alert, title }: NavItem) {
  return (
    <NavLink
      to={to}
      title={title}
      className={({ isActive }) =>
        clsx(
          'flex items-center gap-2.5 px-2.5 py-2 rounded-md text-[13.5px] transition-colors',
          isActive
            ? 'bg-[#1d2633] text-gray-100 shadow-[inset_2px_0_0_#338ced]'
            : 'text-[#b4bcc8] hover:text-gray-100 hover:bg-gray-800/60',
        )
      }
    >
      <Icon size={16} aria-hidden />
      <span className="truncate">{label}</span>
      {count != null && count > 0 && (
        alert
          ? <span className="ml-auto text-[11px] font-semibold tabular-nums text-[#ffd7d7] bg-[#4a1d20] rounded-full px-1.5 py-px">{count.toLocaleString()}</span>
          : <span className="ml-auto text-[11px] tabular-nums text-gray-500">{count.toLocaleString()}</span>
      )}
    </NavLink>
  )
}

function Group({ title, items }: { title: string; items: NavItem[] }) {
  const id = `nav-${title}`
  return (
    <div role="group" aria-labelledby={id} className="flex flex-col gap-0.5">
      <span id={id} className="px-2.5 pt-1 pb-1 text-[11px] font-semibold tracking-[.06em] uppercase text-gray-500">{title}</span>
      {items.map((it) => <NavItemLink key={it.to} {...it} />)}
    </div>
  )
}

export default function Sidebar() {
  const { data: fleet } = useQuery({ queryKey: ['fleet-stats'], queryFn: () => arraysApi.fleetStats() })
  const { data: sched } = useQuery({ queryKey: ['scheduler'], queryFn: schedulerApi.status })
  // Same query key as the Settings page, so the two share one cached request.
  const { data: settings } = useQuery({ queryKey: ['settings'], queryFn: settingsApi.get, staleTime: 10 * 60_000 })
  const version: string | undefined = settings?.version
  const { data: repl } = useQuery({ queryKey: ['replication'], queryFn: replicationApi.list, staleTime: 5 * 60_000, retry: false })
  const replCrit = repl?.counts.critical ?? 0
  const { data: quota } = useQuery({ queryKey: ['quota-summary'], queryFn: quotasApi.summary, staleTime: 5 * 60_000, retry: false })
  const quotaCrit = quota?.counts.critical ?? 0
  const { data: objs } = useQuery({ queryKey: ['object-storage'], queryFn: objectStorageApi.get, staleTime: 5 * 60_000, retry: false })
  const tenantCrit = objs?.counts.critical ?? 0
  const { data: san } = useQuery({ queryKey: ['san-summary'], queryFn: sanApi.summary, staleTime: 5 * 60_000, retry: false })
  const sanCrit = san?.counts.critical ?? 0
  const { data: inv } = useQuery({ queryKey: ['inventory-summary'], queryFn: inventoryApi.summary, staleTime: 5 * 60_000, retry: false })
  const invCrit = inv?.counts.critical ?? 0
  const { data: paths } = useQuery({ queryKey: ['paths-summary'], queryFn: pathsApi.summary, staleTime: 5 * 60_000, retry: false })
  const pathCrit = paths?.available ? paths.counts.critical : 0
  const { data: prot } = useQuery({ queryKey: ['protection-summary'], queryFn: protectionApi.summary, staleTime: 5 * 60_000, retry: false })
  const snapCrit = prot?.available ? prot.counts.critical : 0
  const last = lastCollection(sched)
  const crit = fleet?.critical_alerts ?? 0

  const counts: Record<string, Partial<NavItem>> = {
    '/fleet': { count: fleet?.total_arrays },
    '/alerts': { count: crit, alert: true, title: crit ? `${crit.toLocaleString()} critical alerts open` : undefined },
    '/replication': { count: replCrit, alert: true, title: replCrit ? `${replCrit} replication relationship${replCrit === 1 ? '' : 's'} critical` : undefined },
    '/snapshots': { count: snapCrit, alert: true, title: snapCrit ? `${snapCrit} volume${snapCrit === 1 ? '' : 's'} whose snapshot schedule stopped` : undefined },
    '/paths': { count: pathCrit, alert: true, title: pathCrit ? `${pathCrit} host${pathCrit === 1 ? '' : 's'} with one path to the array` : undefined },
    '/quotas': { count: quotaCrit, alert: true, title: quotaCrit ? `${quotaCrit} NAS quota${quotaCrit === 1 ? '' : 's'} full or nearly full` : undefined },
    '/object-storage': { count: tenantCrit, alert: true, title: tenantCrit ? `${tenantCrit} StorageGRID tenant${tenantCrit === 1 ? '' : 's'} at or near quota` : undefined },
    '/san': { count: sanCrit, alert: true, title: sanCrit ? `${sanCrit} critical SAN fabric alert${sanCrit === 1 ? '' : 's'}` : undefined },
    '/inventory': { count: invCrit, alert: true, title: invCrit ? `${invCrit} array${invCrit === 1 ? '' : 's'} unreachable or in the wrong collector zone` : undefined },
  }
  const items = (group: string): NavItem[] =>
    PAGES.filter((p) => p.group === group).map((p) => ({ ...p, ...counts[p.to] }))

  return (
    <aside className="w-[232px] bg-sidebar border-r border-[#1f242d] flex flex-col shrink-0 px-3.5 py-4 gap-4 overflow-y-auto">
      <div className="flex items-center gap-2.5 px-1.5">
        <OrbitsMark />
        <div className="flex flex-col leading-tight">
          <span className="font-bold tracking-[.08em] text-[15px] text-gray-100">ORBITS</span>
          <span className="text-[11px] text-gray-500">Storage observability</span>
        </div>
      </div>

      <SearchBox />

      <nav aria-label="Main" className="flex flex-col gap-3">
        <Group title="Storage" items={items('Storage')} />
        <Group title="Backup" items={items('Backup')} />
        <Group title="Assistant" items={items('Assistant')} />
      </nav>

      <div className="mt-auto flex flex-col gap-2.5 text-xs text-gray-500">
        {items('Admin').map((it) => <NavItemLink key={it.to} {...it} />)}
        <div className="flex items-center gap-2 px-2.5"
             title={last ? `Last metrics collection ${parseUtc(last)?.toLocaleString()}` : undefined}>
          {sched == null ? (
            <><span className="w-2 h-2 rounded-full bg-gray-600 shrink-0" />Collector status unknown</>
          ) : sched.running ? (
            <><span className="w-2 h-2 rounded-full bg-[#53c556] shrink-0" />Collectors running{last ? ` · ${ago(last)}` : ''}</>
          ) : (
            <><span className="w-2 h-2 rounded-full bg-[#fbb315] shrink-0" />Collectors stopped</>
          )}
        </div>
        <div className="px-2.5 text-gray-600">{version ? `v${version} · ` : ''}{envLabel()}</div>
      </div>
    </aside>
  )
}
