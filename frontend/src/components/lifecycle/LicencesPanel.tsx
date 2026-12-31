import type { ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { KeyRound } from 'lucide-react'
import {
  lifecycleApi, type CvoLicence, type CvoResponse, type Pure1Licence, type Pure1Response, type Pure1Subscription,
} from '@/api/lifecycle'
import { Meter, StatusLabel, type StatusKey } from '@/components/overview/ui'
import { openArray } from '@/components/arrays/arrayDetail'
import { formatTB as tb } from '@/utils/formatters'

const WARN_DAYS = 90
const CRIT_DAYS = 30

/** Pure's product names use "//" ("//Block - Performance", "Evergreen//Forever"). */
function cleanName(s: string | null | undefined): string {
  return (s ?? '').replace(/^\/\//, '').replace(/\/\//g, ' ').trim() || '—'
}

/** A calendar date ('2028-01-29'), shown as-is: formatting it as a UTC-midnight timestamp
 *  in a US time zone would show the day before. */
function date(d: string | null | undefined): string {
  if (!d) return '—'
  const t = new Date(`${d.slice(0, 10)}T00:00:00Z`)
  return isNaN(t.getTime()) ? d : t.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' })
}

function termStatus(days: number): { status: StatusKey; label: string } {
  if (days < 0) return { status: 'critical', label: 'Expired' }
  if (days <= CRIT_DAYS) return { status: 'critical', label: 'Renew now' }
  if (days <= WARN_DAYS) return { status: 'warning', label: 'Renew soon' }
  return { status: 'good', label: 'Current' }
}

/** Same term cell for every licence: dates, then status + days left. */
function Term({ start, end, days, extra }: { start?: string | null; end: string | null; days: number | null; extra?: string }) {
  if (!end || days == null) return <span className="text-gray-500">not read yet</span>
  const st = termStatus(days)
  return (
    <span className="flex flex-col gap-0.5 whitespace-nowrap">
      <span className="text-gray-200 tabular-nums">{start ? `${date(start)} → ` : ''}{date(end)}{extra ? ` · ${extra}` : ''}</span>
      <StatusLabel status={st.status} className="text-[11px]">
        {st.label} · {days < 0 ? `ended ${-days} days ago` : `${days} days left`}
      </StatusLabel>
    </span>
  )
}

function UsedMeter({ pct, text, over }: { pct: number | null; text: string; over?: boolean }) {
  if (pct == null) return <span className="text-gray-500">—</span>
  return (
    <div className="min-w-[160px]">
      <Meter pct={pct} scale={Math.max(100, pct)} tick={over ? 100 : undefined} label={text}
        color={over && pct > 100 ? '#dc3c3d' : undefined} />
      <span className="mt-1 block text-[11px] text-gray-400 tabular-nums">{text}</span>
    </div>
  )
}

function Section({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section className="min-w-0">
      <h4 className="text-[11px] font-semibold uppercase tracking-[.06em] text-gray-400 mb-1">{title}</h4>
      <div className="overflow-x-auto">{children}</div>
    </section>
  )
}

const TH = 'px-3 py-1.5 font-medium'
const TD = 'px-3 py-2'

function PureTable({ data }: { data: Pure1Response }) {
  const licensedSubs = new Set(data.licenses.map((l) => l.subscription))
  const otherSubs: Pure1Subscription[] = data.subscriptions.filter((s) => !licensedSubs.has(s.name))
  return (
    <table className="w-full text-xs">
      <thead>
        <tr className="text-left text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
          <th className={`${TH} w-[28%]`}>Licence</th>
          <th className={`${TH} w-[20%]`}>Term</th>
          <th className={`${TH} text-right`}>Reserved</th>
          <th className={TH}>Effective used</th>
          <th className={`${TH} text-right`}>On-demand (avg)</th>
          <th className={`${TH} text-right`}>Data reduction</th>
          <th className={`${TH} text-right`}>Arrays</th>
        </tr>
      </thead>
      <tbody className="divide-y divide-gray-800/60">
        {data.licenses.map((l: Pure1Licence) => (
          <tr key={l.name} className="hover:bg-gray-800/30 align-top">
            <td className={`${TD} text-gray-200`}>
              {cleanName(l.name)}
              <span className="block text-[11px] text-gray-500">{cleanName(l.service_tier)} · subscription {l.subscription ?? '—'}</span>
            </td>
            <td className={TD}><Term start={l.start_date} end={l.expiration_date} days={l.days_left} /></td>
            <td className={`${TD} text-right text-gray-200 tabular-nums`}>{tb(l.reserved_tib)}</td>
            <td className={TD}>
              <UsedMeter pct={l.used_pct} over
                text={`${tb(l.effective_used_tib)}${l.used_pct != null ? ` · ${l.used_pct.toFixed(0)}% of reserved` : ''}`} />
            </td>
            <td className={`${TD} text-right text-gray-300 tabular-nums`}>{l.on_demand_avg_tib ? tb(l.on_demand_avg_tib) : '—'}</td>
            <td className={`${TD} text-right text-gray-300 tabular-nums`}>{l.data_reduction ? `${l.data_reduction.toFixed(1)}:1` : '—'}</td>
            <td className={`${TD} text-right text-gray-300 tabular-nums`} title={l.arrays.join(', ')}>{l.array_count}</td>
          </tr>
        ))}
        {otherSubs.map((s) => (
          <tr key={s.name} className="hover:bg-gray-800/30 align-top">
            <td className={`${TD} text-gray-200`}>
              {cleanName(s.service ?? 'Subscription')}
              <span className="block text-[11px] text-gray-500">subscription {s.name} · no capacity reservation</span>
            </td>
            <td className={TD}><Term start={s.start_date} end={s.expiration_date} days={s.days_left} /></td>
            <td className={`${TD} text-right text-gray-500`} colSpan={4}>—</td>
            <td className={`${TD} text-right text-gray-300 tabular-nums`}>
              {data.arrays.filter((a) => a.subscription_name === s.name).length || '—'}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

function CvoTable({ items, totals }: { items: CvoLicence[]; totals: CvoResponse['totals'] }) {
  return (
    <table className="w-full text-xs">
      <thead>
        <tr className="text-left text-[11px] uppercase tracking-wide text-gray-500 border-b border-gray-800">
          <th className={`${TH} w-[28%]`}>System</th>
          <th className={`${TH} w-[20%]`}>Term</th>
          <th className={`${TH} text-right`}>Nodes</th>
          <th className={TH}>Used of usable</th>
          <th className={`${TH} text-right`}>Provisioned</th>
        </tr>
      </thead>
      <tbody className="divide-y divide-gray-800/60">
        {items.map((c) => (
          <tr key={c.array_name} className="hover:bg-gray-800/30 align-top">
            <td className={TD}>
              <button onClick={() => openArray(c.array_name)} className="font-mono text-gray-200 hover:text-brand-300 text-left">
                {c.array_name}
              </button>
              <span className="block text-[11px] text-gray-500">{c.site ?? '—'}{!c.reporting ? ' · not reporting' : ''}</span>
            </td>
            <td className={TD}>
              <Term end={c.licence?.expires_at ?? null} days={c.licence?.days_left ?? null}
                extra={c.licence?.evaluation ? 'evaluation' : undefined} />
            </td>
            <td className={`${TD} text-right text-gray-300 tabular-nums`}>{c.licence?.nodes ?? '—'}</td>
            <td className={TD}>
              <UsedMeter pct={c.used_pct}
                text={`${tb(c.used_tib)} of ${tb(c.usable_tib)}${c.used_pct != null ? ` · ${c.used_pct.toFixed(0)}%` : ''}`} />
            </td>
            <td className={`${TD} text-right text-gray-200 tabular-nums whitespace-nowrap`}>
              {tb(c.provisioned_tib)}
              {c.provisioned_pct != null && <span className="block text-[11px] text-gray-500">{c.provisioned_pct.toFixed(0)}% of usable</span>}
            </td>
          </tr>
        ))}
      </tbody>
      <tfoot>
        <tr className="border-t border-gray-800 text-gray-400">
          <td className={`${TD} font-medium`} colSpan={3}>All CVOs</td>
          <td className={`${TD} tabular-nums`}>{tb(totals.used_tib)} of {tb(totals.usable_tib)}</td>
          <td className={`${TD} text-right tabular-nums`}>{tb(totals.provisioned_tib)}</td>
        </tr>
      </tfoot>
    </table>
  )
}

/** Capacity page: every licence with a term, Pure Evergreen (Pure1) and Cloud Volumes ONTAP
 *  (ONTAP), in one panel. Each section shows once its source has data. */
export default function LicencesPanel() {
  const pureQ = useQuery({ queryKey: ['pure1-licensing'], queryFn: lifecycleApi.pure1, staleTime: 10 * 60_000, retry: false })
  const cvoQ = useQuery({ queryKey: ['cvo-licensing'], queryFn: lifecycleApi.cvo, staleTime: 10 * 60_000, retry: false })
  const pure = pureQ.data && (pureQ.data.licenses.length || pureQ.data.subscriptions.length) ? pureQ.data : null
  const cvo = (cvoQ.data?.items ?? []).filter((i) => i.enabled)
  if (!pure && !cvo.length) return null

  const terms = [
    ...(pure?.licenses.map((l) => l.days_left) ?? []),
    ...(pure?.subscriptions.map((s) => s.days_left) ?? []),
    ...cvo.map((c) => c.licence?.days_left ?? null),
  ].filter((d): d is number => d != null)
  const due = terms.filter((d) => d <= WARN_DAYS).length

  return (
    <div className="card flex flex-col gap-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold text-gray-300 inline-flex items-center gap-2">
          <KeyRound size={14} className="text-gray-500" aria-hidden />Licences
        </h3>
        {due > 0 && <span className="text-[11px] text-gray-500">{due} due within {WARN_DAYS} days</span>}
      </div>

      {pure && <Section title="Pure Evergreen"><PureTable data={pure} /></Section>}
      {cvo.length > 0 && cvoQ.data && (
        <Section title="Cloud Volumes ONTAP"><CvoTable items={cvo} totals={cvoQ.data.totals} /></Section>
      )}

      <div className="text-[11px] text-gray-500 space-y-0.5">
        {pure && <p>Evergreen One capacity is effective (after data reduction), so it isn't comparable with physical used capacity.</p>}
        {cvo.length > 0 && (
          <p>CVO licensed capacity is held in the NetApp Console and isn't available yet. Provisioned can exceed usable: volumes are thin and cold data tiers to object storage.</p>
        )}
      </div>
    </div>
  )
}
