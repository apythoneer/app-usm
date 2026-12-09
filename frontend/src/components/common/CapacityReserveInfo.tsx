import { Info } from 'lucide-react'
import { reserveTooltip, useCapacityPolicy } from '@/utils/capacity'

/** Small "i" next to effective-usable figures explaining the capacity reserve. */
export default function CapacityReserveInfo({ size = 12, className = '' }: { size?: number; className?: string }) {
  const { capacity_reserve_pct } = useCapacityPolicy()
  const text = reserveTooltip(capacity_reserve_pct)
  return (
    <span title={text} aria-label={text} className={`inline-flex align-middle text-gray-500 hover:text-gray-300 cursor-help ${className}`}>
      <Info size={size} />
    </span>
  )
}
