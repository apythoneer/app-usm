import { useEffect, useRef, useState } from 'react'
import { KeyRound, X } from 'lucide-react'
import { settleAdminPrompt, unlockAdmin, useAdminPrompt, type CheckResult } from '@/api/adminToken'

const INTRO: Record<string, string> = {
  required: 'This change needs the admin token.',
  invalid: 'The saved admin token was rejected (it may have been rotated). Enter the current one.',
  unconfigured:
    'The server reports that no admin token is configured, so changes are disabled. An operator must set ADMIN_TOKEN first.',
  manual: 'Unlock admin actions in this browser.',
}

const RESULT: Record<Exclude<CheckResult, 'ok'>, string> = {
  invalid: 'That token is not valid.',
  unconfigured: 'No admin token is configured on the server. Ask an operator to set ADMIN_TOKEN.',
  error: 'Could not reach the server to check the token. Try again.',
}

/**
 * Asks for the admin token when a write is refused (opened by client.ts) or when
 * the user clicks "Unlock admin". Stores the token only after /auth/check accepts it.
 * Mounted once, in the Navbar.
 */
export default function AdminTokenModal() {
  const reason = useAdminPrompt()
  const [token, setToken] = useState('')
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (reason) {
      setToken('')
      setError(null)
      setTimeout(() => inputRef.current?.focus(), 30)
    }
  }, [reason])

  if (!reason) return null

  const close = () => settleAdminPrompt(false)

  async function submit(e: React.FormEvent) {
    e.preventDefault()
    if (!token.trim() || checking) return
    setChecking(true)
    setError(null)
    const result = await unlockAdmin(token)
    setChecking(false)
    if (result === 'ok') settleAdminPrompt(true)
    else setError(RESULT[result])
  }

  return (
    <div
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/60 backdrop-blur-sm"
      onClick={close}
      onKeyDown={(e) => { if (e.key === 'Escape') close() }}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="admin-token-title"
        className="bg-gray-900 border border-gray-700 rounded-xl w-full max-w-sm mx-4 shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center justify-between p-4 border-b border-gray-700">
          <h3 id="admin-token-title" className="text-white font-semibold flex items-center gap-2">
            <KeyRound size={15} className="text-brand-400" /> Admin token
          </h3>
          <button onClick={close} className="text-gray-400 hover:text-white p-1" aria-label="Close"><X size={16} /></button>
        </div>
        <form onSubmit={submit} className="p-4 space-y-3">
          <p className={`text-xs ${reason === 'unconfigured' ? 'text-amber-400' : 'text-gray-400'}`}>{INTRO[reason]}</p>
          <input
            ref={inputRef}
            type="password"
            autoComplete="off"
            spellCheck={false}
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="Admin token"
            className="w-full bg-gray-800 border border-gray-700 text-sm text-gray-200 rounded-lg px-3 py-2 font-mono focus:outline-none focus:border-brand-500"
          />
          {error && <p className="text-xs text-red-400">{error}</p>}
          <p className="text-[10px] text-gray-600">
            Kept in this browser only (until you Lock). Reading dashboards never needs it.
          </p>
          <div className="flex gap-2 pt-1">
            <button
              type="submit"
              disabled={checking || !token.trim()}
              className="px-4 py-1.5 text-sm bg-brand-600 hover:bg-brand-700 text-white rounded-lg disabled:opacity-50"
            >
              {checking ? 'Checking…' : 'Unlock'}
            </button>
            <button type="button" onClick={close} className="px-4 py-1.5 text-sm text-gray-400 hover:text-white">
              Cancel
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
