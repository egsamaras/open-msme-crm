import { RotateCcw } from 'lucide-react'
import { useEffect, useId, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { useResetDemo } from '@/auth'

/** Development only: wipe runs, approvals and the audit trail, re-seed, and start again at home. */
export function ResetDemoButton() {
  const [open, setOpen] = useState(false)
  const navigate = useNavigate()
  const reset = useResetDemo(async () => {
    setOpen(false)
    await navigate('/')
  })
  const titleId = useId()
  const descId = useId()
  const cancelRef = useRef<HTMLButtonElement>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)

  function wipe() {
    // The button stays focusable while sending: disabling it would drop focus out of the dialog and
    // Escape would stop working. So a second press is ignored here instead.
    if (!reset.isPending) reset.mutate()
  }

  function close() {
    if (reset.isPending) return
    setOpen(false)
    reset.reset()
    triggerRef.current?.focus()
  }

  useEffect(() => {
    if (open) cancelRef.current?.focus()
  }, [open])

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2 py-1.5 text-xs text-slate-600 hover:bg-slate-50"
      >
        <RotateCcw className="size-3.5" aria-hidden /> Reset demo data
      </button>
      {open && (
        <div className="fixed inset-0 z-50 grid place-items-center px-4">
          <div className="absolute inset-0 bg-slate-900/30" onClick={close} aria-hidden />
          <div
            role="dialog"
            aria-modal="true"
            aria-labelledby={titleId}
            aria-describedby={descId}
            onKeyDown={(e) => e.key === 'Escape' && close()}
            className="relative w-full max-w-md rounded-xl bg-white p-6 shadow-xl"
          >
            <h2 id={titleId} className="text-lg font-semibold">Reset demo data?</h2>
            <div id={descId} className="mt-2 space-y-2 text-sm text-slate-600">
              <p>
                This wipes every agent run, approval, simulated email and the whole audit trail, then seeds the demo
                again, so accounts, tasks and documents go back to how they started. You stay signed in as the same
                persona.
              </p>
              <p>It can't be undone. Development only.</p>
            </div>
            {reset.isError && (
              <p role="alert" className="mt-3 text-sm text-rose-700">{reset.error.message}</p>
            )}
            <div className="mt-5 flex justify-end gap-2">
              <button
                ref={cancelRef}
                type="button"
                onClick={close}
                disabled={reset.isPending}
                className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
              >
                Cancel
              </button>
              <button
                type="button"
                onClick={wipe}
                aria-disabled={reset.isPending}
                className="rounded-lg bg-rose-600 px-4 py-2 text-sm font-medium text-white hover:bg-rose-700 aria-disabled:opacity-60"
              >
                {reset.isPending ? 'Resetting…' : 'Wipe and re-seed'}
              </button>
            </div>
          </div>
        </div>
      )}
    </>
  )
}
