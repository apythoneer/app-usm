import { useQuery } from '@tanstack/react-query'
import { fmtWwn, sanApi, type SanLogin } from '@/api/san'
import { StatusLabel, type StatusKey } from '@/components/overview/ui'

const VERDICT: Record<string, { status: StatusKey; label: string }> = {
  redundant: { status: 'good', label: 'Redundant' },
  single_fabric: { status: 'warning', label: 'Single fabric' },
  partial: { status: 'warning', label: 'Partly logged in' },
  not_logged_in: { status: 'neutral', label: 'Not on a monitored switch' },
}

function LoginLine({ l }: { l: SanLogin }) {
  const bad = l.alerts.find((a) => a.level === 'critical') ?? l.alerts[0]
  const o = l.optics
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-[12px]">
      <span className="font-mono text-gray-200">{l.switch} {l.port}</span>
      <span className={l.state === 'Online' || l.state === 'up' ? 'text-gray-400' : 'text-[#f06a6b]'}>
        {l.state ?? '—'}{l.speed ? ` · ${l.speed}` : ''}{l.vsan != null ? ` · VSAN ${l.vsan}` : ''}
      </span>
      {o && o.rx != null && (
        <span className={o.level ? '' : 'text-gray-500'} title={o.reason ?? undefined} style={o.level ? { color: o.level === 'critical' ? '#f06a6b' : '#fbb315' } : undefined}>
          Rx {o.rx} {o.unit}{o.tx != null ? ` · Tx ${o.tx} ${o.unit}` : ''}
        </span>
      )}
      {bad && <StatusLabel status={bad.level === 'critical' ? 'critical' : 'warning'}>{bad.title}{l.alerts.length > 1 ? ` +${l.alerts.length - 1}` : ''}</StatusLabel>}
    </div>
  )
}

/** Host dialog: where each of the host's WWNs is logged into the SAN, its zones and the array ports zoned with it. */
export default function SanPathSection({ array, host }: { array: string; host: string }) {
  const q = useQuery({ queryKey: ['san-path', array, host], queryFn: () => sanApi.path(array, host), staleTime: 5 * 60_000, retry: false })
  const p = q.data
  if (q.isError || (p && !p.known)) return null
  const v = p?.verdict ? VERDICT[p.verdict] : undefined
  return (
    <div className="bg-gray-800 rounded-lg p-3 flex flex-col gap-2">
      <div className="flex items-center justify-between gap-2">
        <h4 className="text-xs text-gray-500 uppercase tracking-wide">SAN path</h4>
        {v && <StatusLabel status={v.status} className="text-[12px] font-medium">{v.label}</StatusLabel>}
      </div>
      {!p ? <p className="text-xs text-gray-500">Loading…</p> : (
        <>
          <p className="text-[12px] text-gray-400">{p.reason}</p>
          {p.wwns.map((w) => (
            <div key={w.wwn} className="border-t border-gray-700/60 pt-2 flex flex-col gap-1">
              <span className="font-mono text-[12px] text-gray-300">{fmtWwn(w.wwn)}</span>
              {w.logins.length ? w.logins.map((l) => <LoginLine key={`${l.switch_key}|${l.port}`} l={l} />)
                : <span className="text-[12px] text-gray-500">Not logged into a monitored switch</span>}
              {w.zones.length > 0 && <span className="text-[11.5px] text-gray-500">Zones: <span className="font-mono">{w.zones.slice(0, 4).join(', ')}{w.zones.length > 4 ? ` +${w.zones.length - 4}` : ''}</span></span>}
              {w.array_ports.length > 0 && (
                <span className="text-[11.5px] text-gray-500">
                  Zoned to: <span className="font-mono text-gray-300">{w.array_ports.map((a) => `${a.array_name} ${a.port}${a.logged_in ? '' : ' (not logged in)'}`).join(', ')}</span>
                </span>
              )}
            </div>
          ))}
        </>
      )}
    </div>
  )
}
