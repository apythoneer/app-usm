import { useSyncExternalStore } from 'react'
import type { DrilldownTab } from './ArrayModal'

/** Which array's detail dialog is open, app-wide: any page (or the sidebar search) can
 *  call openArray(); Layout renders the one dialog (ArrayModalHost). */
type Open = { name: string; tab: DrilldownTab } | null

let current: Open = null
const listeners = new Set<() => void>()
const emit = () => listeners.forEach((l) => l())

export function openArray(name: string, tab: DrilldownTab = 'overview') {
  current = { name, tab }
  emit()
}

export function closeArray() {
  current = null
  emit()
}

export function useOpenArray(): Open {
  return useSyncExternalStore(
    (l) => { listeners.add(l); return () => { listeners.delete(l) } },
    () => current,
  )
}
