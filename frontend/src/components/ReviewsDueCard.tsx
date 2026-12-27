import { CalendarClock } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent, type MouseEvent } from 'react'
import { Link } from 'react-router'
import { useQueryClient } from '@tanstack/react-query'
import {
  proposeRenewalTask,
  proposeReviewTask,
  useRecordCreditReview,
  useStartRenewalDeal,
  type ReviewDue,
} from '@/api/renewals'
import { NOTE_MAX, NOTE_MIN, ProposalDialog } from '@/components/ProposalDialog'
import { Badge, Card } from '@/components/ui'
import { formatDate, formatMoney } from '@/lib/format'
import { dueLine, whenText } from '@/lib/renewals'
import { useReturnFocus } from '@/lib/useReturnFocus'

const button =
  'rounded-lg border border-slate-300 bg-white px-2.5 py-1 text-xs font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-60'

function ReviewDialog({ item, onClose }: { item: ReviewDue; onClose: () => void }) {
  const titleId = useId()
  const noteId = useId()
  const textRef = useRef<HTMLTextAreaElement>(null)
  const record = useRecordCreditReview()
  const [note, setNote] = useState('')
  const trimmed = note.trim()
  useEffect(() => textRef.current?.focus(), [])
  function submit(e: FormEvent) {
    e.preventDefault()
    // The button stays focusable while sending: disabling it would drop focus out of the dialog and
    // Escape would stop working. So a second press is ignored here instead.
    if (record.isPending) return
    if (trimmed.length >= NOTE_MIN) record.mutate({ companyId: item.company_id, note: trimmed }, { onSuccess: onClose })
  }
  const dismiss = () => !record.isPending && onClose()
  return (
    <div className="fixed inset-0 z-50 grid place-items-center px-4">
      <div className="absolute inset-0 bg-slate-900/30" onClick={dismiss} aria-hidden />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onKeyDown={(e) => e.key === 'Escape' && dismiss()}
        className="relative w-full max-w-md rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id={titleId} className="text-lg font-semibold">Record the annual credit review</h2>
        <form onSubmit={submit} noValidate className="mt-3 space-y-3 text-sm">
          <p className="text-slate-600">
            {item.company_name}: the next review moves a year on. This records your review; it does not change any facility.
          </p>
          <div>
            <label htmlFor={noteId} className="text-xs text-slate-500">What the review covered</label>
            <textarea
              id={noteId}
              ref={textRef}
              rows={4}
              value={note}
              maxLength={NOTE_MAX}
              onChange={(e) => setNote(e.target.value)}
              className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5"
            />
            <p className="text-xs text-slate-500">At least {NOTE_MIN} characters.</p>
          </div>
          {record.isError && <p role="alert" className="text-rose-700">{record.error.message}</p>}
          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={dismiss} className="rounded-lg border border-slate-300 px-4 py-2 font-medium text-slate-700 hover:bg-slate-50">
              Cancel
            </button>
            <button
              type="submit"
              disabled={trimmed.length < NOTE_MIN}
              aria-disabled={record.isPending || undefined}
              className="rounded-lg bg-brand-600 px-4 py-2 font-medium text-white hover:bg-brand-700 disabled:opacity-60 aria-disabled:opacity-60"
            >
              {record.isPending ? 'Saving…' : 'Record review'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}

/** A task for the RM is routine: the account's RM or an admin approves it, the requester included. */
export const TASK_SENT = "Sent for approval. The account's RM or an admin approves it."

function Row({ item, showCompany, onReturnFocus }: { item: ReviewDue; showCompany: boolean; onReturnFocus: (trigger: HTMLElement | null) => void }) {
  const qc = useQueryClient()
  const startDeal = useStartRenewalDeal()
  const [dialog, setDialog] = useState<'task' | 'review' | null>(null)
  const trigger = useRef<HTMLElement | null>(null)
  const overdue = item.days_left < 0
  const open = (kind: 'task' | 'review') => (e: MouseEvent<HTMLButtonElement>) => {
    trigger.current = e.currentTarget
    setDialog(kind)
  }
  const close = () => {
    setDialog(null)
    onReturnFocus(trigger.current)
    void qc.invalidateQueries({ queryKey: ['renewals'] })
    void qc.invalidateQueries({ queryKey: ['accounts', item.company_id] })
  }
  const dealId = item.open_renewal_deal_id ?? startDeal.data?.id
  // Starting the deal swaps the button for a link to it: focus follows to the link rather than
  // falling to the page body with the button.
  const dealLink = useRef<HTMLAnchorElement>(null)
  const focusDealLink = useRef(false)
  useEffect(() => {
    if (!dealId || !focusDealLink.current) return
    focusDealLink.current = false
    dealLink.current?.focus()
  }, [dealId])
  const start = (facilityId: string) => {
    focusDealLink.current = true
    startDeal.mutate(facilityId, { onError: () => { focusDealLink.current = false } })
  }
  return (
    <li className="py-2.5">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <p className="font-medium">
            {showCompany ? (
              <Link to={`/accounts/${item.company_id}`} className="hover:underline">{dueLine(item, true)}</Link>
            ) : (
              dueLine(item, false)
            )}
          </p>
          <p className="text-xs text-slate-500">
            {item.kind === 'MATURITY' && item.sanctioned_limit ? `Limit ${formatMoney(item.sanctioned_limit, item.currency)} · ` : ''}
            {whenText(item.days_left)}
          </p>
        </div>
        <Badge tone={overdue ? 'bad' : item.days_left <= 30 ? 'warn' : 'neutral'}>
          {item.kind === 'MATURITY' ? 'Renewal' : 'Annual review'}
        </Badge>
      </div>
      <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs">
        {item.proposal_state === 'WAITING' && (
          <span>
            Task waiting for approval.{' '}
            <Link to={item.approval_id ? `/approvals#approval-${item.approval_id}` : '/approvals'} className="font-medium underline">
              Approvals
            </Link>
          </span>
        )}
        {item.proposal_state === 'PROPOSED' && <span className="text-slate-600">Task asked for on {formatDate(item.proposed_on)}.</span>}
        {dealId && (
          <Link ref={dealLink} to={`/deals?deal=${dealId}`} className="font-medium text-brand-700 underline">Renewal deal open</Link>
        )}
        {item.can_propose_task && (
          <button type="button" className={button} onClick={open('task')}>Propose task</button>
        )}
        {item.can_start_renewal_deal && !dealId && item.facility_id && (
          <button type="button" className={button} disabled={startDeal.isPending} onClick={() => start(item.facility_id!)}>
            Start renewal deal
          </button>
        )}
        {item.can_record_review && (
          <button type="button" className={button} onClick={open('review')}>Record annual review</button>
        )}
      </div>
      {startDeal.isError && <p role="alert" className="mt-1 text-xs text-rose-700">{startDeal.error.message}</p>}
      {dialog === 'task' && (
        <ProposalDialog
          title={item.kind === 'MATURITY' ? 'Propose a renewal pack task' : 'Propose an annual review task'}
          companyId={item.company_id}
          send={(note) => (item.kind === 'MATURITY' && item.facility_id ? proposeRenewalTask(item.facility_id, note) : proposeReviewTask(item.company_id, note))}
          onClose={close}
          sentText={TASK_SENT}
        >
          <p className="text-slate-600">
            {dueLine(item, true)}. A task for the account's RM, due two weeks before, goes for approval. Nothing renews by itself.
          </p>
        </ProposalDialog>
      )}
      {dialog === 'review' && <ReviewDialog item={item} onClose={close} />}
    </li>
  )
}

/**
 * Reviews and renewals due: facilities maturing soon and annual credit reviews coming up or
 * overdue. People ask for a preparation task, open a renewal deal or record the review; nothing
 * renews by itself.
 */
export function ReviewsDueCard({ items, showCompany = true, className }: { items: ReviewDue[]; showCompany?: boolean; className?: string }) {
  const headingId = useId()
  const headingRef = useRef<HTMLHeadingElement>(null)
  const returning = useReturnFocus(headingRef, items)
  return (
    <Card className={`p-5 ${className ?? ''}`}>
      <section aria-labelledby={headingId}>
        <h2 id={headingId} ref={headingRef} tabIndex={-1} className="mb-1 flex items-center gap-2 text-sm font-semibold">
          <CalendarClock className="size-4 text-slate-500" aria-hidden /> Reviews and renewals due
        </h2>
        {items.length === 0 ? (
          <p className="text-sm text-slate-500">Nothing due in the next few weeks.</p>
        ) : (
          <ul className="divide-y divide-slate-100 text-sm">
            {items.map((i) => <Row key={i.subject_key} item={i} showCompany={showCompany} onReturnFocus={returning} />)}
          </ul>
        )}
      </section>
    </Card>
  )
}
