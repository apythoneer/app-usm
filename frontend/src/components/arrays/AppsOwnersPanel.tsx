import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { hostsApi } from '@/api/hosts'
import { CmdbFlags, EnvBadge } from '@/components/common/Cmdb'
import { closeArray } from './arrayDetail'

const APPS_SHOWN = 15

/** Who depends on this array: the CMDB servers behind its hosts, their
 *  applications (SOX first), owner teams and environments. */
export default function AppsOwnersPanel({ arrayName }: { arrayName: string }) {
  const [allApps, setAllApps] = useState(false)
  const { data: s, isLoading, isError } = useQuery({
    queryKey: ['hosts', 'cmdb-summary', arrayName, ''],
    queryFn: () => hostsApi.cmdbSummary({ array_name: arrayName }),
    staleTime: 5 * 60_000,
  })

  if (isLoading) return <p className="text-gray-500 text-sm py-4 text-center">Loading…</p>
  if (isError || !s?.available) return <p className="text-gray-500 text-sm py-4 text-center">The CMDB is not available right now.</p>
  if (!s.hosts) return <p className="text-gray-500 text-sm py-4 text-center">No hosts are registered on this array, so there is nothing to look up in the CMDB.</p>

  if (!s.matched && s.hypervisors && s.hypervisors === s.servers) {
    return (
      <p className="text-gray-500 text-sm py-4 text-center">
        All {s.hypervisors} hosts on this array are hypervisors (ESX / Hyper-V). Their virtual machines carry the
        applications, and the CMDB does not link those VMs to this array.
      </p>
    )
  }

  const apps = s.apps ?? []
  const shown = allApps ? apps : apps.slice(0, APPS_SHOWN)
  const hostsLink = (extra = '') => `/hosts?array=${encodeURIComponent(arrayName)}${extra}`
  const stat = (label: string, value: string, sub: string, to?: string, tone = 'text-white') => (
    <div className="bg-gray-800 rounded-lg p-3">
      <div className="text-[11px] text-gray-500 uppercase tracking-wide">{label}</div>
      <div className={`text-xl font-semibold mt-0.5 ${tone}`}>
        {to ? <Link to={to} onClick={closeArray} className="hover:underline">{value}</Link> : value}
      </div>
      <div className="text-[11px] text-gray-500">{sub}</div>
    </div>
  )

  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        {stat('In the CMDB', s.match_pct != null ? `${s.match_pct}%` : '—',
          `${s.matched} of ${(s.matched ?? 0) + (s.unmatched ?? 0)} servers${s.hypervisors ? ` · ${s.hypervisors} hypervisors` : ''}`)}
        {stat('Production', String(s.environments?.find((e) => e.environment === 'PRODUCTION')?.servers ?? 0), 'servers',
          hostsLink('&env=PRODUCTION'))}
        {stat('SOX servers', String(s.sox_servers ?? 0), `${s.critical_servers ?? 0} run a critical app`,
          s.sox_servers ? hostsLink('&sox=1') : undefined, s.sox_servers ? 'text-amber-300' : 'text-white')}
        {stat('Being decommissioned', String(s.decom_servers ?? 0), 'reclaim candidates',
          s.decom_servers ? hostsLink('&decom=1') : undefined, s.decom_servers ? 'text-red-300' : 'text-white')}
      </div>

      {(s.environments?.length ?? 0) > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs text-gray-400">
          <span className="text-gray-500">Environments:</span>
          {s.environments!.map((e) => (
            <span key={e.environment} className="inline-flex items-center gap-1"><EnvBadge env={e.environment} /> {e.servers}</span>
          ))}
        </div>
      )}

      <div>
        <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">
          Applications ({s.apps_total ?? apps.length})
        </h4>
        {apps.length === 0 ? (
          <p className="text-xs text-gray-600">No applications are linked to these servers in the CMDB.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead>
                <tr className="border-b border-gray-700/50 bg-gray-800/40">
                  <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Application</th>
                  <th className="px-3 py-1.5 text-right text-xs text-gray-500 uppercase" title="Distinct servers on this array that run the app">Servers</th>
                  <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase">Environments</th>
                  <th className="px-3 py-1.5 text-left text-xs text-gray-500 uppercase" title="Other arrays the same servers use">Also on</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-gray-800/50">
                {shown.map((a) => {
                  const others = a.arrays.filter((x) => x.toLowerCase() !== arrayName.toLowerCase())
                  return (
                    <tr key={a.acronym} className="hover:bg-gray-800/30">
                      <td className="px-3 py-1.5 text-xs">
                        <Link to={hostsLink(`&q=${encodeURIComponent(a.acronym)}`)} onClick={closeArray}
                              className="font-medium text-gray-200 hover:text-brand-400" title={a.name}>{a.acronym}</Link>
                        <CmdbFlags p={a} />
                        <div className="text-[11px] text-gray-500 truncate max-w-[18rem]">{a.name}{a.tier ? ` · ${a.tier}` : ''}</div>
                      </td>
                      <td className="px-3 py-1.5 text-xs text-gray-300 text-right">{a.servers}</td>
                      <td className="px-3 py-1.5 text-xs text-gray-400">{a.environments.join(', ') || '—'}</td>
                      <td className="px-3 py-1.5 text-xs text-gray-500" title={others.join(', ')}>
                        {others.length ? `${others.slice(0, 2).join(', ')}${others.length > 2 ? ` +${others.length - 2}` : ''}` : '—'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            {apps.length > APPS_SHOWN && (
              <button onClick={() => setAllApps(!allApps)} className="mt-2 text-xs text-brand-400 hover:text-brand-300">
                {allApps ? 'Show fewer' : `Show all ${apps.length}`}
              </button>
            )}
          </div>
        )}
      </div>

      {(s.owners?.length ?? 0) > 0 && (
        <div>
          <h4 className="text-xs text-gray-500 uppercase tracking-wide mb-2">Owner teams ({s.owners!.length})</h4>
          <ul className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-1">
            {s.owners!.map((o) => (
              <li key={o.team} className="flex items-baseline justify-between gap-2 text-xs">
                <Link to={hostsLink(`&owner=${encodeURIComponent(o.team)}`)} onClick={closeArray}
                      className="text-gray-300 hover:text-brand-400 truncate">{o.team}</Link>
                <span className="text-gray-500 whitespace-nowrap">
                  {o.servers} server{o.servers === 1 ? '' : 's'}{o.sox_servers ? <span className="text-amber-300"> · {o.sox_servers} SOX</span> : null}
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      <p className="text-[11px] text-gray-600">
        From the CMDB, matched by host name. Servers count once even when they have several host entries.
      </p>
    </div>
  )
}
