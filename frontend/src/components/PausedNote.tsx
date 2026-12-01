import { OctagonPause } from 'lucide-react'
import { cn } from '@/lib/cn'

/**
 * Why a start button is disabled while its agent is paused (the kill switch). Give the button
 * `aria-describedby={id}` so the reason is read with it.
 */
export function PausedNote({ id, reason, className }: { id: string; reason: string | null; className?: string }) {
  if (!reason) return null
  return (
    <p id={id} className={cn('flex items-start gap-1 text-xs text-rose-700', className)}>
      <OctagonPause className="mt-0.5 size-3.5 shrink-0" aria-hidden />
      {reason}
    </p>
  )
}
