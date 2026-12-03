import { useId, useState, type ReactNode } from 'react'
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { useGovernanceMetrics, type GovernanceMetrics } from '@/api/agents'
import { Card, EmptyState, ErrorState, Loading, PageHeader, ScrollArea } from '@/components/ui'
import { ACTION_LABEL } from '@/lib/agents'
import { countOf, formatDuration, titleCase } from '@/lib/format'

type AgentStats = GovernanceMetrics['agents'][number]

const PERIODS = [
  { value: '7', label: 'Last 7 days' },
  { value: '30', label: 'Last 30 days' },
  { value: '90', label: 'Last 90 days' },
  { value: 'all', label: 'All time' },
]

const OUTCOMES = [
  { key: 'approved', label: 'Approved as drafted', color: '#2f7d7a' },
  { key: 'edited', label: 'Edited, then approved', color: '#d97706' },
  { key: 'rejected', label: 'Rejected', color: '#e11d48' },
  { key: 'pending', label: 'Waiting', color: '#94a3b8' },
  { key: 'approved_not_applied', label: 'Approved, not applied', color: '#7c3aed' },
  { key: 'closed_without_decision', label: 'Closed without a decision', color: '#475569' },
] as const

type DecisionCounts = Pick<GovernanceMetrics['decisions'], 'decided' | 'pending' | 'approved_not_applied' | 'closed_without_decision'>

/**
 * How the proposals split: decided + waiting + approved but not applied (the run failed after approval,
 * so nothing changed) + closed without a decision (the run stopped first). These four add up to proposed.
 */
function proposalsDetail(d: DecisionCounts) {
  const parts = [`${int(d.decided)} decided`, `${int(d.pending)} waiting`]
  if (d.approved_not_applied > 0) parts.push(`${int(d.approved_not_applied)} approved but not applied`)
  if (d.closed_without_decision > 0) parts.push(`${int(d.closed_without_decision)} closed without a decision`)
  return parts.join(', ')
}

const FAILURES = [
  { key: 'citation', label: 'Cited a record it was not given' },
  { key: 'guard_block', label: 'Blocked by an output guard' },
  { key: 'pseudonymisation', label: 'Pseudonym could not be restored' },
  { key: 'other', label: 'Other errors' },
] as const

const rate = (value: string | null | undefined) => (value == null ? '—' : `${value}%`)
const int = (n: number) => n.toLocaleString('en-US')

function Section({ title, description, children }: { title: string; description?: string; children: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id}>
      <Card className="p-5">
        <h2 id={id} className="font-semibold">{title}</h2>
        {description && <p className="mt-0.5 text-sm text-slate-500">{description}</p>}
        <div className="mt-3">{children}</div>
      </Card>
    </section>
  )
}

function Tile({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return (
    <li className="rounded-xl border border-slate-200 bg-white p-4 shadow-sm">
      <p className="text-xs font-medium uppercase tracking-wide text-slate-500">{label}</p>
      <p className="mt-1 text-2xl font-semibold tabular-nums">{value}</p>
      {detail && <p className="mt-0.5 text-xs text-slate-500 break-words [overflow-wrap:anywhere]">{detail}</p>}
    </li>
  )
}

function Kpis({ data }: { data: GovernanceMetrics }) {
  const { decisions: d, runs: r } = data
  const cost = r.llm.illustrative_cost
  return (
    <ul aria-label="Key figures" className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
      <Tile label="Proposals" value={int(d.proposed)} detail={proposalsDetail(d)} />
      <Tile label="Override rate" value={rate(d.override_rate_pct)} detail={`Edited ${rate(d.edit_rate_pct)}, rejected ${rate(d.rejection_rate_pct)}`} />
      <Tile label="Approved as drafted" value={rate(d.approval_rate_pct)} detail="Of decided proposals" />
      <Tile label="Time to decision" value={formatDuration(d.median_decision_seconds)} detail={`Median; 90th percentile ${formatDuration(d.p90_decision_seconds)}`} />
      <Tile label="Agent runs" value={int(r.runs)} detail={countOf(r.failed_runs, 'failed run')} />
      <Tile label="Guard warnings" value={int(r.guard_warnings_raised)} detail={`${countOf(r.warnings_acknowledged, 'decision')} acknowledged them`} />
      <Tile label="LLM tokens" value={int(r.llm.total_tokens)} detail={`${countOf(r.llm.calls, 'call')}, ${r.llm.avg_ms_per_call == null ? 'no latency yet' : `${int(r.llm.avg_ms_per_call)} ms average`}`} />
      <Tile
        label="Illustrative cost"
        value={cost == null ? 'Not set' : cost}
        detail={cost == null ? 'Set GOVERNANCE_COST_PER_1K_TOKENS to show one' : `At ${data.cost_per_1k_tokens} per 1,000 tokens. Illustrative, not a real price`}
      />
    </ul>
  )
}

function OutcomeChart({ agents }: { agents: AgentStats[] }) {
  const rows = agents.filter((a) => a.decisions.proposed > 0)
  if (rows.length === 0) return <p className="text-sm text-slate-500">No proposals in this period.</p>
  const data = rows.map((a) => ({ name: a.title, ...a.decisions }))
  const summary = rows
    .map(({ title, decisions: d }) =>
      `${title}: ${d.approved} approved, ${d.edited} edited, ${d.rejected} rejected, ${d.pending} waiting, ` +
      `${d.approved_not_applied} approved but not applied, ${d.closed_without_decision} closed without a decision`)
    .join('; ')
  return (
    <div className="h-64" role="img" aria-label={`Decision outcomes per agent. ${summary}`}>
      <ResponsiveContainer width="100%" height="100%">
        <BarChart data={data} margin={{ top: 5, right: 8, bottom: 0, left: 0 }}>
          <CartesianGrid stroke="#e2e8f0" vertical={false} />
          <XAxis dataKey="name" tick={{ fontSize: 11 }} interval={0} />
          <YAxis allowDecimals={false} tick={{ fontSize: 11 }} width={32} />
          <Tooltip />
          <Legend wrapperStyle={{ fontSize: 12 }} />
          {OUTCOMES.map((o) => (
            <Bar key={o.key} dataKey={o.key} name={o.label} stackId="outcome" fill={o.color} isAnimationActive={false} />
          ))}
        </BarChart>
      </ResponsiveContainer>
    </div>
  )
}

function AgentTable({ agents, showCost }: { agents: AgentStats[]; showCost: boolean }) {
  return (
    <ScrollArea label="Agent table">
      <table className="w-full text-sm">
        <caption className="sr-only">Decisions, runs and model usage per agent</caption>
        <thead className="text-left text-xs text-slate-500">
          <tr>
            <th scope="col" className="py-1.5 pr-3 font-medium">Agent</th>
            <th scope="col" className="px-2 text-right font-medium">Proposed</th>
            <th scope="col" className="px-2 text-right font-medium">Approved</th>
            <th scope="col" className="px-2 text-right font-medium">Edited</th>
            <th scope="col" className="px-2 text-right font-medium">Rejected</th>
            <th scope="col" className="px-2 text-right font-medium">Waiting</th>
            <th scope="col" className="px-2 text-right font-medium">Approved, not applied</th>
            <th scope="col" className="px-2 text-right font-medium">Closed without a decision</th>
            <th scope="col" className="px-2 text-right font-medium">Override rate</th>
            <th scope="col" className="px-2 text-right font-medium">Median / p90 decision</th>
            <th scope="col" className="px-2 text-right font-medium">Runs</th>
            <th scope="col" className="px-2 text-right font-medium">Failed</th>
            <th scope="col" className="px-2 text-right font-medium">LLM calls</th>
            <th scope="col" className="px-2 text-right font-medium">Tokens</th>
            <th scope="col" className="px-2 text-right font-medium">Avg latency</th>
            {showCost && <th scope="col" className="pl-2 text-right font-medium">Illustrative cost</th>}
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100 tabular-nums">
          {agents.map(({ agent_name, title, decisions: d, runs: r }) => (
            <tr key={agent_name}>
              <th scope="row" className="py-2 pr-3 text-left font-medium">
                {title}
                {title !== agent_name && <code className="ml-1 text-xs font-normal text-slate-500">{agent_name}</code>}
              </th>
              <td className="px-2 text-right">{d.proposed}</td>
              <td className="px-2 text-right">{d.approved}</td>
              <td className="px-2 text-right">{d.edited}</td>
              <td className="px-2 text-right">{d.rejected}</td>
              <td className="px-2 text-right">{d.pending}</td>
              <td className="px-2 text-right">{d.approved_not_applied}</td>
              <td className="px-2 text-right">{d.closed_without_decision}</td>
              <td className="px-2 text-right">{rate(d.override_rate_pct)}</td>
              <td className="whitespace-nowrap px-2 text-right">
                {formatDuration(d.median_decision_seconds)} / {formatDuration(d.p90_decision_seconds)}
              </td>
              <td className="px-2 text-right">{r.runs}</td>
              <td className="px-2 text-right">{r.failed_runs}</td>
              <td className="px-2 text-right">{r.llm.calls}</td>
              <td className="px-2 text-right">{int(r.llm.total_tokens)}</td>
              <td className="whitespace-nowrap px-2 text-right">{r.llm.avg_ms_per_call == null ? '—' : `${int(r.llm.avg_ms_per_call)} ms`}</td>
              {showCost && <td className="pl-2 text-right">{r.llm.illustrative_cost ?? '—'}</td>}
            </tr>
          ))}
        </tbody>
      </table>
    </ScrollArea>
  )
}

function ActionTable({ actions }: { actions: GovernanceMetrics['actions'] }) {
  if (actions.length === 0) return <p className="text-sm text-slate-500">No proposals in this period.</p>
  return (
    <ScrollArea label="Action type table">
      <table className="w-full text-sm">
        <caption className="sr-only">Decisions per action type</caption>
        <thead className="text-left text-xs text-slate-500">
          <tr>
            <th scope="col" className="py-1.5 pr-3 font-medium">Action</th>
            <th scope="col" className="px-2 text-right font-medium">Proposed</th>
            <th scope="col" className="px-2 text-right font-medium">Approved</th>
            <th scope="col" className="px-2 text-right font-medium">Edited</th>
            <th scope="col" className="px-2 text-right font-medium">Rejected</th>
            <th scope="col" className="px-2 text-right font-medium">Waiting</th>
            <th scope="col" className="px-2 text-right font-medium">Approved, not applied</th>
            <th scope="col" className="px-2 text-right font-medium">Closed without a decision</th>
            <th scope="col" className="px-2 text-right font-medium">Override rate</th>
            <th scope="col" className="pl-2 text-right font-medium">Median decision</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-slate-100 tabular-nums">
          {actions.map((a) => (
            <tr key={a.action_type}>
              <th scope="row" className="py-2 pr-3 text-left font-medium">
                {ACTION_LABEL[a.action_type] ?? titleCase(a.action_type)}
                {a.human_initiated && <span className="block text-xs font-normal text-slate-500">Asked for by a person; not a measure of the agent</span>}
              </th>
              <td className="px-2 text-right">{a.proposed}</td>
              <td className="px-2 text-right">{a.approved}</td>
              <td className="px-2 text-right">{a.edited}</td>
              <td className="px-2 text-right">{a.rejected}</td>
              <td className="px-2 text-right">{a.pending}</td>
              <td className="px-2 text-right">{a.approved_not_applied}</td>
              <td className="px-2 text-right">{a.closed_without_decision}</td>
              <td className="px-2 text-right">{rate(a.override_rate_pct)}</td>
              <td className="pl-2 text-right">{formatDuration(a.median_decision_seconds)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </ScrollArea>
  )
}

function EditedFields({ fields }: { fields: GovernanceMetrics['most_edited_fields'] }) {
  if (fields.length === 0) return <p className="text-sm text-slate-500">No reviewer has edited a proposal in this period.</p>
  return (
    <ol aria-label="Most edited fields" className="space-y-1.5 text-sm">
      {fields.map((f) => (
        <li key={`${f.action_type}:${f.path}`} className="flex items-baseline justify-between gap-3">
          <span>
            <code className="rounded bg-slate-100 px-1.5 py-0.5 text-xs">{f.path}</code>{' '}
            <span className="text-slate-500">in {ACTION_LABEL[f.action_type] ?? titleCase(f.action_type)}</span>
          </span>
          <span className="whitespace-nowrap tabular-nums text-slate-700">{countOf(f.count, 'edit')}</span>
        </li>
      ))}
    </ol>
  )
}

function Failures({ data }: { data: GovernanceMetrics }) {
  const { failures, failed_runs } = data.runs
  if (failed_runs === 0) return <p className="text-sm text-slate-500">No run failed in this period.</p>
  return (
    <ul aria-label="Failure kinds" className="space-y-1.5 text-sm">
      {FAILURES.map((f) => (
        <li key={f.key} className="flex items-baseline justify-between gap-3">
          <span>{f.label}</span>
          <span className="tabular-nums text-slate-700">{failures[f.key]}</span>
        </li>
      ))}
    </ul>
  )
}

export function GovernancePage() {
  const periodId = useId()
  const [period, setPeriod] = useState('30')
  const days = period === 'all' ? null : Number(period)
  const metrics = useGovernanceMetrics(days)
  const data = metrics.data
  const empty = data && data.decisions.proposed === 0 && data.runs.runs === 0
  const showCost = data?.cost_per_1k_tokens != null

  return (
    <>
      <PageHeader
        title="Governance"
        description="What people did with the agents' drafts: approved, edited or rejected, how fast, and why runs failed. Deterministic counts from approvals and run traces; no model is involved."
        actions={
          <div className="flex items-center gap-2 text-sm">
            <label htmlFor={periodId} className="text-slate-500">Period</label>
            <select id={periodId} value={period} onChange={(e) => setPeriod(e.target.value)} className="rounded-lg border border-slate-300 px-2 py-1.5">
              {PERIODS.map((p) => <option key={p.value} value={p.value}>{p.label}</option>)}
            </select>
            {metrics.isFetching && metrics.isPlaceholderData && <span role="status" className="text-xs text-slate-500">Updating…</span>}
          </div>
        }
      />
      {metrics.isPending ? (
        <Loading label="Loading governance metrics…" />
      ) : metrics.isError ? (
        <ErrorState error={metrics.error} onRetry={() => void metrics.refetch()} />
      ) : empty ? (
        <Card>
          <EmptyState title="No agent activity in this period">
            <p>Run an agent (the portfolio scan, a credit memo or a KYB check) and decide its proposal on the Approvals page; the figures appear here.</p>
          </EmptyState>
        </Card>
      ) : (
        <div className="space-y-5">
          <Kpis data={data!} />
          <Section title="Decision outcomes per agent" description="Each bar is one agent's proposals, by what the reviewer did. Approved but not applied: the run failed after approval, so nothing changed. Closed without a decision: the run stopped before anyone decided.">
            <OutcomeChart agents={data!.agents} />
          </Section>
          <Section title="Per agent">
            <AgentTable agents={data!.agents} showCost={showCost} />
            {showCost && <p className="mt-2 text-xs text-slate-500">Costs are illustrative, from GOVERNANCE_COST_PER_1K_TOKENS; not a real price.</p>}
          </Section>
          <Section title="Per action type">
            <ActionTable actions={data!.actions} />
          </Section>
          <div className="grid gap-5 lg:grid-cols-2">
            <Section title="Most edited fields" description="Fields reviewers changed before approving. Locked fields (targets and evidence) can't change, so never appear.">
              <EditedFields fields={data!.most_edited_fields} />
            </Section>
            <Section title="Why runs failed" description={`From the failed runs' traces: ${countOf(data!.runs.failed_runs, 'failed run')}.`}>
              <Failures data={data!} />
            </Section>
          </div>
        </div>
      )}
    </>
  )
}
