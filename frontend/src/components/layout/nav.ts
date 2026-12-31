import {
  LayoutDashboard, Server, Layers, Monitor, Bell, LineChart, Gauge, Settings,
  Sparkles, Archive, ArrowRightLeft, FolderTree, Boxes, Network, type LucideIcon,
  Sparkles, Archive, ArrowRightLeft, FolderTree, Boxes, Radar, type LucideIcon,
  Sparkles, Archive, ArrowRightLeft, FolderTree, Boxes, Cable, type LucideIcon,
} from 'lucide-react'

/** Page list, also used by the search box and the top bar's breadcrumb. */
export const PAGES: { group: string; to: string; icon: LucideIcon; label: string }[] = [
  { group: 'Storage',   to: '/dashboard', icon: LayoutDashboard, label: 'Overview' },
  { group: 'Storage',   to: '/fleet',     icon: Server,          label: 'Fleet' },
  { group: 'Storage',   to: '/capacity',  icon: Gauge,           label: 'Capacity' },
  { group: 'Storage',   to: '/analytics', icon: LineChart,       label: 'Analytics' },
  { group: 'Storage',   to: '/volumes',   icon: Layers,          label: 'Volumes' },
  { group: 'Storage',   to: '/hosts',     icon: Monitor,         label: 'Hosts' },
  { group: 'Storage',   to: '/alerts',    icon: Bell,            label: 'Alerts' },
  { group: 'Storage',   to: '/replication', icon: ArrowRightLeft, label: 'Replication' },
  { group: 'Storage',   to: '/paths',     icon: Cable,           label: 'Host paths' },
  { group: 'Storage',   to: '/quotas',    icon: FolderTree,      label: 'NAS quotas' },
  { group: 'Storage',   to: '/object-storage', icon: Boxes,     label: 'Object storage' },
  { group: 'Storage',   to: '/san',       icon: Network,         label: 'SAN fabric' },
  { group: 'Storage',   to: '/inventory', icon: Radar,           label: 'Inventory health' },
  { group: 'Backup',    to: '/backup',    icon: Archive,         label: 'Commvault backups' },
  { group: 'Assistant', to: '/chat',      icon: Sparkles,        label: 'Ask ORBITS' },
  { group: 'Admin',     to: '/settings',  icon: Settings,        label: 'Settings' },
]
