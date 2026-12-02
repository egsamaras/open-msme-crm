import { Eye } from 'lucide-react'
import { useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { useMe } from '@/auth'
import { proposeWatchlist, proposeWatchlistExit, type WatchLevel } from '@/api/proposals'
import type { AccountDetail } from '@/api/queries'
import { useRecordWatchlistReview } from '@/api/renewals'
import { ProposalDialog } from '@/components/ProposalDialog'
import { Badge } from '@/components/ui'
import { formatDate } from '@/lib/format'
import { canAskWatchlist, canRecordWatchReview, isoInDays, PLAN_TEMPLATE, WATCH_LABEL, WATCH_TONE } from '@/lib/watchlist'
import { useReturnFocus } from '@/lib/useReturnFocus'

/** The watch level badge for headers and lists; nothing for a standard account. */
export function WatchBadge({ status }: { status: AccountDetail['watch_status'] | undefined }) {
  if (!status || status === 'STANDARD') return null
  return <Badge tone={WATCH_TONE[status]}>{WATCH_LABEL[status]}</Badge>
}

/** One line on the watch entry: level, since, next review, plan. Shared by the account and the briefing. */
export function WatchSummary({ account }: { account: Pick<AccountDetail, 'watch_status' | 'watch_since' | 'watch_review_date' | 'watch_plan'> }) {
  if (account.watch_status === 'STANDARD') return null
  return (
    <>
      <p className="font-medium">
        On the watchlist: {WATCH_LABEL[account.watch_status]}
        {account.watch_since ? ` since ${formatDate(account.watch_since)}` : ''}.
        {account.watch_review_date ? ` Next review ${formatDate(account.watch_review_date)}.` : ''}
      </p>
      {account.watch_plan && <p className="mt-0.5">Plan: {account.watch_plan}</p>}
    </>
  )
}

/** Ask for the account to go on the watchlist, or to change level. */
function PlaceDialog({ account, onClose }: { account: AccountDetail; onClose: () => void }) {
  const levelId = useId()
  const planId = useId()
  const dateId = useId()
  const min = isoInDays(1)
  const max = isoInDays(366)
  const [level, setLevel] = useState<WatchLevel>(account.watch_status === 'WATCH' ? 'REMEDIAL' : 'WATCH')
  const [plan, setPlan] = useState(account.watch_plan ?? PLAN_TEMPLATE)
  const [review, setReview] = useState(isoInDays(30))
  const valid = review >= min && review <= max && plan.trim().length >= 3
  return (
    <ProposalDialog
      title={account.watch_status === 'STANDARD' ? 'Ask to place on the watchlist' : 'Ask to change the watch level'}
      companyId={account.id}
      send={(note) => {
        if (!valid) return Promise.reject(new Error(`Give an action plan and a review date from ${formatDate(min)} to ${formatDate(max)}.`))
        return proposeWatchlist(account.id, { level, action_plan: plan.trim(), review_date: review, note })
      }}
      onClose={onClose}
    >
      <p className="text-slate-600">
        {account.trading_name ?? account.legal_name}, now {WATCH_LABEL[account.watch_status]}. A credit officer other than you approves; an RM review task falls due on the review date.
      </p>
      <div>
        <label htmlFor={levelId} className="text-xs text-slate-500">Level</label>
        <select
          id={levelId}
          value={level}
          onChange={(e) => setLevel(e.target.value as WatchLevel)}
          className="mt-1 block rounded-lg border border-slate-300 px-2 py-1.5"
        >
          {(['WATCH', 'REMEDIAL'] as const).filter((l) => l !== account.watch_status).map((l) => (
            <option key={l} value={l}>{WATCH_LABEL[l]}</option>
          ))}
        </select>
      </div>
      <div>
        <label htmlFor={planId} className="text-xs text-slate-500">Action plan</label>
        <textarea
          id={planId}
          rows={2}
          value={plan}
          maxLength={2000}
          onChange={(e) => setPlan(e.target.value)}
          className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5"
        />
      </div>
      <div>
        <label htmlFor={dateId} className="text-xs text-slate-500">Next review</label>
        <input
          id={dateId}
          type="date"
          value={review}
          min={min}
          max={max}
          required
          aria-invalid={!valid}
          onChange={(e) => setReview(e.target.value)}
          className="mt-1 block rounded-lg border border-slate-300 px-2 py-1.5"
        />
      </div>
    </ProposalDialog>
  )
}

/** Record a watchlist review held: the next review date, the plan going forward, what it found. */
function ReviewForm({ account, onDone }: { account: AccountDetail; onDone: () => void }) {
  const ids = useId()
  const record = useRecordWatchlistReview()
  const min = isoInDays(1)
  const max = isoInDays(366)
  const [review, setReview] = useState(isoInDays(30))
  const [plan, setPlan] = useState(account.watch_plan ?? '')
  const [note, setNote] = useState('')
  // The Record review button that opened this form is gone with the open, so focus moves here.
  const firstRef = useRef<HTMLInputElement>(null)
  useEffect(() => firstRef.current?.focus(), [])
  return (
    <form
      aria-label="Record a watchlist review"
      className="mt-2 space-y-2 rounded-lg border border-slate-200 bg-white p-3 text-slate-800"
      onSubmit={(e) => {
        e.preventDefault()
        const reworded = plan.trim() !== (account.watch_plan ?? '').trim() && plan.trim().length > 0
        record.mutate(
          { companyId: account.id, body: { review_date: review, note: note.trim(), ...(reworded ? { action_plan: plan.trim() } : {}) } },
          { onSuccess: onDone },
        )
      }}
    >
      <div>
        <label htmlFor={`${ids}-date`} className="text-xs text-slate-500">Next review</label>
        <input
          ref={firstRef}
          id={`${ids}-date`}
          type="date"
          value={review}
          min={min}
          max={max}
          required
          onChange={(e) => setReview(e.target.value)}
          className="mt-1 block rounded-lg border border-slate-300 px-2 py-1.5"
        />
      </div>
      <div>
        <label htmlFor={`${ids}-plan`} className="text-xs text-slate-500">Action plan</label>
        <textarea
          id={`${ids}-plan`}
          rows={2}
          maxLength={2000}
          value={plan}
          onChange={(e) => setPlan(e.target.value)}
          className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5"
        />
      </div>
      <div>
        <label htmlFor={`${ids}-note`} className="text-xs text-slate-500">What the review found</label>
        <textarea
          id={`${ids}-note`}
          rows={2}
          required
          minLength={10}
          maxLength={2000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
          className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5"
        />
      </div>
      <p className="text-xs text-slate-500">The level stays {WATCH_LABEL[account.watch_status]}; changing it goes through an approval.</p>
      <div className="flex gap-2">
        <button
          type="submit"
          disabled={record.isPending}
          className="rounded-lg bg-brand-600 px-3 py-1.5 font-medium text-white hover:bg-brand-700 disabled:opacity-50"
        >
          Save review
        </button>
        <button type="button" onClick={onDone} className="rounded-lg border border-slate-300 px-3 py-1.5 font-medium hover:bg-slate-50">
          Cancel
        </button>
      </div>
      {record.isError && <p role="alert" className="text-sm text-rose-700">{record.error.message}</p>}
    </form>
  )
}

/**
 * Credit watch on the account overview: the level, plan and next review, a request waiting for
 * approval, and (for the account's RM, credit and admin) buttons to ask for a change. Taking an
 * account off is refused while a high alert or an unwaived covenant breach is open.
 */
export function WatchlistPanel({ account }: { account: AccountDetail }) {
  const me = useMe().data
  const [dialog, setDialog] = useState<'place' | 'exit' | null>(null)
  const [reviewing, setReviewing] = useState(false)
  const reviewRef = useRef<HTMLButtonElement>(null)
  const placeRef = useRef<HTMLButtonElement>(null)
  const exitRef = useRef<HTMLButtonElement>(null)
  const sectionRef = useRef<HTMLElement>(null)
  const returnFocus = useReturnFocus(sectionRef, account)
  const blockersId = useId()
  const listed = account.watch_status !== 'STANDARD'
  const canAsk = canAskWatchlist(me?.role, me?.id, account)
  const canReview = listed && canRecordWatchReview(me?.role)
  const waiting = account.open_proposals?.find((p) => p.action === 'PLACE_ON_WATCHLIST' || p.action === 'REMOVE_FROM_WATCHLIST')
  const blockers = account.watch_exit_blockers ?? []
  if (!listed && !canAsk && !waiting) return null
  const close = () => {
    const ref = dialog === 'exit' ? exitRef : placeRef
    setDialog(null)
    returnFocus(ref.current)
  }
  const tone = account.watch_status === 'REMEDIAL'
    ? 'border-rose-200 bg-rose-50 text-rose-900'
    : listed ? 'border-amber-200 bg-amber-50 text-amber-900' : 'border-slate-200 bg-white text-slate-700'
  return (
    <section ref={sectionRef} tabIndex={-1} aria-label="Credit watch" className={`rounded-lg border px-4 py-3 text-sm focus:outline-none lg:col-span-2 ${tone}`}>
      {listed ? <WatchSummary account={account} /> : <p><span className="font-medium">Credit watch:</span> Standard.</p>}
      {waiting ? (
        <p className="mt-2">
          A watchlist request is waiting for approval.{' '}
          <Link to={waiting.approval_id ? `/approvals#approval-${waiting.approval_id}` : '/approvals'} className="font-medium underline">
            Approvals
          </Link>
        </p>
      ) : (
        canAsk && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            {account.watch_status !== 'REMEDIAL' && (
              <button
                ref={placeRef}
                type="button"
                onClick={() => setDialog('place')}
                className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-800 hover:bg-slate-50"
              >
                <Eye className="size-4" aria-hidden /> {listed ? 'Ask to move to Remedial' : 'Ask to place on the watchlist'}
              </button>
            )}
            {listed && (
              <button
                ref={exitRef}
                type="button"
                onClick={() => setDialog('exit')}
                disabled={blockers.length > 0}
                aria-describedby={blockers.length > 0 ? blockersId : undefined}
                className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-800 hover:bg-slate-50 disabled:opacity-60"
              >
                Ask to take off the watchlist
              </button>
            )}
          </div>
        )
      )}
      {canReview && !reviewing && (
        <div className="mt-2">
          <button
            ref={reviewRef}
            type="button"
            onClick={() => setReviewing(true)}
            className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-800 hover:bg-slate-50"
          >
            Record review
          </button>
        </div>
      )}
      {canReview && reviewing && (
        <ReviewForm
          account={account}
          onDone={() => {
            setReviewing(false)
            setTimeout(() => reviewRef.current?.focus(), 0)
          }}
        />
      )}
      {listed && blockers.length > 0 && !waiting && canAsk && (
        <p id={blockersId} className="mt-1 text-xs">Can't come off yet: {blockers.join('; ')}.</p>
      )}
      {dialog === 'place' && <PlaceDialog account={account} onClose={close} />}
      {dialog === 'exit' && (
        <ProposalDialog
          title="Ask to take off the watchlist"
          companyId={account.id}
          send={(note) => proposeWatchlistExit(account.id, note)}
          onClose={close}
        >
          <p className="text-slate-600">
            {account.trading_name ?? account.legal_name} goes back to Standard and the plan and review date are cleared. A credit officer other than you approves.
          </p>
        </ProposalDialog>
      )}
    </section>
  )
}
