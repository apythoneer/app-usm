import { Outlet } from 'react-router-dom'
import Sidebar from './Sidebar'
import Navbar from './Navbar'
import ArrayModalHost from '@/components/arrays/ArrayModal'

export default function Layout() {
  return (
    <div className="flex h-screen overflow-hidden bg-gray-950">
      <Sidebar />
      <div className="flex flex-col flex-1 min-w-0 overflow-hidden">
        <Navbar />
        <main className="flex-1 overflow-y-auto px-7 pt-6 pb-10">
          <Outlet />
        </main>
      </div>
      {/* Array detail dialog, opened from any page or the search box (openArray). */}
      <ArrayModalHost />
    </div>
  )
}
