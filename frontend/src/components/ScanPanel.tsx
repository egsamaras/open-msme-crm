import { Radar } from 'lucide-react'
import { useEffect, useId, useState } from 'react'
import { Link } from 'react-router'
import { useQueryClient } from '@tanstack/react-query'
import { tourKey, useAgentRun, useRunStream } from '@/api/agents'
import { useChildRuns, useStartScan } from '@/api/risk'
import { useMe, useStartBlocked } from '@/auth'
import { TraceTimeline } from '@/components/InspectionDrawer'
import { PausedNote } from '@/components/PausedNote'
import { Badge, Card } from '@/components/ui'
import { RUN_TONE } from '@/lib/agents'
import { titleCase } from '@/lib/format'

function childLabel(c: { agent_name: string; status: string }) {
  if (c.status === 'AWAITING_APPROVAL') return 'Waiting for approval'
  // A watchlist proposal that completes without waiting skipped: its premise no longer held.
  if (c.agent_name === 'proposal' && c.status === 'COMPLETED') return 'Nothing proposed'
  return titleCase(c.status)
}

/** "Run portfolio scan" with live progress: the rules pass, then one review per flagged company. */
export function ScanPanel({ compact = false }: { compact?: boolean }) {
  const qc = useQueryClient()
  const wholeBank = useMe().data?.role !== 'RM'
  const start = useStartScan()
  const blocked = useStartBlocked('ews_scan')
  const pausedId = useId()
  const [runId, setRunId] = useState<string | null>(null)
  const { events, status } = useRunStream(runId)
  const parentDone = status === 'COMPLETED'
  const parent = useAgentRun(parentDone ? runId : null)
  const children = useChildRuns(parentDone ? runId : null)
  const result = parent.data?.result as
    | { signals_found?: number; new_signals?: number; raised_to_high?: number; watchlist_proposals?: unknown[] }
    | null
    | undefined
  // A queued watchlist child re-checks its premise when it runs and may skip (COMPLETED, nothing
  // proposed), so count only the children that actually reached an approval card.
  const watchlistQueued = result?.watchlist_proposals?.length ?? 0
  const watchlist = children.data?.filter((c) => c.agent_name === 'proposal' && c.status === 'AWAITING_APPROVAL').length ?? 0
  const raised = result?.raised_to_high ?? 0
  const stillRunning = status === 'RUNNING' || (children.data?.some((c) => c.status === 'RUNNING') ?? false)
  const settled = parentDone && children.isSuccess && !stillRunning

  // Once every review has paused or finished, the alert lists and KPIs are stale.
  useEffect(() => {
    if (!settled) return
    for (const key of ['ews', 'accounts', 'approvals']) void qc.invalidateQueries({ queryKey: [key] })
  }, [settled, qc])

  return (
    <Card className="p-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="flex items-center gap-2 text-sm font-semibold">
            <Radar className="size-4 text-brand-600" aria-hidden /> Portfolio scan
          </h2>
          {!compact && (
            <p className="text-xs text-slate-500">
              Fixed rules check {wholeBank ? 'every account in the bank' : 'your accounts'}. Each company with a new alert, or an open High one never escalated, gets its own agent review, which waits for approval.
            </p>
          )}
        </div>
        <button
          type="button"
          disabled={start.isPending || stillRunning || blocked !== null}
          aria-describedby={blocked ? pausedId : undefined}
          onClick={() =>
            start.mutate(undefined, {
              onSuccess: (run) => {
                setRunId(run.id)
                void qc.invalidateQueries({ queryKey: ['ews'] })
                void qc.invalidateQueries({ queryKey: tourKey })
              },
            })
          }
          className="rounded-lg bg-brand-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-brand-700 disabled:opacity-60"
        >
          {stillRunning && runId ? 'Scanning…' : 'Run portfolio scan'}
        </button>
      </div>
      <PausedNote id={pausedId} reason={blocked} className="mt-2" />
      {start.isError && <p role="alert" className="mt-3 text-sm text-rose-700">{start.error.message}</p>}
      {runId && (
        <div className="mt-4 space-y-3" aria-live="polite">
          <TraceTimeline trace={events} />
          {status === 'FAILED' && <Badge tone="bad">Scan failed</Badge>}
          {parentDone && result && (
            <p className="text-sm text-slate-700">
              {result.signals_found} alert{result.signals_found === 1 ? '' : 's'} across {wholeBank ? 'the bank' : 'your accounts'}, {result.new_signals} new
              {raised > 0 && `, ${raised} raised to High`}.
              {result.new_signals === 0 && raised === 0 && ' Nothing new to review.'}
            </p>
          )}
          {parentDone && !settled && watchlistQueued > 0 && (
            <p className="text-sm text-slate-700">
              Checking {watchlistQueued} watchlist move{watchlistQueued === 1 ? '' : 's'} after the reviews…
            </p>
          )}
          {settled && watchlist > 0 && (
            <p className="text-sm text-slate-700">
              {watchlist} watchlist proposal{watchlist === 1 ? '' : 's'} for a credit officer to approve.
            </p>
          )}
          {children.data && children.data.length > 0 && (
            <ul className="divide-y divide-slate-100 rounded-lg border border-slate-200 text-sm">
              {children.data.map((c) => (
                <li key={c.id} className="flex items-center justify-between gap-2 px-3 py-2">
                  <span>
                    <Link to={`/accounts/${c.company_id}`} className="hover:underline">{c.company_name}</Link>
                    <span className="ml-2 text-xs text-slate-500">{c.agent_name === 'proposal' ? 'Watchlist proposal' : 'Review'}</span>
                  </span>
                  <Badge tone={c.agent_name === 'proposal' && c.status === 'COMPLETED' ? 'neutral' : RUN_TONE[c.status]}>
                    {childLabel(c)}
                  </Badge>
                </li>
              ))}
            </ul>
          )}
          {children.data?.some((c) => c.status === 'AWAITING_APPROVAL') && (
            <Link to="/approvals" className="inline-block text-sm font-medium text-brand-700 underline">Review the proposals</Link>
          )}
        </div>
      )}
    </Card>
  )
}
