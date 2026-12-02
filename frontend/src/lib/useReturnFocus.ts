import { useEffect, useRef, type RefObject } from 'react'

/**
 * When a dialog closes, focus goes back to the button that opened it. If that button is gone then,
 * or goes once the data refreshes (a request went for approval and the button became a "waiting
 * for approval" line), focus moves to a stable fallback (a heading or region with tabIndex -1)
 * rather than falling to the page body.
 */
export function useReturnFocus(fallback: RefObject<HTMLElement | null>, data: unknown) {
  const pending = useRef<HTMLElement | null>(null)
  useEffect(() => {
    const t = pending.current
    if (!t) return
    pending.current = null
    const active = document.activeElement
    if (!t.isConnected && (active === null || active === document.body)) fallback.current?.focus()
  }, [data, fallback])
  return (trigger: HTMLElement | null) => {
    if (trigger?.isConnected) {
      trigger.focus()
      pending.current = trigger
    } else {
      fallback.current?.focus()
    }
  }
}
