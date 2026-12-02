import { ShieldAlert } from 'lucide-react'
import { useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import { useMe } from '@/auth'
import { proposeScreeningDecision, type ScreeningDecision } from '@/api/proposals'
import { useRunScreening, useScreening, type ScreeningResult } from '@/api/screening'
import { ProposalDialog } from '@/components/ProposalDialog'
import { Badge, Card, ErrorState, Loading } from '@/components/ui'
import { formatDate, toNumber } from '@/lib/format'
import { DECISION_LABEL, LIST_LABEL, RESULT_LABEL, RESULT_TONE, SCREENING_DETAIL_ROLES, SCREENING_RUN_ROLES } from '@/lib/screening'
import { useReturnFocus } from '@/lib/useReturnFocus'

/** Ask for a decision on one possible match: true match or false positive. Four-eyes: someone else approves. */
function DecisionDialog({ result, onClose }: { result: ScreeningResult; onClose: () => void }) {
  const name = useId()
  const [decision, setDecision] = useState<ScreeningDecision>('FALSE_POSITIVE')
  return (
    <ProposalDialog
      title="Ask for a screening decision"
      companyId={result.company_id}
      send={(note) => proposeScreeningDecision(result.id, decision, note)}
      onClose={onClose}
    >
      <p className="text-slate-600">
        {result.owner_name} against {LIST_LABEL[result.list_type]} entry {result.entry_name} ({result.entry_id}), score {toNumber(result.score).toFixed(2)}.
      </p>
      <fieldset>
        <legend className="text-xs text-slate-500">Decision</legend>
        <div className="mt-1 flex gap-4">
          {(['FALSE_POSITIVE', 'TRUE_MATCH'] as const).map((d) => (
            <label key={d} className="flex items-center gap-1.5">
              <input type="radio" name={name} value={d} checked={decision === d} onChange={() => setDecision(d)} />
              {DECISION_LABEL[d]}
            </label>
          ))}
        </div>
        <p className="mt-1 text-xs text-slate-500">
          {decision === 'TRUE_MATCH'
            ? 'Approved, this flags the account and opens a follow-up task.'
            : 'Approved, this clears the match; the owner is clear on this list.'}
        </p>
      </fieldset>
    </ProposalDialog>
  )
}

function ResultRow({ r, canAsk, onAsk }: { r: ScreeningResult; canAsk: boolean; onAsk: () => void }) {
  const fields = r.matched_fields as { name?: string; country?: string }
  const waiting = r.open_proposal
  return (
    <tr className="align-top">
      <th scope="row" className="py-2 pr-2 text-left font-normal">
        <div className="font-medium">{r.owner_name}</div>
        <div className="text-xs text-slate-500">{toNumber(r.ownership_pct).toFixed(0)}% owner</div>
      </th>
      <td className="py-2 pr-2">
        <div>{LIST_LABEL[r.list_type]}: {r.entry_name}</div>
        <div className="text-xs text-slate-500">
          {r.entry_id} · matched “{fields.name ?? r.entry_name}” · nationality {fields.country === 'same' ? 'same' : fields.country === 'differs' ? 'differs' : 'unknown'}
        </div>
      </td>
      <td className="py-2 pr-2 text-right tabular-nums">{toNumber(r.score).toFixed(2)}</td>
      <td className="py-2 text-right">
        <Badge tone={RESULT_TONE[r.status]}>{RESULT_LABEL[r.status]}</Badge>
        {r.resolved_at && <div className="mt-0.5 text-xs text-slate-500">{r.resolved_by_name ?? 'Someone'} · {formatDate(r.resolved_at)}</div>}
        {r.status === 'POSSIBLE_MATCH' && (waiting ? (
          <div className="mt-1 text-xs">
            Decision waiting for approval ·{' '}
            <Link to={waiting.approval_id ? `/approvals#approval-${waiting.approval_id}` : '/approvals'} className="underline">Approvals</Link>
          </div>
        ) : canAsk && (
          <button type="button" onClick={onAsk} aria-label={`Ask for a decision on ${r.owner_name}`} className="mt-1 rounded-lg border border-slate-300 px-2 py-0.5 text-xs hover:bg-slate-50">
            Ask for a decision
          </button>
        ))}
      </td>
    </tr>
  )
}

/**
 * Owner screening against the fictional test list, for compliance, credit and admin. Compliance
 * (or an admin) can screen again and ask for a decision on a possible match; RMs never see this.
 */
export function ScreeningPanel({ companyId }: { companyId: string }) {
  const role = useMe().data?.role ?? ''
  const allowed = SCREENING_DETAIL_ROLES.has(role)
  const canRun = SCREENING_RUN_ROLES.has(role)
  const q = useScreening(companyId, allowed)
  const run = useRunScreening(companyId)
  const [asking, setAsking] = useState<ScreeningResult | null>(null)
  const returnTo = useRef<HTMLElement | null>(null)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const returnFocus = useReturnFocus(headingRef, q.data)
  if (!allowed) return null

  return (
    <Card className="p-5 lg:col-span-2">
      <section aria-label="Owner screening">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div>
            <h2 ref={headingRef} tabIndex={-1} className="flex items-center gap-1.5 text-sm font-semibold focus:outline-none"><ShieldAlert className="size-4 text-slate-400" aria-hidden /> Owner screening</h2>
            {q.data && (
              <p className="text-xs text-slate-500">
                Sanctions and PEP, against the {q.data.list_label.toLowerCase()} (invented names, not a real list). A score of {toNumber(q.data.match_score).toFixed(0)} or more is a possible match.
              </p>
            )}
          </div>
          {canRun && (
            <button type="button" disabled={run.isPending} onClick={() => run.mutate()} className="rounded-lg border border-slate-300 px-3 py-1.5 text-sm hover:bg-slate-50 disabled:opacity-60">
              {run.isPending ? 'Screening…' : 'Run screening'}
            </button>
          )}
        </div>
        {run.isError && <p role="alert" className="mb-2 text-sm text-rose-700">{run.error.message}</p>}
        {run.isSuccess && <p role="status" className="mb-2 text-sm text-slate-600">Screened every owner again.</p>}
        {q.isPending ? (
          <Loading />
        ) : q.isError ? (
          <ErrorState error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.results.length === 0 ? (
          <p className="text-sm text-slate-600">No matches on the list for any owner.</p>
        ) : (
          <table className="w-full text-sm">
            <caption className="sr-only">Screening matches</caption>
            <thead className="text-left text-xs text-slate-500">
              <tr>
                <th scope="col" className="pb-1 font-normal">Owner</th>
                <th scope="col" className="pb-1 font-normal">List entry</th>
                <th scope="col" className="pb-1 text-right font-normal">Score</th>
                <th scope="col" className="pb-1 text-right font-normal">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {q.data.results.map((r) => (
                <ResultRow
                  key={r.id}
                  r={r}
                  canAsk={canRun}
                  onAsk={() => {
                    returnTo.current = document.activeElement as HTMLElement | null
                    setAsking(r)
                  }}
                />
              ))}
            </tbody>
          </table>
        )}
      </section>
      {asking && (
        <DecisionDialog
          result={asking}
          onClose={() => {
            setAsking(null)
            returnFocus(returnTo.current)
          }}
        />
      )}
    </Card>
  )
}
