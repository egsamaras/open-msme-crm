import { CheckCircle2, CircleAlert, CircleDashed, Plus, Trash2 } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Link } from 'react-router'
import {
  useBookFacility,
  useMarkConditionMet,
  useRecordDecision,
  type CovenantTerm,
  type CreditDecision,
  type DealDetail,
  type DecisionIn,
} from '@/api/queries'
import { useMe } from '@/auth'
import { Badge } from '@/components/ui'
import { covenantKeyText } from '@/lib/covenants'
import { formatDate, formatMoney } from '@/lib/format'

type Outcome = DecisionIn['outcome']

const OUTCOME_LABEL: Record<Outcome, string> = {
  APPROVED: 'Approved',
  APPROVED_WITH_CONDITIONS: 'Approved with conditions',
  DECLINED: 'Declined',
}
const OUTCOME_TONE = { APPROVED: 'good', APPROVED_WITH_CONDITIONS: 'good', DECLINED: 'bad' } as const
const METRICS: CovenantTerm['metric'][] = ['DSCR', 'DEBT_TO_EQUITY', 'DEBT_TO_EBITDA', 'CURRENT_RATIO']
const METRIC_LABEL: Record<CovenantTerm['metric'], string> = {
  DSCR: 'DSCR',
  DEBT_TO_EQUITY: 'Debt to equity',
  DEBT_TO_EBITDA: 'Debt to EBITDA',
  CURRENT_RATIO: 'Current ratio',
}
const OPERATORS: CovenantTerm['operator'][] = ['>=', '>', '<=', '<']
const FREQUENCY_LABEL = { QUARTERLY: 'Quarterly', ANNUAL: 'Annual' } as const
const CREDIT = new Set(['CREDIT_OFFICER', 'ADMIN'])
const CONDITION_ROLES = new Set(['RM', 'CREDIT_OFFICER', 'ADMIN'])

const input = 'w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm'
const button = 'rounded-lg bg-brand-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-50'

type CovenantRow = { metric: CovenantTerm['metric']; operator: CovenantTerm['operator']; threshold: string; frequency: 'QUARTERLY' | 'ANNUAL' }

function DecisionForm({ deal, onSaved }: { deal: DealDetail; onSaved: () => void }) {
  const ids = useId()
  const record = useRecordDecision(deal.id)
  const [outcome, setOutcome] = useState<Outcome>('APPROVED')
  const [amount, setAmount] = useState(deal.requested_amount)
  const [tenor, setTenor] = useState('36')
  const [rate, setRate] = useState('')
  const [conditions, setConditions] = useState('')
  // A renewal starts from the covenants the facility carries now; the officer can change or remove them.
  const [covenants, setCovenants] = useState<CovenantRow[]>(() =>
    (deal.renewed_covenants ?? []).map((c) => ({
      metric: c.metric,
      operator: c.operator,
      threshold: c.threshold,
      frequency: c.frequency ?? 'QUARTERLY',
    })),
  )
  const [note, setNote] = useState('')
  const declined = outcome === 'DECLINED'
  const withConditions = outcome === 'APPROVED_WITH_CONDITIONS'
  // A renewal keeps the drawn amount, so the server refuses a renewed limit below it (409). The form
  // says so up front and marks a lower amount, instead of the officer learning it on submit. Submit
  // stays open: the server holds the live drawn amount, which may have moved since this loaded.
  const drawn = deal.renews_facility_id ? (deal.renewed_utilized_amount ?? null) : null
  const belowDrawn = drawn !== null && amount.trim() !== '' && Number.isFinite(Number(amount)) && Number(amount) < Number(drawn)
  // Removing a covenant takes the focused Remove button with it. Focus goes to the row that took its
  // place, or to "Add covenant" when no row follows, so it stays inside the deal drawer (a modal).
  const metricRefs = useRef<(HTMLSelectElement | null)[]>([])
  const addCovenantRef = useRef<HTMLButtonElement>(null)
  const focusRow = useRef<number | null>(null)
  useEffect(() => {
    const i = focusRow.current
    if (i === null) return
    focusRow.current = null
    const target = i < covenants.length ? metricRefs.current[i] : addCovenantRef.current
    target?.focus()
  }, [covenants])
  const removeRow = (i: number) => {
    focusRow.current = i
    setCovenants((rows) => rows.filter((_, j) => j !== i))
  }

  const setRow = (i: number, change: Partial<CovenantRow>) =>
    setCovenants((rows) => rows.map((r, j) => (j === i ? { ...r, ...change } : r)))

  const submit = (e: FormEvent) => {
    e.preventDefault()
    const body: DecisionIn = declined
      ? { outcome, note }
      : {
          outcome,
          note,
          approved_amount: amount,
          tenor_months: Number(tenor),
          rate_pct: rate,
          conditions: withConditions ? conditions.split('\n').map((c) => c.trim()).filter(Boolean) : [],
          covenants,
        }
    record.mutateAsync(body).then(onSaved, () => {})
  }

  return (
    <form onSubmit={submit} aria-label="Record the credit decision" className="space-y-3">
      <div>
        <label htmlFor={`${ids}-outcome`} className="mb-1 block text-xs text-slate-500">Outcome</label>
        <select id={`${ids}-outcome`} value={outcome} onChange={(e) => setOutcome(e.target.value as Outcome)} className={input}>
          {(Object.keys(OUTCOME_LABEL) as Outcome[]).map((o) => <option key={o} value={o}>{OUTCOME_LABEL[o]}</option>)}
        </select>
      </div>
      {!declined && (
        <>
          <div className="grid grid-cols-3 gap-2">
            <div>
              <label htmlFor={`${ids}-amount`} className="mb-1 block text-xs text-slate-500">Approved amount ({deal.currency})</label>
              <input
                id={`${ids}-amount`}
                inputMode="decimal"
                required
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                aria-invalid={belowDrawn || undefined}
                aria-describedby={drawn !== null ? `${ids}-drawn` : undefined}
                className={input}
              />
            </div>
            <div>
              <label htmlFor={`${ids}-tenor`} className="mb-1 block text-xs text-slate-500">Tenor (months)</label>
              <input id={`${ids}-tenor`} type="number" min={1} max={360} required value={tenor} onChange={(e) => setTenor(e.target.value)} className={input} />
            </div>
            <div>
              <label htmlFor={`${ids}-rate`} className="mb-1 block text-xs text-slate-500">Rate (%)</label>
              <input id={`${ids}-rate`} inputMode="decimal" required value={rate} onChange={(e) => setRate(e.target.value)} className={input} />
            </div>
          </div>
          {drawn !== null && (
            <p id={`${ids}-drawn`} className={`text-xs ${belowDrawn ? 'text-rose-700' : 'text-slate-500'}`}>
              Drawn now: {formatMoney(drawn, deal.currency)}; the renewed limit must be at least this.
            </p>
          )}
          {withConditions && (
            <div>
              <label htmlFor={`${ids}-conditions`} className="mb-1 block text-xs text-slate-500">Conditions precedent (one per line)</label>
              <textarea id={`${ids}-conditions`} rows={3} required value={conditions} onChange={(e) => setConditions(e.target.value)} className={input} />
            </div>
          )}
          <fieldset className="space-y-2">
            <legend className="mb-1 text-xs text-slate-500">Covenants</legend>
            {covenants.map((c, i) => (
              <div key={i} className="flex items-center gap-1.5">
                <select ref={(el) => { metricRefs.current[i] = el }} aria-label={`Covenant ${i + 1} metric`} value={c.metric} onChange={(e) => setRow(i, { metric: e.target.value as CovenantRow['metric'] })} className={input}>
                  {METRICS.map((m) => <option key={m} value={m}>{METRIC_LABEL[m]}</option>)}
                </select>
                <select aria-label={`Covenant ${i + 1} operator`} value={c.operator} onChange={(e) => setRow(i, { operator: e.target.value as CovenantRow['operator'] })} className="rounded-lg border border-slate-300 px-1 py-1.5 text-sm">
                  {OPERATORS.map((o) => <option key={o} value={o}>{o}</option>)}
                </select>
                <input aria-label={`Covenant ${i + 1} threshold`} inputMode="decimal" required value={c.threshold} onChange={(e) => setRow(i, { threshold: e.target.value })} className="w-20 rounded-lg border border-slate-300 px-2 py-1.5 text-sm" />
                <select aria-label={`Covenant ${i + 1} frequency`} value={c.frequency} onChange={(e) => setRow(i, { frequency: e.target.value as CovenantRow['frequency'] })} className={input}>
                  {(['QUARTERLY', 'ANNUAL'] as const).map((f) => <option key={f} value={f}>{FREQUENCY_LABEL[f]}</option>)}
                </select>
                <button type="button" aria-label={`Remove covenant ${i + 1}`} onClick={() => removeRow(i)} className="rounded p-1 text-slate-500 hover:bg-slate-100">
                  <Trash2 className="size-4" aria-hidden />
                </button>
              </div>
            ))}
            <button
              ref={addCovenantRef}
              type="button"
              onClick={() => setCovenants((rows) => [...rows, { metric: 'DSCR', operator: '>=', threshold: '1.25', frequency: 'QUARTERLY' }])}
              className="inline-flex items-center gap-1 text-sm text-brand-700 underline"
            >
              <Plus className="size-4" aria-hidden /> Add covenant
            </button>
          </fieldset>
        </>
      )}
      <div>
        <label htmlFor={`${ids}-note`} className="mb-1 block text-xs text-slate-500">Decision note</label>
        <textarea id={`${ids}-note`} rows={2} required minLength={3} value={note} onChange={(e) => setNote(e.target.value)} className={input} />
      </div>
      <button type="submit" disabled={record.isPending} className={button}>Record decision</button>
      {declined && <p className="text-xs text-slate-500">A decline moves the deal to Lost.</p>}
      {record.isError && <p role="alert" className="text-sm text-rose-700">{record.error.message}</p>}
    </form>
  )
}

function ConditionRow({
  deal,
  condition,
  canMark,
  onSaved,
}: {
  deal: DealDetail
  condition: CreditDecision['conditions'][number]
  canMark: boolean
  onSaved: () => void
}) {
  const id = useId()
  const mark = useMarkConditionMet(deal.id)
  const [note, setNote] = useState('')
  const met = condition.status === 'MET'
  return (
    <li className="space-y-1 px-3 py-2">
      <div className="flex items-start justify-between gap-2">
        <span className="flex items-start gap-2">
          {met ? <CheckCircle2 className="mt-0.5 size-4 shrink-0 text-emerald-600" aria-hidden /> : <CircleDashed className="mt-0.5 size-4 shrink-0 text-amber-600" aria-hidden />}
          {condition.text}
        </span>
        <span className="shrink-0 text-xs text-slate-500">{met ? 'Met' : 'Open'}</span>
      </div>
      {met && (
        <p className="pl-6 text-xs text-slate-500">
          {condition.met_by_name ?? 'Someone'} · {formatDate(condition.met_at)}: {condition.met_note}
        </p>
      )}
      {!met && canMark && (
        <form
          className="flex gap-2 pl-6"
          onSubmit={(e) => {
            e.preventDefault()
            mark.mutateAsync({ conditionId: condition.id, note }).then(onSaved, () => {})
          }}
        >
          <label htmlFor={id} className="sr-only">How it was met: {condition.text}</label>
          <input id={id} required minLength={3} placeholder="How it was met" value={note} onChange={(e) => setNote(e.target.value)} className={input} />
          <button type="submit" disabled={mark.isPending} className={button}>Mark met</button>
        </form>
      )}
      {mark.isError && <p role="alert" className="pl-6 text-sm text-rose-700">{mark.error.message}</p>}
    </li>
  )
}

function Booking({ deal, decision, canBook, onSaved }: { deal: DealDetail; decision: CreditDecision; canBook: boolean; onSaved: () => void }) {
  const id = useId()
  const book = useBookFacility(deal.id)
  const [drawdown, setDrawdown] = useState('0')
  const [confirmDrop, setConfirmDrop] = useState(false)
  const blockers = deal.booking_blockers ?? []
  const renewal = !!deal.renews_facility_id
  const dropped = renewal ? deal.covenants_dropped_on_booking ?? [] : []
  if (decision.facility_id) {
    return (
      <p className="rounded-lg bg-emerald-50 px-3 py-2 text-emerald-900">
        {renewal ? 'Facility renewed.' : 'Facility booked.'}{' '}
        <Link to={`/accounts/${deal.company_id}?tab=facilities`} className="underline">Open the account's facilities</Link>
      </p>
    )
  }
  if (decision.outcome === 'DECLINED' || deal.stage !== 'APPROVAL') return null
  return (
    <div className="space-y-2" aria-label="Booking" role="group">
      {blockers.length > 0 ? (
        <ul className="space-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-amber-900">
          {blockers.map((b) => (
            <li key={b} className="flex items-start gap-2">
              <CircleAlert className="mt-0.5 size-4 shrink-0 text-amber-600" aria-hidden />
              {b}
            </li>
          ))}
        </ul>
      ) : (
        <p className="text-slate-600">
          {renewal
            ? 'Ready to book. This is a renewal: booking updates the existing facility with the decided limit, rate, tenor and covenants (the drawn amount stays) and moves the deal to Disbursed.'
            : 'Ready to book. Booking creates the facility with the decided terms and moves the deal to Disbursed.'}
        </p>
      )}
      {dropped.length > 0 && (
        <div className="space-y-1 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-amber-900" role="group" aria-label="Covenants removed or re-termed on booking">
          <p>The decision leaves out covenants the facility carries now, or keeps them on another test frequency. Booking the renewal removes or re-terms them (a re-termed covenant is tested afresh from today, so its earlier tests, an open breach included, stop counting):</p>
          <ul className="list-disc pl-5">
            {dropped.map((k) => <li key={k}>{covenantKeyText(k)}</li>)}
          </ul>
          {canBook && (
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={confirmDrop} onChange={(e) => setConfirmDrop(e.target.checked)} />
              Remove or re-term these covenants when booking
            </label>
          )}
        </div>
      )}
      {canBook && (
        <form
          className="flex items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault()
            book.mutateAsync({ initialDrawdown: renewal ? '0' : drawdown, dropCovenants: dropped }).then(onSaved, () => {})
          }}
        >
          {!renewal && (
            <div className="flex-1">
              <label htmlFor={id} className="mb-1 block text-xs text-slate-500">First drawdown ({deal.currency})</label>
              <input id={id} inputMode="decimal" value={drawdown} onChange={(e) => setDrawdown(e.target.value)} className={input} />
            </div>
          )}
          <button type="submit" disabled={blockers.length > 0 || (dropped.length > 0 && !confirmDrop) || book.isPending} className={button}>
            {renewal ? 'Book the renewal' : 'Book facility'}
          </button>
        </form>
      )}
      {book.isError && <p role="alert" className="text-sm text-rose-700">{book.error.message}</p>}
    </div>
  )
}

/**
 * The credit decision on a deal in Approval: a credit officer records it (a person's decision,
 * never an agent's), the conditions precedent are met one by one, and the facility is booked.
 */
export function CreditDecisionPanel({ deal }: { deal: DealDetail }) {
  const role = useMe().data?.role ?? ''
  const headingRef = useRef<HTMLHeadingElement>(null)
  const sectionRef = useRef<HTMLElement>(null)
  const decision = deal.decision
  // Recording, marking a condition met and booking each replace the control that was used. Focus
  // moves to the heading so it stays in the deal drawer (a modal) instead of falling to the page
  // body, unless the user has already moved it somewhere else.
  const onSaved = () => {
    const active = document.activeElement
    if (!active || active === document.body || sectionRef.current?.contains(active)) headingRef.current?.focus()
  }
  if (!decision && deal.stage !== 'APPROVAL') return null

  return (
    <section ref={sectionRef} aria-label="Credit decision" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <h3 ref={headingRef} tabIndex={-1} className="font-semibold">Credit decision</h3>
        {decision && <Badge tone={OUTCOME_TONE[decision.outcome]}>{OUTCOME_LABEL[decision.outcome]}</Badge>}
      </div>
      {!decision ? (
        (deal.decision_blockers ?? []).length === 0 ? (
          <DecisionForm deal={deal} onSaved={onSaved} />
        ) : CREDIT.has(role) ? (
          // A credit-role viewer is held back by separation of duties (they own, opened or drafted the
          // deal's memo). Say which rule, so the missing form doesn't read as broken or still loading.
          <div className="space-y-1 text-slate-600">
            <ul aria-label="Why you can't record this decision" className="list-disc pl-5">
              {(deal.decision_blockers ?? []).map((b) => <li key={b}>{b.replace(/[ .]+$/, '')}.</li>)}
            </ul>
            <p>Another credit officer records it.</p>
          </div>
        ) : (
          <p className="text-slate-600">Waiting for a credit officer to record the decision.</p>
        )
      ) : (
        <>
          <p className="text-xs text-slate-500">
            Decided by {decision.decided_by_name ?? 'a credit officer'} on {formatDate(decision.decided_at)}.
          </p>
          {decision.outcome !== 'DECLINED' && (
            <dl className="grid grid-cols-3 gap-3">
              <div>
                <dt className="text-xs text-slate-500">Approved</dt>
                <dd className="font-medium tabular-nums">{decision.approved_amount ? formatMoney(decision.approved_amount, deal.currency) : '—'}</dd>
              </div>
              <div>
                <dt className="text-xs text-slate-500">Tenor</dt>
                <dd className="tabular-nums">{decision.tenor_months} months</dd>
              </div>
              <div>
                <dt className="text-xs text-slate-500">Rate</dt>
                <dd className="tabular-nums">{decision.rate_pct}%</dd>
              </div>
            </dl>
          )}
          <p className="whitespace-pre-line text-slate-700">{decision.note}</p>
          {decision.covenants.length > 0 && (
            <div>
              <h4 className="mb-1 text-xs text-slate-500">Covenants</h4>
              <ul className="space-y-0.5">
                {decision.covenants.map((c, i) => (
                  <li key={i}>
                    {METRIC_LABEL[c.metric]} {c.operator} {c.threshold} · {FREQUENCY_LABEL[c.frequency ?? 'QUARTERLY']}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {decision.conditions.length > 0 && (
            <div>
              <h4 className="mb-1 text-xs text-slate-500">Conditions precedent</h4>
              <ul aria-label="Conditions precedent" className="divide-y divide-slate-100 rounded-lg border border-slate-200">
                {decision.conditions.map((c) => (
                  <ConditionRow
                    key={c.id}
                    deal={deal}
                    condition={c}
                    canMark={CONDITION_ROLES.has(role) && deal.stage === 'APPROVAL' && !decision.facility_id}
                    onSaved={onSaved}
                  />
                ))}
              </ul>
            </div>
          )}
          <Booking deal={deal} decision={decision} canBook={CREDIT.has(role)} onSaved={onSaved} />
        </>
      )}
    </section>
  )
}
