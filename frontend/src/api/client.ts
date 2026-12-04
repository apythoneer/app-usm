import axios, { AxiosError, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { ADMIN_TOKEN_HEADER, clearAdminToken, getAdminToken, requestAdminToken } from './adminToken'

export const apiClient = axios.create({
  baseURL: '/api/v1',
  headers: { 'Content-Type': 'application/json' },
  timeout: 30_000,
})

type RetryableConfig = InternalAxiosRequestConfig & { _adminRetried?: boolean }

const READ_METHODS = new Set(['get', 'head', 'options'])
const isWrite = (method?: string) => !READ_METHODS.has((method || 'get').toLowerCase())

// Writes that are end-user actions and never need the admin token (the backend
// leaves them open too) — they must never open the admin prompt.
const NEVER_PROMPT = [/^\/?chat\/?$/, /^\/?chat\/stream\/?$/, /^\/?chat\/feedback\/?$/, /^\/?auth\//]
const neverPrompt = (url?: string) => NEVER_PROMPT.some((re) => re.test((url || '').split('?')[0]))

/** 'required' | 'invalid' | 'unconfigured' when the admin guard refused the request. */
function adminRefusal(res?: AxiosResponse): string | null {
  if (!res || (res.status !== 401 && res.status !== 503)) return null
  return (res.headers?.['x-orbits-auth'] as string | undefined) || null
}

// Attach the admin token (if this browser has one) to every non-GET request.
apiClient.interceptors.request.use((config) => {
  if (isWrite(config.method)) {
    const token = getAdminToken()
    if (token) config.headers.set(ADMIN_TOKEN_HEADER, token)
  }
  return config
})

// A write refused by the admin guard: ask for the token once, then retry once.
apiClient.interceptors.response.use(
  (res) => res,
  async (err: AxiosError) => {
    const config = err.config as RetryableConfig | undefined
    const refusal = adminRefusal(err.response)
    if (refusal && config && isWrite(config.method) && !config._adminRetried && !neverPrompt(config.url)) {
      if (refusal === 'invalid') clearAdminToken() // stale or rotated token
      const unlocked = await requestAdminToken(
        refusal === 'unconfigured' ? 'unconfigured' : refusal === 'invalid' ? 'invalid' : 'required',
      )
      if (unlocked) {
        config._adminRetried = true
        return apiClient(config) // the request interceptor adds the new token
      }
    }
    return Promise.reject(err)
  },
)

/**
 * A human-readable message for a failed request. Every write call site shows
 * this instead of failing silently.
 */
export function apiErrorMessage(e: unknown, fallback = 'Request failed'): string {
  const err = e as AxiosError<{ detail?: unknown }> | undefined
  const res = err?.response
  switch (adminRefusal(res)) {
    case 'unconfigured':
      return 'Writes are disabled: no admin token is configured on the server. Ask an operator to set ADMIN_TOKEN.'
    case 'required':
      return 'Admin token required. Unlock admin (top bar) to make changes.'
    case 'invalid':
      return 'Admin token rejected. Unlock admin again with the current token.'
  }
  const detail = res?.data?.detail
  if (typeof detail === 'string' && detail) return detail
  if (Array.isArray(detail) && detail.length) {
    return detail.map((d) => (d && typeof d === 'object' && 'msg' in d ? String(d.msg) : String(d))).join('; ')
  }
  if (res) return `${fallback} (HTTP ${res.status})`
  return err?.message || fallback
}
