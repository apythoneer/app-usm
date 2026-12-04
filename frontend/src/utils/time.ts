// ── Timestamps ───────────────────────────────────────────────────────────────
// The API sends date-times as ISO-8601 UTC ("2026-12-04T05:28:33Z"). Older or
// vendor values may still arrive without an offset ("2026-12-04 05:28:33") — those
// are UTC too, but `new Date()` reads an offset-less date-time as LOCAL time,
// which put alert "Seen" 6 h after "Reported" and the Analytics axis in the
// future. Date-only values ("2026-12-01") are calendar days: `new Date()` reads
// them as UTC midnight, which is the previous evening in the Americas, so they
// are parsed as LOCAL dates instead. Use parseUtc() for every API timestamp.

const DATE_ONLY = /^(\d{4})-(\d{2})-(\d{2})$/
const NAIVE_DT = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}(?::\d{2})?)(\.\d+)?(Z|[+-]\d{2}(?::?\d{2})?)?$/i

export function parseUtc(v?: string | number | Date | null): Date | null {
  if (v == null || v === '') return null
  if (v instanceof Date) return Number.isNaN(v.getTime()) ? null : v
  if (typeof v === 'number') return new Date(v)
  const s = String(v).trim()
  const d = DATE_ONLY.exec(s)
  if (d) return new Date(Number(d[1]), Number(d[2]) - 1, Number(d[3]))
  const m = NAIVE_DT.exec(s)
  let out: Date
  if (m) {
    // keep at most milliseconds (Python sends microseconds), default the offset to Z,
    // and widen a bare "+00" offset to "+00:00"
    const frac = m[3] ? m[3].slice(0, 4) : ''
    let off = m[4] ? m[4].toUpperCase() : 'Z'
    if (/^[+-]\d{2}$/.test(off)) off += ':00'
    else if (/^[+-]\d{4}$/.test(off)) off = `${off.slice(0, 3)}:${off.slice(3)}`
    out = new Date(`${m[1]}T${m[2].length === 5 ? `${m[2]}:00` : m[2]}${frac}${off}`)
  } else {
    out = new Date(s) // e.g. "Sun Apr 05 2026 11:40:24 GMT+0000 (UTC)"
  }
  return Number.isNaN(out.getTime()) ? null : out
}

/** Local date-time for display, or the raw value / "—" when it can't be parsed. */
export function fmtDateTime(v?: string | null, opts?: Intl.DateTimeFormatOptions): string {
  if (!v) return '—'
  const d = parseUtc(v)
  return d ? d.toLocaleString(undefined, opts) : v
}
