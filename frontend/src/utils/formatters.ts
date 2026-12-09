import { capacityBarClass } from './capacity'

// ── Capacity units ──────────────────────────────────────────────────────────
// Every capacity the API returns is BINARY: `*_bytes` are bytes and every `*_tb`
// field is TiB (bytes / 2^40). So all sizes render with base 1024 and IEC labels
// (KiB, MiB, GiB, TiB, PiB) — never "TB"/"PB", which mean base 1000 and made the
// same fleet read 43.95 PB on one page and 42.92 PiB on another.

const UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB', 'ZiB']
export const TIB_BYTES = 1024 ** 4

/** Bytes -> "1.5 TiB". null/undefined/NaN -> "—"; sub-byte values clamp to B;
 *  negatives keep their sign. PiB and up get 2 decimals by default. */
export function formatBytes(bytes?: number | null, decimals?: number): string {
  if (bytes == null || !Number.isFinite(bytes)) return '—'
  if (bytes === 0) return '0 B'
  const sign = bytes < 0 ? '-' : ''
  const abs = Math.abs(bytes)
  const i = Math.max(0, Math.min(Math.floor(Math.log(abs) / Math.log(1024)), UNITS.length - 1))
  const d = decimals ?? (i >= 5 ? 2 : i === 0 ? (abs < 1 ? 1 : 0) : 1)
  return `${sign}${(abs / 1024 ** i).toFixed(d)} ${UNITS[i]}`
}

/** A value already in TiB (any `*_tb` API field) -> adaptive binary units, so
 *  fleet totals read "43.03 PiB" and a small volume reads "3.2 GiB", not "0.0 TB". */
export function formatTB(tib?: number | null, decimals?: number): string {
  if (tib == null || !Number.isFinite(tib)) return '—'
  return formatBytes(tib * TIB_BYTES, decimals)
}

/** Signed TiB change: "+1.2 TiB" / "−340.5 GiB" / "0 B". */
export function formatTBSigned(tib?: number | null, decimals?: number): string {
  if (tib == null || !Number.isFinite(tib)) return '—'
  if (tib === 0) return '0 B'
  return `${tib > 0 ? '+' : '−'}${formatTB(Math.abs(tib), decimals)}`
}

/** Compact chart-axis tick for TiB values: "0", "512 TiB", "43.9 PiB". */
export function formatTBTick(tib: number): string {
  if (!Number.isFinite(tib) || tib === 0) return '0'
  return formatTB(tib, Math.abs(tib) >= 1024 ? 1 : 0)
}

export function formatIOPS(iops?: number | null): string {
  if (iops == null) return '—'
  if (iops >= 1_000_000) return `${(iops / 1_000_000).toFixed(1)}M`
  if (iops >= 1_000) return `${(iops / 1_000).toFixed(1)}K`
  return iops.toFixed(0)
}

export function formatLatency(us?: number | null): string {
  if (us == null) return '—'
  if (us >= 1_000) return `${(us / 1_000).toFixed(1)} ms`
  return `${us.toFixed(0)} µs`
}

export function formatPct(pct?: number | null): string {
  if (pct == null) return '—'
  return `${pct.toFixed(1)}%`
}

export function formatReduction(ratio?: number | null): string {
  if (ratio == null) return '—'
  return `${ratio.toFixed(2)}:1`
}

export function severityColor(severity?: string): string {
  switch (severity?.toLowerCase()) {
    case 'critical': return 'text-red-400'
    case 'warning':  return 'text-yellow-400'
    case 'info':     return 'text-blue-400'
    default:         return 'text-gray-400'
  }
}

export function severityBg(severity?: string): string {
  switch (severity?.toLowerCase()) {
    case 'critical': return 'bg-red-500/10 text-red-400 border-red-500/20'
    case 'warning':  return 'bg-yellow-500/10 text-yellow-400 border-yellow-500/20'
    case 'info':     return 'bg-blue-500/10 text-blue-400 border-blue-500/20'
    default:         return 'bg-gray-500/10 text-gray-400 border-gray-500/20'
  }
}

/** Utilisation bar fill — thresholds live in utils/capacity.ts (one definition).
 *  Pass the EFFECTIVE utilisation (used / effective usable). */
export function usedPctColor(pct?: number | null): string {
  return capacityBarClass(pct)
}

/** Display name of a vendor key ("netapp" -> "NetApp"); unknown keys pass through. */
const VENDOR_NAMES: Record<string, string> = {
  pure: 'Pure', netapp: 'NetApp', hpe: 'HPE', dell: 'Dell', hitachi: 'Hitachi',
  oracle: 'Oracle', nimble: 'Nimble', commvault: 'Commvault', veeam: 'Veeam',
  storagegrid: 'StorageGRID',
}
export function vendorName(v: string): string {
  return VENDOR_NAMES[v.toLowerCase()] ?? v
}
