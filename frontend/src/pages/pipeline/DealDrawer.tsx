import { CheckCircle2, CircleAlert, CircleDashed, X } from 'lucide-react'
import { useEffect, useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { useDeal, useUpdateDeal, type DealDetail, type DealStage } from '@/api/queries'
import { CamPanel } from '@/components/CamPanel'
import { CreditDecisionPanel } from '@/components/CreditDecisionPanel'
import { Badge, ErrorState, Loading } from '@/components/ui'
import { DOC_LABEL, formatDate, formatMoney, PRODUCT_LABEL, STAGE_LABEL } from '@/lib/format'

const STATE_ICON = {
  VERIFIED: <CheckCircle2 className="size-4 text-emerald-600" aria-hidden />,
  PENDING: <CircleDashed className="size-4 text-amber-600" aria-hidden />,
  MISSING: <CircleAlert className="size-4 text-rose-600" aria-hidden />,
  EXPIRED: <CircleAlert className="size-4 text-rose-600" aria-hidden />,
  REJECTED: <CircleAlert className="size-4 text-rose-600" aria-hidden />,
} as const

const NEWER_UPLOAD = {
  PENDING: 'Renewal uploaded, waiting for its check',
  REJECTED: 'A newer upload was rejected',
} as const

function StageMover({ deal }: { deal: DealDetail }) {
  const id = useId()
  const update = useUpdateDeal(deal.id)
  const [target, setTarget] = useState<DealStage | ''>('')
  if (deal.allowed_stages.length === 0) {
    return <p className="text-sm text-slate-500">You can't move this deal from {STAGE_LABEL[deal.stage]}.</p>
  }
  return (
    <div className="space-y-2">
      <div className="flex gap-2">
        <label htmlFor={id} className="sr-only">Move to stage</label>
        <select id={id} value={target} onChange={(e) => setTarget(e.target.value as DealStage)} className="flex-1 rounded-lg border border-slate-300 px-2 py-1.5 text-sm">
          <option value="">Move to…</option>
          {deal.allowed_stages.map((s) => <option key={s} value={s}>{STAGE_LABEL[s]}</option>)}
        </select>
        <button
          type="button"
          disabled={!target || update.isPending}
          onClick={() => target && update.mutate({ stage: target }, { onSuccess: () => setTarget('') })}
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-50"
        >
          Move
        </button>
      </div>
      {update.isError && <p role="alert" className="text-sm text-rose-700">{update.error.message}</p>}
    </div>
  )
}

/**
 * The owner screening gate: while an owner at or above the UBO threshold is pending or a hit, a
 * credit memo can't be approved; once the deal is in Approval (memo approved), it blocks booking.
 */
function ScreeningGate({ blockers, stage }: { blockers: string[]; stage: DealStage }) {
  if (stage === 'DISBURSED' || stage === 'LOST') return null
  const booking = stage === 'APPROVAL'
  return (
    <section aria-label="Owner screening">
      <div className="mb-2 flex items-center justify-between">
        <h3 className="font-semibold">Owner screening</h3>
        {blockers.length ? <Badge tone="bad">{booking ? 'Blocks booking' : 'Blocks approval'}</Badge> : <Badge tone="good">Clear</Badge>}
      </div>
      {blockers.length > 0 ? (
        <ul className="space-y-1 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-rose-900">
          {blockers.map((b) => (
            <li key={b} className="flex items-start gap-2">
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-rose-600" aria-hidden />
              {b}
            </li>
          ))}
          <li className="pl-6 text-xs">
            {booking
              ? "The facility can't be booked until compliance resolves it."
              : 'A credit memo can be drafted, but not approved, until compliance resolves it.'}
          </li>
        </ul>
      ) : (
        <p className="text-slate-600">No owner at or above the UBO threshold is pending or a hit on sanctions or PEP screening.</p>
      )}
    </section>
  )
}

export function DealDrawer({ dealId, onClose }: { dealId: string; onClose: () => void }) {
  const deal = useDeal(dealId)
  const titleId = useId()
  const closeRef = useRef<HTMLButtonElement>(null)

  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="fixed inset-0 z-40 flex justify-end">
      <div className="absolute inset-0 bg-slate-900/30" onClick={onClose} aria-hidden />
      <aside role="dialog" aria-modal="true" aria-labelledby={titleId} className="relative flex h-full w-full max-w-md flex-col overflow-y-auto bg-white shadow-xl">
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 p-5">
          <div>
            <h2 id={titleId} className="text-lg font-semibold">{deal.data?.company_name ?? 'Deal'}</h2>
            {deal.data && (
              <p className="text-sm text-slate-500">
                {PRODUCT_LABEL[deal.data.product]}
                {deal.data.renews_facility_id && ' · renewal of an existing facility'}
              </p>
            )}
          </div>
          <button ref={closeRef} type="button" onClick={onClose} aria-label="Close" className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100">
            <X className="size-5" aria-hidden />
          </button>
        </div>
        {deal.isPending ? (
          <Loading />
        ) : deal.isError ? (
          <ErrorState error={deal.error} onRetry={() => void deal.refetch()} />
        ) : (
          <div className="space-y-6 p-5 text-sm">
            <dl className="grid grid-cols-2 gap-4">
              <div>
                <dt className="text-xs text-slate-500">Requested</dt>
                <dd className="text-base font-semibold tabular-nums">{formatMoney(deal.data.requested_amount, deal.data.currency)}</dd>
              </div>
              <div>
                <dt className="text-xs text-slate-500">Stage</dt>
                <dd><Badge tone="info">{STAGE_LABEL[deal.data.stage]}</Badge></dd>
              </div>
              <div>
                <dt className="text-xs text-slate-500">Probability</dt>
                <dd className="tabular-nums">{deal.data.probability_pct}%</dd>
              </div>
              <div>
                <dt className="text-xs text-slate-500">Expected close</dt>
                <dd>{formatDate(deal.data.expected_close)}</dd>
              </div>
              <div className="col-span-2">
                <dt className="text-xs text-slate-500">Owner</dt>
                <dd>{deal.data.owner_name ?? '—'}</dd>
              </div>
            </dl>

            <section>
              <h3 className="mb-2 font-semibold">Move stage</h3>
              <StageMover deal={deal.data} />
              {deal.data.stage === 'CREDIT_UNDERWRITING' && (
                <p className="mt-2 text-xs text-slate-500">Approval is reached by submitting a credit memo for four-eyes review, not by hand.</p>
              )}
              {deal.data.stage === 'APPROVAL' && (
                <p className="mt-2 text-xs text-slate-500">A credit officer records the decision below. Disbursed is reached only by booking the facility.</p>
              )}
            </section>

            <section>
              <div className="mb-2 flex items-center justify-between">
                <h3 className="font-semibold">Document checklist</h3>
                {deal.data.checklist_complete ? <Badge tone="good">Complete</Badge> : <Badge tone="warn">Incomplete</Badge>}
              </div>
              <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                {deal.data.checklist.map((c) => (
                  <li key={c.doc_type} className="px-3 py-2">
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex items-center gap-2">
                        {STATE_ICON[c.state]}
                        {DOC_LABEL[c.doc_type]}
                      </span>
                      <span className="text-xs text-slate-500">
                        {c.state.charAt(0) + c.state.slice(1).toLowerCase()}
                        {c.expiry_date && ` · exp. ${formatDate(c.expiry_date)}`}
                      </span>
                    </div>
                    {/* The row shows the document in force; a later upload that hasn't replaced it is noted here. */}
                    {c.newer_upload && (
                      <p className="mt-0.5 pl-6 text-xs text-slate-500">{NEWER_UPLOAD[c.newer_upload.state]}</p>
                    )}
                  </li>
                ))}
              </ul>
            </section>

            <ScreeningGate blockers={deal.data.blockers ?? []} stage={deal.data.stage} />

            <CreditDecisionPanel deal={deal.data} />

            <CamPanel deal={deal.data} />

            <Link to={`/accounts/${deal.data.company_id}`} className="inline-block text-brand-700 underline" onClick={onClose}>
              Open account
            </Link>
          </div>
        )}
      </aside>
    </div>
  )
}
