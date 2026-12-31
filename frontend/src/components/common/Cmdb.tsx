import type { CmdbApp } from '@/api/types'

// Shared CMDB badges (Hosts, Volumes, array details). Text labels, never colour
// alone: SOX / BIA / Critical / Decom read the same in any theme or print.

export function CmdbFlags({ p }: { p: { sox?: boolean; bia?: boolean; critical?: boolean; decom?: boolean } }) {
  const f = [p.sox && 'SOX', p.bia && 'BIA', p.critical && 'Critical'].filter(Boolean) as string[]
  return (
    <>
      {f.map((x) => (
        <span key={x} className="ml-1 text-[10px] font-semibold px-1 py-px rounded border border-amber-500/40 text-amber-300 bg-amber-500/10">{x}</span>
      ))}
      {p.decom && (
        <span className="ml-1 text-[10px] font-semibold px-1 py-px rounded border border-red-500/40 text-red-300 bg-red-500/10"
              title="The CMDB lists this server as being decommissioned: storage still mapped to it can likely be reclaimed">Decom</span>
      )}
    </>
  )
}

export function EnvBadge({ env }: { env?: string | null }) {
  if (!env) return <span className="text-gray-600">—</span>
  const prod = env === 'PRODUCTION'
  const decom = env.startsWith('DECOM') || env.includes('DECOMMISSIONED')
  return (
    <span className={`text-[10px] font-semibold px-1.5 py-0.5 rounded border whitespace-nowrap ${prod
      ? 'border-blue-500/40 text-blue-300 bg-blue-500/10'
      : decom ? 'border-red-500/40 text-red-300 bg-red-500/10' : 'border-gray-600 text-gray-300 bg-gray-800'}`}>{env}</span>
  )
}

/** First two app acronyms + "+N", with every app in the tooltip. */
export function AppList({ apps }: { apps: Pick<CmdbApp, 'acronym' | 'name'>[] }) {
  if (!apps.length) return <span className="text-gray-600">—</span>
  return (
    <span title={apps.map((a) => `${a.acronym}: ${a.name}`).join('\n')}>
      {apps.slice(0, 2).map((a) => a.acronym).join(', ')}
      {apps.length > 2 && <span className="text-gray-500"> +{apps.length - 2}</span>}
    </span>
  )
}
