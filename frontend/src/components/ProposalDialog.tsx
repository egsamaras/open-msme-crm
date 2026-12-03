import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Link } from 'react-router'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useAgentRun, useRunStream } from '@/api/agents'
import type { AgentRunSummary } from '@/api/proposals'
import { useStartBlocked } from '@/auth'
import { PausedNote } from '@/components/PausedNote'

export const NOTE_MIN = 10
export const NOTE_MAX = 2000

/** What the requester is told once it goes for approval, unless the caller says otherwise. */
export const FOUR_EYES_SENT = 'Sent for approval. Someone other than you must approve it.'

/**
 * Where the request went: drafting, sent for approval, nothing proposed, or failed. The stream says
 * when the run stops, but a dropped connection also ends it, so once it ends the stored run decides;
 * while that run is still going the line keeps saying "Drafting" and the run is polled.
 */
function Progress({ runId, companyId, sentText, onRetry }: { runId: string; companyId: string; sentText: string; onRetry: () => void }) {
  const qc = useQueryClient()
  const { status: streamStatus } = useRunStream(runId)
  const streamDone = streamStatus !== 'RUNNING'
  const run = useAgentRun(streamDone ? runId : null, { pollWhileRunning: true })
  // Before the stored run arrives, trust a status the stream sent, but not 'FAILED': the stream
  // reports that on any error event, which may only be a dropped connection.
  const status = run.data?.status ?? (run.isError || streamStatus !== 'FAILED' ? streamStatus : 'RUNNING')
  const done = status !== 'RUNNING'
  const result = run.data?.result as { skipped?: string } | null | undefined
  const approvalId = run.data?.approval_ids[0]

  useEffect(() => {
    if (done) void qc.invalidateQueries({ queryKey: ['accounts', companyId] })
  }, [done, qc, companyId])

  if (!done) return <p className="text-slate-600">Drafting the rationale for the reviewer…</p>
  if (status === 'FAILED') {
    return (
      <p role="alert" className="text-rose-700">
        The draft failed; try again.{' '}
        <button type="button" onClick={onRetry} className="font-medium underline">Try again</button>
      </p>
    )
  }
  if (status === 'AWAITING_APPROVAL') {
    return (
      <p className="text-emerald-800">
        {sentText}{' '}
        <Link to={approvalId ? `/approvals#approval-${approvalId}` : '/approvals'} className="font-medium underline">
          Open the approval
        </Link>
      </p>
    )
  }
  if (result?.skipped) return <p className="text-amber-900">Nothing was proposed: {result.skipped}.</p>
  return null
}

/**
 * A person asks for a change; a second person approves it. Shared by every proposal action: the
 * caller gives the title, what will happen, any extra fields, and `send`, which starts the run.
 * `sentText` is the line shown once it waits for approval: the default says someone else must
 * approve (four-eyes actions); routine actions the requester may approve pass their own.
 */
export function ProposalDialog({
  title,
  companyId,
  children,
  send,
  onClose,
  sentText = FOUR_EYES_SENT,
}: {
  title: string
  companyId: string
  children?: ReactNode
  send: (note: string) => Promise<AgentRunSummary>
  onClose: () => void
  sentText?: string
}) {
  const titleId = useId()
  const noteId = useId()
  const pausedId = useId()
  const helpId = useId()
  const textRef = useRef<HTMLTextAreaElement>(null)
  const closeRef = useRef<HTMLButtonElement>(null)
  const blocked = useStartBlocked('proposal')
  const [note, setNote] = useState('')
  const start = useMutation({ mutationFn: (text: string) => send(text) })
  const trimmed = note.trim()
  const tooShort = trimmed.length < NOTE_MIN

  useEffect(() => textRef.current?.focus(), [])

  // Sending removes the focused Send button and disables the note; "Try again" removes itself.
  // Keep focus inside the dialog, or Escape (handled on the dialog) stops working: on Close once
  // the run has started, back on the note after a retry or a refused request.
  const sent = !!start.data
  const wasSent = useRef(false)
  useEffect(() => {
    if (sent) closeRef.current?.focus()
    else if (wasSent.current || start.isError) textRef.current?.focus()
    wasSent.current = sent
  }, [sent, start.isError])

  function dismiss() {
    if (!start.isPending) onClose()
  }

  function submit(e: FormEvent) {
    e.preventDefault()
    if (!tooShort && blocked === null) start.mutate(trimmed)
  }

  return (
    <div className="fixed inset-0 z-50 grid place-items-center px-4">
      <div className="absolute inset-0 bg-slate-900/30" onClick={dismiss} aria-hidden />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onKeyDown={(e) => e.key === 'Escape' && dismiss()}
        className="relative max-h-full w-full max-w-md overflow-y-auto rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id={titleId} className="text-lg font-semibold">{title}</h2>
        <form onSubmit={submit} noValidate className="mt-3 space-y-3 text-sm">
          {children}
          <div>
            <label htmlFor={noteId} className="text-xs text-slate-500">Why, in your words (the reviewer reads this)</label>
            <textarea
              id={noteId}
              ref={textRef}
              rows={4}
              value={note}
              maxLength={NOTE_MAX}
              disabled={!!start.data}
              aria-describedby={helpId}
              onChange={(e) => setNote(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5 disabled:bg-slate-50"
            />
            <p id={helpId} className="text-xs text-slate-500">
              At least {NOTE_MIN} characters. The agent drafts a summary of the evidence; it does not decide.
            </p>
          </div>
          <PausedNote id={pausedId} reason={blocked} />
          {start.isError && <p role="alert" className="text-rose-700">{start.error.message}</p>}
          {start.data && <Progress runId={start.data.id} companyId={companyId} sentText={sentText} onRetry={() => start.reset()} />}
          <div className="flex justify-end gap-2 pt-2">
            <button type="button" ref={closeRef} onClick={dismiss} disabled={start.isPending} className="rounded-lg border border-slate-300 px-4 py-2 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60">
              {start.data ? 'Close' : 'Cancel'}
            </button>
            {!start.data && (
              <button
                type="submit"
                disabled={start.isPending || tooShort || blocked !== null}
                aria-describedby={blocked ? pausedId : undefined}
                className="rounded-lg bg-brand-600 px-4 py-2 font-medium text-white hover:bg-brand-700 disabled:opacity-60"
              >
                {start.isPending ? 'Sending…' : 'Send for approval'}
              </button>
            )}
          </div>
        </form>
      </div>
    </div>
  )
}
