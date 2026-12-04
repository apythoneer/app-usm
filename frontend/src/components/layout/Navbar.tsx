import { Lock, Unlock, RefreshCw } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { clearAdminToken, requestAdminToken, useAdminUnlocked } from '@/api/adminToken'
import AdminTokenModal from '@/components/common/AdminTokenModal'

export default function Navbar() {
  const qc = useQueryClient()
  const adminUnlocked = useAdminUnlocked()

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
    <header className="h-14 bg-gray-900 border-b border-gray-800 flex items-center justify-between px-6 shrink-0">
      <h1 className="text-sm font-medium text-gray-300">ORBITS · Observability &amp; Reporting for Backup, Infrastructure, Telemetry &amp; Storage</h1>
      <div className="flex items-center gap-2">
        {adminUnlocked ? (
          <div className="flex items-center gap-1.5 text-xs">
            <span className="flex items-center gap-1 px-2 py-1 rounded border bg-green-500/10 text-green-400 border-green-500/20">
              <Unlock size={12} /> Admin unlocked
            </span>
            <button onClick={lock} className="btn-ghost flex items-center gap-1 text-xs" title="Forget the admin token in this browser">
              <Lock size={12} /> Lock
            </button>
          </div>
        ) : (
          <button onClick={unlock} className="btn-ghost flex items-center gap-1 text-xs text-gray-500" title="Enter the admin token to make changes">
            <Lock size={12} /> Unlock admin
          </button>
        )}
        <button onClick={refresh} className="btn-ghost flex items-center gap-2">
          <RefreshCw size={14} />
          Refresh
        </button>
      </div>
      {/* Admin-token dialog: opened by a refused write (api/client.ts) or "Unlock admin". */}
      <AdminTokenModal />
    </header>
  )
}
