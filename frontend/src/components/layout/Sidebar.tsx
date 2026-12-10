import { NavLink } from 'react-router-dom'
import {
  LayoutDashboard, LayoutGrid, HardDrive, Server, Bell, BarChart2, Settings, PieChart,
  MessageSquare, DatabaseBackup, type LucideIcon,
} from 'lucide-react'
import { clsx } from 'clsx'

type NavItem = { to: string; icon: LucideIcon; label: string }

// Pages grouped by domain. Storage AI and Settings span both, so they sit
// outside the groups at the bottom.
const GROUPS: { title: string; items: NavItem[] }[] = [
  {
    title: 'Storage',
    items: [
      { to: '/dashboard', icon: LayoutDashboard, label: 'Dashboard' },
      { to: '/fleet',     icon: LayoutGrid,      label: 'Fleet' },
      { to: '/volumes',   icon: HardDrive,       label: 'Volumes' },
      { to: '/hosts',     icon: Server,          label: 'Hosts' },
      { to: '/alerts',    icon: Bell,            label: 'Alerts' },
      { to: '/analytics', icon: BarChart2,       label: 'Analytics' },
      { to: '/capacity',  icon: PieChart,        label: 'Capacity' },
    ],
  },
  {
    title: 'Backup',
    items: [
      { to: '/backup', icon: DatabaseBackup, label: 'Backup Operations' },
    ],
  },
]

const UNGROUPED: NavItem[] = [
  { to: '/chat',     icon: MessageSquare, label: 'Storage AI' },
  { to: '/settings', icon: Settings,      label: 'Settings' },
]

function NavItemLink({ to, icon: Icon, label }: NavItem) {
  return (
    <NavLink
      to={to}
      className={({ isActive }) =>
        clsx(
          'flex items-center gap-3 px-3 py-2 rounded-lg text-sm font-medium transition-colors',
          isActive
            ? 'bg-brand-600/20 text-brand-400'
            : 'text-gray-400 hover:text-white hover:bg-gray-800'
        )
      }
    >
      <Icon size={16} />
      {label}
    </NavLink>
  )
}

export default function Sidebar() {
  return (
    <aside className="w-56 bg-gray-900 border-r border-gray-800 flex flex-col shrink-0">
      {/* Logo */}
      <div className="h-14 flex items-center px-4 border-b border-gray-800">
        <span className="text-brand-500 font-bold text-lg tracking-tight">ORBITS</span>
        <span className="text-gray-500 text-[10px] ml-2 leading-tight">Observability<br/>&amp; Reporting</span>
      </div>

      {/* Nav */}
      <nav className="flex-1 py-4 px-2 flex flex-col gap-4 overflow-y-auto" aria-label="Main">
        {GROUPS.map((g) => (
          <div key={g.title} role="group" aria-labelledby={`nav-${g.title}`}>
            <div id={`nav-${g.title}`}
                 className="px-3 pb-1.5 text-[10px] font-semibold uppercase tracking-wider text-gray-500">
              {g.title}
            </div>
            <div className="space-y-1">
              {g.items.map((item) => <NavItemLink key={item.to} {...item} />)}
            </div>
          </div>
        ))}
        <div className="mt-auto pt-3 border-t border-gray-800 space-y-1">
          {UNGROUPED.map((item) => <NavItemLink key={item.to} {...item} />)}
        </div>
      </nav>

      <div className="p-4 border-t border-gray-800 text-xs text-gray-600 leading-relaxed">
        <div className="text-gray-400 font-medium">Observability &amp; Reporting for Backup, Infrastructure, Telemetry &amp; Storage</div>
        <div className="text-gray-600">powered by USM · v3.0</div>
      </div>
    </aside>
  )
}
