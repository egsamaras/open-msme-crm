import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { GovernanceMetrics } from '@/api/agents'
import { GovernancePage } from './GovernancePage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const DECISIONS = {
  proposed: 5, approved: 1, edited: 3, rejected: 1, pending: 0, decided: 5, closed_without_decision: 0, approved_not_applied: 0,
  approval_rate_pct: '20.0', edit_rate_pct: '60.0', rejection_rate_pct: '20.0', override_rate_pct: '80.0',
  median_decision_seconds: 1200, p90_decision_seconds: 3600,
}
const NO_DECISIONS = {
  proposed: 0, approved: 0, edited: 0, rejected: 0, pending: 0, decided: 0, closed_without_decision: 0, approved_not_applied: 0,
  approval_rate_pct: null, edit_rate_pct: null, rejection_rate_pct: null, override_rate_pct: null,
  median_decision_seconds: null, p90_decision_seconds: null,
}
const LLM = {
  calls: 2, input_tokens: 400, output_tokens: 100, total_tokens: 500, total_ms: 600,
  avg_tokens_per_call: 250, avg_ms_per_call: 300, illustrative_cost: null,
}
const RUNS = {
  runs: 3, runs_by_status: { COMPLETED: 2, FAILED: 1 }, failed_runs: 1,
  failures: { citation: 1, guard_block: 0, pseudonymisation: 0, other: 0 },
  guard_warnings_raised: 2, approvals_with_warnings: 2, warnings_acknowledged: 1, llm: LLM,
}
const NO_RUNS = {
  ...RUNS, runs: 0, runs_by_status: {}, failed_runs: 0,
  failures: { citation: 0, guard_block: 0, pseudonymisation: 0, other: 0 },
  guard_warnings_raised: 0, approvals_with_warnings: 0, warnings_acknowledged: 0,
  llm: { ...LLM, calls: 0, input_tokens: 0, output_tokens: 0, total_tokens: 0, total_ms: 0, avg_tokens_per_call: null, avg_ms_per_call: null },
}

const METRICS: GovernanceMetrics = {
  window_days: 30, since: '2026-11-01T00:00:00Z', generated_at: '2026-12-01T00:00:00Z',
  decisions: DECISIONS, runs: RUNS,
  agents: [
    { agent_name: 'ews_review', title: 'Early-warning review', decisions: DECISIONS, runs: RUNS },
  ],
  actions: [{ action_type: 'SEND_EMAIL', human_initiated: false, ...DECISIONS }],
  most_edited_fields: [
    { action_type: 'SEND_EMAIL', path: 'subject', count: 2 },
    { action_type: 'SUBMIT_CAM', path: 'sections[risks].body', count: 1 },
  ],
  cost_per_1k_tokens: null,
}

const EMPTY: GovernanceMetrics = { ...METRICS, decisions: NO_DECISIONS, runs: NO_RUNS, agents: [], actions: [], most_edited_fields: [] }

function renderPage(handler: (url: URL) => Response | Promise<Response>) {
  const fetchMock = vi.fn(async (req: Request) => handler(new URL(req.url)))
  vi.stubGlobal('fetch', fetchMock)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><GovernancePage /></QueryClientProvider>)
  return fetchMock
}

afterEach(() => vi.unstubAllGlobals())

describe('GovernancePage', () => {
  it('shows the key figures, the per-agent table, the chart, edited fields and failure kinds', async () => {
    renderPage(() => json(200, METRICS))
    expect(screen.getByRole('status')).toHaveTextContent('Loading governance metrics')

    const kpis = await screen.findByRole('list', { name: 'Key figures' })
    expect(kpis).toHaveTextContent('Override rate80.0%')
    expect(kpis).toHaveTextContent('Edited 60.0%, rejected 20.0%')
    expect(kpis).toHaveTextContent('Time to decision20 min')
    expect(kpis).toHaveTextContent('90th percentile 1.0 h')
    expect(kpis).toHaveTextContent('1 decision acknowledged them')
    expect(kpis).toHaveTextContent('Illustrative costNot set')

    expect(screen.getByRole('img', { name: /Early-warning review: 1 approved, 3 edited, 1 rejected, 0 waiting/ })).toBeInTheDocument()

    const table = screen.getByRole('table', { name: 'Decisions, runs and model usage per agent' })
    const row = within(table).getByRole('row', { name: /Early-warning review/ })
    expect(row).toHaveTextContent('80.0%')
    expect(row).toHaveTextContent('300 ms')
    expect(within(table).queryByRole('columnheader', { name: 'Illustrative cost' })).not.toBeInTheDocument()

    expect(screen.getByRole('table', { name: 'Decisions per action type' })).toHaveTextContent('Send an email (simulated)')
    // Wide tables scroll sideways inside a focusable group, so the keyboard can scroll them too. The
    // group has its own shorter name, so a screen reader does not say the table's name twice.
    for (const [group, table] of [
      ['Agent table', 'Decisions, runs and model usage per agent'],
      ['Action type table', 'Decisions per action type'],
    ] as const) {
      const scroller = screen.getByRole('group', { name: group })
      expect(scroller).toHaveAttribute('tabindex', '0')
      expect(within(scroller).getByRole('table', { name: table })).toBeInTheDocument()
    }

    const fields = within(screen.getByRole('list', { name: 'Most edited fields' })).getAllByRole('listitem')
    expect(fields[0]).toHaveTextContent('subject')
    expect(fields[0]).toHaveTextContent('2 edits')
    expect(fields[1]).toHaveTextContent('sections[risks].body')

    const failures = screen.getByRole('list', { name: 'Failure kinds' })
    expect(within(failures).getByText('Cited a record it was not given').parentElement).toHaveTextContent('1')
  })

  it('shows proposals approved but not applied, and closed without a decision, so every count adds up', async () => {
    // 10 proposed = 7 decided + 1 waiting + 1 approved but not applied + 1 closed without a decision.
    const split = {
      ...DECISIONS, proposed: 10, approved: 3, edited: 3, rejected: 1, pending: 1, decided: 7,
      approved_not_applied: 1, closed_without_decision: 1,
    }
    renderPage(() => json(200, {
      ...METRICS, decisions: split,
      agents: [{ ...METRICS.agents[0]!, decisions: split }],
      actions: [{ action_type: 'SEND_EMAIL', human_initiated: false, ...split }],
    }))
    const kpis = await screen.findByRole('list', { name: 'Key figures' })
    expect(kpis).toHaveTextContent('7 decided, 1 waiting, 1 approved but not applied, 1 closed without a decision')

    expect(screen.getByRole('img', { name: /1 waiting, 1 approved but not applied, 1 closed without a decision/ })).toBeInTheDocument()

    const sumOfOutcomes = (table: HTMLElement, headers: string[]) => {
      const all = within(table).getAllByRole('columnheader').map((h) => h.textContent)
      const cells = within(within(table).getAllByRole('row')[1]!).getAllByRole('cell')
      // Column 0 is the row header (a th), so cell i sits under header i + 1.
      const at = (name: string) => Number(cells[all.indexOf(name) - 1]!.textContent)
      return { proposed: at('Proposed'), sum: headers.reduce((n, h) => n + at(h), 0) }
    }
    const outcomes = ['Approved', 'Edited', 'Rejected', 'Waiting', 'Approved, not applied', 'Closed without a decision']
    const agentTable = screen.getByRole('table', { name: 'Decisions, runs and model usage per agent' })
    expect(sumOfOutcomes(agentTable, outcomes)).toEqual({ proposed: 10, sum: 10 })
    const actionTable = screen.getByRole('table', { name: 'Decisions per action type' })
    expect(sumOfOutcomes(actionTable, outcomes)).toEqual({ proposed: 10, sum: 10 })
  })

  it('leaves the extra counts out of the proposals line when there are none', async () => {
    renderPage(() => json(200, METRICS))
    const kpis = await screen.findByRole('list', { name: 'Key figures' })
    expect(kpis).toHaveTextContent('5 decided, 0 waiting')
    expect(kpis).not.toHaveTextContent('not applied')
    expect(kpis).not.toHaveTextContent('closed without')
  })

  it('labels an illustrative cost as not a real price', async () => {
    const priced = {
      ...METRICS,
      cost_per_1k_tokens: '0.50',
      runs: { ...RUNS, llm: { ...LLM, illustrative_cost: '0.2500' } },
      agents: [{ ...METRICS.agents[0]!, runs: { ...RUNS, llm: { ...LLM, illustrative_cost: '0.2500' } } }],
    }
    renderPage(() => json(200, priced))
    const kpis = await screen.findByRole('list', { name: 'Key figures' })
    expect(kpis).toHaveTextContent('Illustrative cost0.2500')
    expect(kpis).toHaveTextContent('Illustrative, not a real price')
    const table = screen.getByRole('table', { name: 'Decisions, runs and model usage per agent' })
    expect(within(table).getByRole('columnheader', { name: 'Illustrative cost' })).toBeInTheDocument()
  })

  it('asks for the chosen period', async () => {
    const fetchMock = renderPage(() => json(200, METRICS))
    await screen.findByRole('list', { name: 'Key figures' })
    expect(new URL((fetchMock.mock.calls[0]![0] as Request).url).searchParams.get('days')).toBe('30')
    await userEvent.setup().selectOptions(screen.getByLabelText('Period'), 'All time')
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
    expect(new URL((fetchMock.mock.calls[1]![0] as Request).url).searchParams.has('days')).toBe(false)
  })

  it('says when there is nothing in the period', async () => {
    renderPage(() => json(200, EMPTY))
    expect(await screen.findByText('No agent activity in this period')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Key figures' })).not.toBeInTheDocument()
  })

  it('shows an error with a retry', async () => {
    let fail = true
    renderPage(() => (fail ? json(403, { detail: "Your role can't do this" }) : json(200, METRICS)))
    expect(await screen.findByRole('alert')).toHaveTextContent("Your role can't do this")
    fail = false
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('list', { name: 'Key figures' })).toBeInTheDocument()
  })
})
