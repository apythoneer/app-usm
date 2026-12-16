import { useLocation } from 'react-router-dom'
import { Lock, Unlock, RefreshCw, ChevronRight } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { clearAdminToken, requestAdminToken, useAdminUnlocked } from '@/api/adminToken'
import AdminTokenModal from '@/components/common/AdminTokenModal'
import { PAGES } from './nav'

/** Slim top bar: where you are on the left, refresh and admin lock on the right. */
export default function Navbar() {
  const qc = useQueryClient()
  const adminUnlocked = useAdminUnlocked()
  const { pathname } = useLocation()
  const page = PAGES.find((p) => pathname === p.to || pathname.startsWith(`${p.to}/`))

  const refresh = () => {
    qc.invalidateQueries()
    toast.success('Data refreshed')
  }

  const lock = () => {
    clearAdminToken()
    toast.success('Admin locked')
  }

  const unlock = async () => {
    if (await requestAdminToken('manual')) toast.success('Admin unlocked')
  }

  return (
    <header className="h-12 border-b border-[#1f242d] flex items-center justify-between px-7 shrink-0">
      <nav aria-label="Breadcrumb" className="flex items-center gap-1.5 text-[13px] text-gray-500 min-w-0">
        <span>ORBITS</span>
        {page && (
          <>
            <ChevronRight size={13} aria-hidden />
            <span>{page.group}</span>
            <ChevronRight size={13} aria-hidden />
            <span className="text-gray-200 truncate" aria-current="page">{page.label}</span>
          </>
        )}
      </nav>
      <div className="flex items-center gap-2">
        {adminUnlocked ? (
          <>
            <span className="flex items-center gap-1.5 text-xs px-2 py-1 rounded-md border bg-green-500/10 text-green-400 border-green-500/20">
              <Unlock size={12} aria-hidden /> Admin unlocked
            </span>
            <button onClick={lock} className="btn-icon w-8 h-8" title="Lock admin (forget the token in this browser)" aria-label="Lock admin">
              <Lock size={14} />
            </button>
          </>
        ) : (
          <button onClick={unlock} className="btn-icon w-8 h-8" title="Unlock admin to make changes" aria-label="Unlock admin">
            <Lock size={14} />
          </button>
        )}
        <button onClick={refresh} className="btn-icon w-8 h-8" title="Refresh all data" aria-label="Refresh all data">
          <RefreshCw size={14} />
        </button>
      </div>
      {/* Admin-token dialog: opened by a refused write (api/client.ts) or "Unlock admin". */}
      <AdminTokenModal />
    </header>
  )
}
