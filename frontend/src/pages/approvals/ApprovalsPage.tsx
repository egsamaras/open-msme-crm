import { Bot, Eye, Mail, ShieldAlert, ShieldCheck, UserRoundCheck, Users } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { Link, useLocation, useNavigate } from 'react-router'
import { useApprovals, useResolveApproval, type Approval, type FieldEdit } from '@/api/agents'

type GuardWarning = NonNullable<Approval['guard_warnings']>[number]
import { useApprovalPaused, useSwitchPersona } from '@/auth'
import { CamRatios } from '@/components/CamView'
import { gradeTone, type Cam, type CamSection } from '@/lib/cam'
import { InspectionDrawer } from '@/components/InspectionDrawer'
import { PausedNote } from '@/components/PausedNote'
import { ACTION_LABEL, RUN_TONE, shortHash } from '@/lib/agents'
import { Tabs } from '@/components/Tabs'
import { Badge, Card, EmptyState, ErrorState, Loading, PageHeader } from '@/components/ui'
import { countOf, formatDate, ROLE_LABEL, titleCase } from '@/lib/format'

type Payload = Record<string, unknown>

const STATUS_TONE = { PENDING: 'warn', APPROVED: 'good', EDITED_AND_APPROVED: 'good', REJECTED: 'bad' } as const

/** Editable fields per action type. Anything not listed is shown read-only. */
const EDITABLE: Record<string, { key: string; label: string; type: 'text' | 'date' | 'textarea' }[]> = {
  CREATE_TASK: [
    { key: 'title', label: 'Task', type: 'text' },
    { key: 'due_date', label: 'Due date', type: 'date' },
  ],
  SEND_EMAIL: [
    { key: 'to_address', label: 'To', type: 'text' },
    { key: 'subject', label: 'Subject', type: 'text' },
    { key: 'body', label: 'Message', type: 'textarea' },
  ],
  ESCALATE_EWS: [
    { key: 'summary', label: 'Note to the credit officer', type: 'textarea' },
    { key: 'rm_task_title', label: 'Call task for the relationship manager', type: 'text' },
  ],
  FLAG_KYB: [{ key: 'reason', label: 'Reason for flagging', type: 'textarea' }],
}

function PayloadEditor({ fields, value, onChange, disabled }: {
  fields: (typeof EDITABLE)[string]
  value: Payload
  onChange: (v: Payload) => void
  disabled: boolean
}) {
  const base = useId()
  return (
    <div className="space-y-3">
      {fields.map((f) => {
        const id = `${base}-${f.key}`
        const common = {
          id,
          disabled,
          value: String(value[f.key] ?? ''),
          className: 'mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm disabled:bg-slate-50 disabled:text-slate-600',
        }
        return (
          <div key={f.key}>
            <label htmlFor={id} className="text-xs text-slate-500">{f.label}</label>
            {f.type === 'textarea' ? (
              <textarea {...common} rows={6} onChange={(e) => onChange({ ...value, [f.key]: e.target.value })} />
            ) : (
              <input {...common} type={f.type} onChange={(e) => onChange({ ...value, [f.key]: e.target.value || null })} />
            )}
          </div>
        )
      })}
    </div>
  )
}

type Owner = { full_name: string; ownership_pct: string }

function Discrepancies({ items }: { items: { kind: string; detail: string }[] }) {
  return (
    <div className="rounded-lg bg-rose-50 px-3 py-2 text-sm text-rose-900">
      <p className="text-xs font-medium uppercase tracking-wide">What the check found (deterministic, locked)</p>
      <ul className="mt-1 list-disc pl-5">{items.map((d) => <li key={d.detail}>{d.detail}</li>)}</ul>
    </div>
  )
}

/** Proposed ownership register, from the declaration. Percentages are editable. */
function OwnersEditor({ value, onChange, disabled }: { value: Payload; onChange: (v: Payload) => void; disabled: boolean }) {
  const base = useId()
  const owners = value.owners as Owner[]
  const total = owners.reduce((n, o) => n + Number(o.ownership_pct || 0), 0)
  return (
    <table className="w-full text-sm">
      <caption className="pb-1 text-left text-xs text-slate-500">Register after approval</caption>
      <tbody className="divide-y divide-slate-100">
        {owners.map((o, i) => (
          <tr key={o.full_name}>
            <th scope="row" className="py-1 text-left font-normal">
              <label htmlFor={`${base}-${i}`}>{o.full_name}</label>
            </th>
            <td className="py-1 text-right">
              <input
                id={`${base}-${i}`}
                disabled={disabled}
                inputMode="decimal"
                value={o.ownership_pct}
                onChange={(e) => onChange({ ...value, owners: owners.map((x, j) => (j === i ? { ...x, ownership_pct: e.target.value } : x)) })}
                className="w-20 rounded border border-slate-300 px-2 py-0.5 text-right tabular-nums disabled:bg-slate-50"
              />
              <span className="ml-1">%</span>
            </td>
          </tr>
        ))}
        <tr>
          <th scope="row" className="py-1 text-left text-xs text-slate-500">Total</th>
          <td className={`py-1 text-right text-xs tabular-nums ${total > 100 ? 'text-rose-700' : 'text-slate-500'}`}>{total.toFixed(2)}%</td>
        </tr>
      </tbody>
    </table>
  )
}

/** Credit memo review: prose and grade are editable; computed ratios are locked. */
function CamEditor({ value, onChange, disabled }: { value: Payload; onChange: (v: Payload) => void; disabled: boolean }) {
  const base = useId()
  const cam = value as unknown as Cam
  const setSection = (i: number, body: string) =>
    onChange({ ...value, sections: cam.sections.map((s: CamSection, j: number) => (j === i ? { ...s, body } : s)) })
  return (
    <div className="space-y-3">
      <CamRatios cam={cam} />
      <div className="flex items-center gap-3">
        <label htmlFor={`${base}-grade`} className="text-xs text-slate-500">Indicative risk grade (1 strongest, 10 weakest)</label>
        <select
          id={`${base}-grade`}
          disabled={disabled}
          value={cam.risk_grade}
          onChange={(e) => onChange({ ...value, risk_grade: Number(e.target.value) })}
          className="rounded-lg border border-slate-300 px-2 py-1 text-sm disabled:bg-slate-50"
        >
          {Array.from({ length: 10 }, (_, i) => i + 1).map((g) => <option key={g} value={g}>{g}</option>)}
        </select>
        <Badge tone={gradeTone(cam.risk_grade)}>Grade {cam.risk_grade}</Badge>
      </div>
      {cam.sections.map((s, i) => (
        <div key={s.key}>
          <label htmlFor={`${base}-${s.key}`} className="text-xs font-medium text-slate-600">{s.title}</label>
          <textarea
            id={`${base}-${s.key}`}
            disabled={disabled}
            rows={4}
            value={s.body}
            onChange={(e) => setSection(i, e.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm disabled:bg-slate-50 disabled:text-slate-600"
          />
        </div>
      ))}
    </div>
  )
}

const shown = (value: unknown) =>
  value === null || value === undefined ? '(empty)' : typeof value === 'string' ? value : JSON.stringify(value)

/** Proposed vs approved, field by field. The server computes the diff (locked fields excluded). */
function ReviewerChanges({ edits }: { edits: FieldEdit[] }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="rounded-lg border border-amber-200 bg-amber-50/50 px-3 py-2 text-sm">
      <h3 id={id} className="text-xs font-medium uppercase tracking-wide text-amber-800">What the reviewer changed</h3>
      <ul className="mt-1.5 space-y-2">
        {edits.map((e) => (
          <li key={e.path} aria-label={`Changed ${e.path}`}>
            <code className="text-xs font-semibold">{e.path}</code>
            <div className="mt-1 grid gap-1 sm:grid-cols-2">
              <p className="max-h-32 overflow-auto whitespace-pre-wrap rounded bg-rose-50 px-2 py-1 text-rose-900">
                <span className="sr-only">Proposed: </span>
                <del className="no-underline">{shown(e.before)}</del>
              </p>
              <p className="max-h-32 overflow-auto whitespace-pre-wrap rounded bg-emerald-50 px-2 py-1 text-emerald-900">
                <span className="sr-only">Approved: </span>
                <ins className="no-underline">{shown(e.after)}</ins>
              </p>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}

/** "Drafted by mock · ews_review.draft v3 · a1b2c3d": the model and prompt behind the proposal. */
function fingerprintLine(fp: NonNullable<Approval['model_fingerprint']>): string {
  const model = fp.model && fp.model !== fp.provider ? `${fp.provider} (${fp.model})` : fp.provider
  const prompt = fp.prompt_id ? [`${fp.prompt_id} v${fp.prompt_version ?? '?'}`, shortHash(fp.prompt_hash)] : []
  return ['Drafted by ' + model, ...prompt].filter(Boolean).join(' · ')
}

/** Non-blocking output guard findings: the reviewer reads these before approving. */
function GuardWarnings({ warnings }: { warnings: GuardWarning[] }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-sm text-amber-950">
      <h3 id={id} className="flex items-center gap-1.5 text-xs font-medium uppercase tracking-wide text-amber-800">
        <ShieldAlert className="size-3.5" aria-hidden /> Guard warnings ({warnings.length})
      </h3>
      <ul className="mt-1 list-disc space-y-0.5 pl-5">
        {warnings.map((w, i) => (
          <li key={`${w.guard}-${w.field}-${i}`}>
            <code className="text-xs font-semibold">{w.field}</code>: {w.reason} <span className="text-xs text-amber-800">({w.guard})</span>
          </li>
        ))}
      </ul>
    </section>
  )
}

const heading = (item: Approval) => ACTION_LABEL[item.action_type] ?? titleCase(item.action_type)

/** Where an approved email's simulated copy is shown: the account's Interactions tab. */
function outboxLink(item: Approval): string | null {
  if (!item.outbox_message_id || !item.company_id) return null
  return `/accounts/${item.company_id}?tab=interactions#outbox-${item.outbox_message_id}`
}

/** What a decision did, as one sentence (the server words it; no LLM). */
function Outcome({ item }: { item: Approval }) {
  const link = outboxLink(item)
  const sentence = item.outcome ?? (item.status === 'REJECTED' ? 'Rejected: nothing was changed' : `${titleCase(item.status)}; nothing applied yet`)
  return (
    <>
      {sentence}.
      {link && (
        <>
          {' '}
          <Link to={link} className="inline-flex items-center gap-1 font-medium text-brand-700 hover:underline">
            <Mail className="size-3.5" aria-hidden /> View simulated email
          </Link>
        </>
      )}
    </>
  )
}

/** Development only: become the suggested reviewer and come back to this card. */
function ReviewAsButton({ item }: { item: Approval }) {
  const reviewer = item.suggested_reviewer!
  const navigate = useNavigate()
  const switchPersona = useSwitchPersona()
  return (
    <div className="flex flex-wrap items-center gap-2">
      <button
        type="button"
        disabled={switchPersona.isPending}
        onClick={() => {
          // The pages rebuild for the new persona from the address bar, so park this card's id there.
          void navigate(`/approvals#approval-${item.id}`, { replace: true })
          switchPersona.mutate(reviewer.id)
        }}
        className="inline-flex items-center gap-1.5 rounded-lg border border-brand-600 px-3 py-1.5 text-sm font-medium text-brand-700 hover:bg-brand-50 disabled:opacity-60"
      >
        <UserRoundCheck className="size-4" aria-hidden />
        Review as {reviewer.full_name} ({ROLE_LABEL[reviewer.role]})
      </button>
      {switchPersona.isPending && <span role="status" className="text-xs text-slate-500">Switching…</span>}
      {switchPersona.isError && <p role="alert" className="text-sm text-rose-700">{switchPersona.error.message}</p>}
    </div>
  )
}

function ApprovalCard({ item, onInspect, onResolved }: { item: Approval; onInspect: () => void; onResolved: (item: Approval) => void }) {
  const resolve = useResolveApproval(item.id, onResolved)
  const paused = useApprovalPaused(item.run.agent_name)
  const pausedId = useId()
  const ackId = useId()
  const current = (item.edited_payload ?? item.proposed_payload) as Payload
  const [draft, setDraft] = useState<Payload>(current)
  const [note, setNote] = useState('')
  const [rejecting, setRejecting] = useState(false)
  const [acknowledged, setAcknowledged] = useState(false)
  const warnings = item.guard_warnings ?? []
  const needsAck = warnings.length > 0 && !acknowledged
  const pending = item.status === 'PENDING'
  const editable = pending && item.can_review
  const fields = EDITABLE[item.action_type] ?? []
  const edited = JSON.stringify(draft) !== JSON.stringify(item.proposed_payload)

  function approve(e: FormEvent) {
    e.preventDefault()
    resolve.mutate({ decision: 'APPROVE', payload: edited ? draft : null, note: note || null, acknowledge_warnings: warnings.length > 0 && acknowledged })
  }

  return (
    <article id={`approval-${item.id}`} tabIndex={-1} aria-label={`${heading(item)}: ${item.company_name ?? 'no account'}`} className="scroll-mt-4 rounded-xl focus:outline-none">
    <Card className="p-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="font-semibold">{heading(item)}</h2>
          <p className="text-sm text-slate-500">
            {item.company_id ? (
              <Link to={`/accounts/${item.company_id}`} className="hover:underline">{item.company_name}</Link>
            ) : 'No account'}{' '}
            · proposed {formatDate(item.created_at)} by an agent for {item.initiator_name ?? 'system'}
          </p>
          {item.model_fingerprint && (
            <p className="mt-0.5 flex items-center gap-1 text-xs text-slate-500">
              <Bot className="size-3.5 text-violet-600" aria-hidden />
              <span title={item.model_fingerprint.prompt_hash ? `Prompt SHA-256 ${item.model_fingerprint.prompt_hash}` : undefined}>{fingerprintLine(item.model_fingerprint)}</span>
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {item.four_eyes && <Badge tone="info"><Users className="size-3" aria-hidden /> Four-eyes</Badge>}
          <Badge tone={STATUS_TONE[item.status]}>{titleCase(item.status)}</Badge>
        </div>
      </div>

      {typeof item.proposed_payload.rationale === 'string' && (
        <blockquote className="mt-3 border-l-2 border-violet-200 pl-3 text-sm text-slate-600">
          <span className="text-xs font-medium uppercase tracking-wide text-violet-700">Agent's reasoning</span>
          <p className="mt-0.5">{item.proposed_payload.rationale}</p>
        </blockquote>
      )}

      <form onSubmit={approve} className="mt-4 space-y-3">
        {warnings.length > 0 && <GuardWarnings warnings={warnings} />}
        {Array.isArray(item.proposed_payload.discrepancies) && (
          <Discrepancies items={item.proposed_payload.discrepancies as { kind: string; detail: string }[]} />
        )}
        {item.action_type === 'SUBMIT_CAM' ? (
          <CamEditor value={draft} onChange={setDraft} disabled={!editable} />
        ) : item.action_type === 'UPDATE_KYB_RECORD' ? (
          <OwnersEditor value={draft} onChange={setDraft} disabled={!editable} />
        ) : fields.length > 0 ? (
          <PayloadEditor fields={fields} value={draft} onChange={setDraft} disabled={!editable} />
        ) : (
          <pre className="overflow-auto rounded-md bg-slate-50 p-2 text-xs">{JSON.stringify(current, null, 2)}</pre>
        )}

        {!pending && item.edits && item.edits.length > 0 && <ReviewerChanges edits={item.edits} />}

        {!pending && (
          <div className="space-y-1 text-sm text-slate-600">
            <p>
              {titleCase(item.status)} by {item.reviewer_name ?? 'unknown'} on {formatDate(item.resolved_at)}
              {item.review_note && <> — “{item.review_note}”</>}
            </p>
            <p className="text-slate-800"><Outcome item={item} /></p>
          </div>
        )}

        {pending && !item.can_review && (
          <div className="space-y-2 rounded-lg bg-slate-50 px-3 py-2 text-sm text-slate-600">
            <p className="flex items-center gap-2">
              <ShieldCheck className="size-4 text-slate-400" aria-hidden /> {item.review_blocker}
            </p>
            {item.suggested_reviewer && <ReviewAsButton item={item} />}
          </div>
        )}

        {editable && (
          <>
            <div>
              <label htmlFor={`note-${item.id}`} className="text-xs text-slate-500">
                Note {rejecting ? '(required to reject)' : '(optional)'}
              </label>
              <input id={`note-${item.id}`} value={note} onChange={(e) => setNote(e.target.value)} maxLength={2000} className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5 text-sm" />
            </div>
            {resolve.isError && <p role="alert" className="text-sm text-rose-700">{resolve.error.message}</p>}
            {warnings.length > 0 && (
              <div className="rounded-lg border border-amber-200 px-3 py-2 text-sm">
                <label className="flex items-center gap-2 font-medium">
                  <input type="checkbox" checked={acknowledged} onChange={(e) => setAcknowledged(e.target.checked)} aria-describedby={ackId} />
                  I have reviewed these warnings
                </label>
                <p id={ackId} className="mt-0.5 text-xs text-slate-500">
                  Approving needs this: read the {countOf(warnings.length, 'guard warning')} above first.
                </p>
              </div>
            )}
            <PausedNote id={pausedId} reason={paused} />
            <div className="flex flex-wrap gap-2">
              <button type="submit" disabled={resolve.isPending || paused !== null || needsAck} aria-describedby={[paused ? pausedId : '', needsAck ? ackId : ''].filter(Boolean).join(' ') || undefined} className="rounded-lg bg-brand-600 px-4 py-2 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-60">
                {edited ? 'Approve with my edits' : 'Approve'}
              </button>
              <button
                type="button"
                disabled={resolve.isPending}
                onClick={() => {
                  if (!note.trim()) { setRejecting(true); document.getElementById(`note-${item.id}`)?.focus(); return }
                  resolve.mutate({ decision: 'REJECT', note, acknowledge_warnings: false })
                }}
                className="rounded-lg border border-rose-300 px-4 py-2 text-sm font-medium text-rose-700 hover:bg-rose-50 disabled:opacity-60"
              >
                Reject
              </button>
              {edited && (
                <button type="button" onClick={() => setDraft(item.proposed_payload as Payload)} className="px-2 text-sm text-slate-500 underline">
                  Undo edits
                </button>
              )}
            </div>
          </>
        )}
      </form>

      <div className="mt-4 flex items-center justify-between border-t border-slate-100 pt-3 text-xs text-slate-500">
        <span className="flex items-center gap-2">
          Run <Badge tone={RUN_TONE[item.run.status]}>{titleCase(item.run.status)}</Badge>
        </span>
        <button type="button" onClick={onInspect} className="inline-flex items-center gap-1 font-medium text-brand-700 hover:underline">
          <Eye className="size-3.5" aria-hidden /> Inspect what the agent did
        </button>
      </div>
    </Card>
    </article>
  )
}

export function ApprovalsPage() {
  const [tab, setTab] = useState<'pending' | 'resolved'>('pending')
  const [inspect, setInspect] = useState<string | null>(null)
  const [decided, setDecided] = useState<Approval | null>(null)
  const items = useApprovals(tab)
  const { hash } = useLocation()
  const scrolledTo = useRef<string | null>(null)

  // After "Review as …" the page rebuilds for the new persona: bring that card back into view.
  useEffect(() => {
    if (!hash.startsWith('#approval-') || scrolledTo.current === hash || !items.data) return
    const card = document.getElementById(hash.slice(1))
    if (!card) return
    scrolledTo.current = hash
    card.scrollIntoView?.({ block: 'start' })
    card.focus({ preventScroll: true })
  }, [hash, items.data])

  return (
    <>
      <PageHeader title="Approvals" description="Nothing an agent proposes happens until a person approves it here." />
      <Tabs label="Approval state" active={tab} onChange={setTab} tabs={[{ key: 'pending', label: 'Waiting' }, { key: 'resolved', label: 'Decided' }]} />
      {/* Always mounted, so screen readers announce each new outcome. */}
      <div role="status" aria-live="polite">
        {decided && (
          <div className={`mt-5 flex flex-wrap items-start justify-between gap-2 rounded-lg border px-4 py-3 text-sm ${decided.status === 'REJECTED' ? 'border-slate-200 bg-white text-slate-800' : 'border-emerald-200 bg-emerald-50 text-emerald-900'}`}>
            <p>
              <span className="font-medium">{heading(decided)}: {decided.company_name ?? 'no account'}.</span>{' '}
              <Outcome item={decided} />
            </p>
            <button type="button" onClick={() => setDecided(null)} className="text-xs underline">
              Dismiss
            </button>
          </div>
        )}
      </div>
      <div className="space-y-4 pt-5">
        {items.isPending ? (
          <Loading />
        ) : items.isError ? (
          <ErrorState error={items.error} onRetry={() => void items.refetch()} />
        ) : items.data.length === 0 ? (
          <Card>
            <EmptyState title={tab === 'pending' ? 'Nothing waiting for approval' : 'No decisions yet'}>
              <p>
                Agents' proposals land here: emails and escalations from the{' '}
                <Link to="/risk" className="text-brand-700 underline">portfolio scan</Link>, credit memos drafted in the{' '}
                <Link to="/deals" className="text-brand-700 underline">Pipeline</Link>, and KYB record updates from an account's
                Owners &amp; documents tab. Briefings need no approval.
              </p>
            </EmptyState>
          </Card>
        ) : (
          items.data.map((item) => (
            <ApprovalCard key={`${item.id}-${item.status}`} item={item} onInspect={() => setInspect(item.run.id)} onResolved={setDecided} />
          ))
        )}
      </div>
      {inspect && <InspectionDrawer runId={inspect} onClose={() => setInspect(null)} />}
    </>
  )
}
