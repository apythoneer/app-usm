import type { LifecycleItem, LifecycleKind, LifecycleLevel } from '@/api/lifecycle'

/** Lifecycle items that read as one line: same level, kind, vendor and kind of item
 *  (e.g. ten HPE arrays reaching end of support, or four expired NetApp certificates). */
export interface LifecycleGroup {
  key: string
  level: LifecycleLevel
  kind: LifecycleKind
  vendor: string
  title: string
  count: number
  systems: string[]
  detail: string
  first: LifecycleItem       // soonest / most overdue
  last: LifecycleItem
  arrayName: string | null   // set when the group is one ORBITS array
}

function family(i: LifecycleItem): string {
  if (i.kind === 'certificate') return 'Certificates'
  if (i.kind === 'eosl') return 'End of support'
  return i.item
}

const LEVEL_ORDER: Record<LifecycleLevel, number> = { expired: 0, critical: 1, warning: 2 }

export function groupLifecycle(items: LifecycleItem[]): LifecycleGroup[] {
  const map = new Map<string, LifecycleItem[]>()
  for (const i of items) {
    const k = [i.level, i.kind, i.vendor, family(i)].join('|')
    const list = map.get(k)
    if (list) list.push(i)
    else map.set(k, [i])
  }
  const out: LifecycleGroup[] = []
  for (const [key, list] of map) {
    const sorted = [...list].sort((a, b) => a.days_left - b.days_left)
    const i = sorted[0]
    const systems = [...new Set(sorted.map((x) => x.system))]
    const fam = family(i)
    const title = list.length === 1 ? i.item : `${fam} (${list.length})`
    out.push({
      key, level: i.level, kind: i.kind, vendor: i.vendor, title, count: list.length, systems,
      detail: list.length === 1 ? i.detail : '',
      first: i, last: sorted[sorted.length - 1],
      arrayName: systems.length === 1 ? i.array_name : null,
    })
  }
  // Within a level, soonest first (for expired: the most recent first).
  return out.sort((a, b) => LEVEL_ORDER[a.level] - LEVEL_ORDER[b.level]
    || (a.level === 'expired' ? b.last.days_left - a.last.days_left : a.first.days_left - b.first.days_left))
}

export function relDays(d: number): string {
  if (d < 0) return `${-d} day${d === -1 ? '' : 's'} ago`
  if (d === 0) return 'today'
  return `in ${d} day${d === 1 ? '' : 's'}`
}
