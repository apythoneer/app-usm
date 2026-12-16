import { apiClient } from './client'

/** One month-end value. TiB, scaled per array to ORBITS's own numbers. */
export interface LongHistoryPoint {
  month: string                 // YYYY-MM-01
  usable_tb: number
  used_tb: number
  effective_usable_tb: number
  /** Fleet: arrays with a value this month. */
  arrays?: number
  /** Fleet: arrays carried forward over a gap in the source feed; array: true/false. */
  filled: number | boolean
  /** Fleet: arrays whose used was capped at usable; array: true/false. */
  capped: number | boolean
  /** Array view: the day the month's value comes from (null when filled). */
  day?: string | null
}

export interface LongHistoryYear {
  year: number
  from_month: string
  to_month: string
  used_start_tb: number
  used_end_tb: number
  usable_end_tb: number
  /** Like for like: arrays with a value at both ends of the year. */
  growth_tb: number
  growth_pct: number | null
  /** Arrays that first appear in the source data during the year. */
  joined_tb: number
  joined_arrays: number
  partial: boolean
}

export interface LongHistoryArray {
  array_name: string
  vendor: string
  first_month: string | null
  k_usable: number
  k_used: number
}

export interface LongHistoryExcluded {
  array_name: string
  vendor: string
  reason: string
}

export interface LongHistoryResponse {
  generated_at: string
  source: string
  first_month: string | null
  capacity_reserve_pct: number
  rules: {
    calibration_days: number
    min_overlap_days: number
    max_ratio_cv: number
    max_factor_spread: number
    max_overfull: number
    max_fill_months: number
  }
  scope: 'fleet' | 'array'
  points: LongHistoryPoint[]
  yearly: LongHistoryYear[]
  // fleet
  arrays?: LongHistoryArray[]
  excluded?: LongHistoryExcluded[]
  // array
  array_name?: string
  vendor?: string
  available?: boolean
  reason?: string
  k_usable?: number
  k_used?: number
  overlap_days?: number
}

export const longHistoryApi = {
  // The first call after a deploy computes ~6 years of daily pool data (~10 s);
  // the server caches the result for 12 hours.
  get: (array?: string) =>
    apiClient
      .get<LongHistoryResponse>('/analytics/long-history', {
        params: array ? { array } : {},
        timeout: 90_000,
      })
      .then((r) => r.data),
}
