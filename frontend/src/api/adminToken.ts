/**
 * Admin token for write actions (backend: app/core/auth.py, docs/admin-token.md).
 *
 * - The token lives in localStorage, and only after GET /auth/check accepted it.
 * - client.ts attaches it to non-GET requests and, when a write is refused by the
 *   admin guard (401, or 503 "admin token not configured"), asks for it through
 *   AdminTokenModal and retries the request once.
 * - Reads, chat and chat feedback never need it, so browsing never prompts.
 *
 * Deliberately independent of client.ts (plain axios) to avoid an import cycle.
 */
import axios from 'axios'
import { useSyncExternalStore } from 'react'

const STORAGE_KEY = 'orbits.adminToken'
export const ADMIN_TOKEN_HEADER = 'X-ORBITS-Admin-Token'

// ── stored token ─────────────────────────────────────────────────────────────

// Fallback when localStorage is unavailable (disabled / private mode): the token
// then lasts until the page is reloaded.
let memoryToken: string | null = null

/** The stored admin token, or null. Never throws. */
export function getAdminToken(): string | null {
  try {
    return window.localStorage.getItem(STORAGE_KEY) || memoryToken
  } catch {
    return memoryToken
  }
}

function writeToken(token: string | null) {
  try {
    if (token) window.localStorage.setItem(STORAGE_KEY, token)
    else window.localStorage.removeItem(STORAGE_KEY)
    memoryToken = null
  } catch {
    memoryToken = token
  }
  emit()
}

export function clearAdminToken() {
  writeToken(null)
}

// ── checking a token ─────────────────────────────────────────────────────────

export type CheckResult = 'ok' | 'invalid' | 'unconfigured' | 'error'

/** GET /api/v1/auth/check — no side effects on the server. */
export async function checkAdminToken(token: string): Promise<CheckResult> {
  try {
    await axios.get('/api/v1/auth/check', {
      headers: { [ADMIN_TOKEN_HEADER]: token },
      timeout: 15_000,
    })
    return 'ok'
  } catch (e) {
    const status = (e as { response?: { status?: number } })?.response?.status
    if (status === 401) return 'invalid'
    if (status === 503) return 'unconfigured'
    return 'error'
  }
}

/** Validate, then store. Returns the check result. */
export async function unlockAdmin(token: string): Promise<CheckResult> {
  const t = token.trim()
  if (!t) return 'invalid'
  const result = await checkAdminToken(t)
  if (result === 'ok') writeToken(t)
  return result
}

// ── prompt (one at a time; concurrent writes share it) ───────────────────────

export type PromptReason = 'required' | 'invalid' | 'unconfigured' | 'manual'

let pending: { promise: Promise<boolean>; resolve: (ok: boolean) => void } | null = null
let promptReason: PromptReason | null = null

/** Open the admin-token dialog. Resolves true once a valid token is stored. */
export function requestAdminToken(reason: PromptReason): Promise<boolean> {
  if (pending) return pending.promise
  let resolve!: (ok: boolean) => void
  const promise = new Promise<boolean>((r) => { resolve = r })
  pending = { promise, resolve }
  promptReason = reason
  emit()
  return promise
}

/** Called by AdminTokenModal when it closes. */
export function settleAdminPrompt(ok: boolean) {
  const p = pending
  pending = null
  promptReason = null
  emit()
  p?.resolve(ok)
}

// ── React bindings ───────────────────────────────────────────────────────────

const listeners = new Set<() => void>()
function emit() {
  listeners.forEach((l) => l())
}
function subscribe(l: () => void) {
  listeners.add(l)
  const onStorage = (e: StorageEvent) => { if (e.key === STORAGE_KEY) l() }
  window.addEventListener('storage', onStorage) // other tabs lock/unlock
  return () => {
    listeners.delete(l)
    window.removeEventListener('storage', onStorage)
  }
}

/** True while an admin token is stored in this browser. */
export function useAdminUnlocked(): boolean {
  return useSyncExternalStore(subscribe, () => !!getAdminToken())
}

/** The reason the dialog is open, or null when it is closed. */
export function useAdminPrompt(): PromptReason | null {
  return useSyncExternalStore(subscribe, () => promptReason)
}
