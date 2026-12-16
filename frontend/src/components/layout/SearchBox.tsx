import { useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Search, Server } from 'lucide-react'
import { clsx } from 'clsx'
import { arraysApi } from '@/api/arrays'
import { vendorName } from '@/utils/formatters'
import { openArray } from '@/components/arrays/arrayDetail'
import { PAGES } from './nav'

type Hit =
  | { kind: 'page'; key: string; label: string; sub: string; to: string }
  | { kind: 'array'; key: string; label: string; sub: string; name: string }

/** Sidebar quick search (Ctrl+K): jump to a page, or open any array's detail. */
export default function SearchBox() {
  const navigate = useNavigate()
  const input = useRef<HTMLInputElement>(null)
  const [q, setQ] = useState('')
  const [open, setOpen] = useState(false)
  const [sel, setSel] = useState(0)

  // The array list is only fetched once someone starts typing.
  const { data: rows = [] } = useQuery({
    queryKey: ['arrays-table'],
    queryFn: () => arraysApi.table(),
    enabled: open && q.length > 0,
  })

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault()
        input.current?.focus()
        input.current?.select()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const hits: Hit[] = useMemo(() => {
    const s = q.trim().toLowerCase()
    if (!s) return []
    const pages: Hit[] = PAGES.filter((p) => p.label.toLowerCase().includes(s))
      .map((p) => ({ kind: 'page', key: p.to, label: p.label, sub: p.group, to: p.to }))
    const arrays: Hit[] = rows
      .filter((r) => r.array_name.toLowerCase().includes(s) || (r.model || '').toLowerCase().includes(s))
      .slice(0, 8)
      .map((r) => ({
        kind: 'array', key: r.array_name, label: r.array_name, name: r.array_name,
        sub: [vendorName(r.vendor), r.model, r.group].filter(Boolean).join(' · '),
      }))
    return [...pages, ...arrays]
  }, [q, rows])

  const go = (h: Hit) => {
    if (h.kind === 'page') navigate(h.to)
    else openArray(h.name)
    setQ('')
    setOpen(false)
    input.current?.blur()
  }

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'ArrowDown') { e.preventDefault(); setSel((i) => Math.min(i + 1, hits.length - 1)) }
    else if (e.key === 'ArrowUp') { e.preventDefault(); setSel((i) => Math.max(i - 1, 0)) }
    else if (e.key === 'Enter' && hits[sel]) { e.preventDefault(); go(hits[sel]) }
    else if (e.key === 'Escape') { setQ(''); setOpen(false); input.current?.blur() }
  }

  return (
    <div className="relative">
      <label className="flex items-center gap-2 bg-[#181c24] border border-gray-800 rounded-lg px-2.5 py-2 text-gray-500 focus-within:border-brand-600">
        <Search size={15} aria-hidden />
        <input
          ref={input}
          value={q}
          onChange={(e) => { setQ(e.target.value); setSel(0); setOpen(true) }}
          onFocus={() => setOpen(true)}
          onBlur={() => setTimeout(() => setOpen(false), 150)}
          onKeyDown={onKeyDown}
          placeholder="Search"
          aria-label="Search pages and arrays"
          role="combobox"
          aria-expanded={open && hits.length > 0}
          aria-controls="search-results"
          className="flex-1 min-w-0 bg-transparent text-[13px] text-gray-100 placeholder:text-gray-500 focus:outline-none"
        />
        <kbd className="font-mono text-[10.5px] border border-gray-700 rounded px-1.5 py-px">Ctrl K</kbd>
      </label>
      {open && q.trim() && (
        <ul id="search-results" role="listbox"
            className="absolute z-50 left-0 right-0 mt-1 max-h-80 overflow-y-auto bg-[#1a1e27] border border-gray-700 rounded-lg shadow-2xl py-1">
          {hits.length === 0 && <li className="px-3 py-2 text-xs text-gray-500">No pages or arrays match</li>}
          {hits.map((h, i) => (
            <li key={`${h.kind}:${h.key}`} role="option" aria-selected={i === sel}
                onMouseDown={(e) => { e.preventDefault(); go(h) }}
                onMouseEnter={() => setSel(i)}
                className={clsx('flex items-center gap-2 px-3 py-1.5 cursor-pointer', i === sel && 'bg-gray-800')}>
              {h.kind === 'array' ? <Server size={13} className="text-gray-500 shrink-0" aria-hidden /> : <span className="w-[13px]" />}
              <span className="min-w-0 flex flex-col">
                <span className={clsx('text-[13px] text-gray-100 truncate', h.kind === 'array' && 'font-mono')}>{h.label}</span>
                <span className="text-[11px] text-gray-500 truncate">{h.sub}</span>
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
