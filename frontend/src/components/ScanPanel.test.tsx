import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { meKey } from '@/auth'
import { ScanPanel } from './ScanPanel'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

class FakeEventSource extends EventTarget {
  static opened: FakeEventSource[] = []
  constructor() {
    super()
    FakeEventSource.opened.push(this)
  }
  close() {}
}

const CREDIT = { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null }
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD' }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'ews_scan', status: 'RUNNING', company_id: null, company_name: null,
  deal_id: null, triggered_by_name: 'Omar Faris', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}
const PARENT = {
  ...RUN, status: 'COMPLETED', trace: [], cited_records: [], approval_ids: [],
  result: { signals_found: 3, new_signals: 1, raised_to_high: 0, watchlist_proposals: [{ run_id: 'w1' }] },
}
const child = (id: string, agent_name: string, status: string, company_name: string) => ({
  ...RUN, id, agent_name, status, company_id: `c-${id}`, company_name,
})

/** Renders the panel; GET /api/agent-runs?parent_run_id=r1 answers with `children()` at call time. */
function setup(children: () => unknown[]) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const url = new URL(req.url)
    if (req.method === 'POST') return json(202, RUN)
    if (url.pathname === '/api/info') return json(200, { ...INFO, agents: { paused: [], blocked: {} } })
    if (url.pathname === '/api/agent-runs/r1') return json(200, PARENT)
    if (url.pathname === '/api/agent-runs' && url.searchParams.get('parent_run_id') === 'r1') return json(200, children())
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, CREDIT)
  render(<QueryClientProvider client={qc}><MemoryRouter><ScanPanel /></MemoryRouter></QueryClientProvider>)
}

async function runScan() {
  await userEvent.click(screen.getByRole('button', { name: 'Run portfolio scan' }))
  await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
  act(() => {
    FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status: 'COMPLETED' }) }))
  })
}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

describe('the portfolio scan panel', () => {
  it("doesn't claim a watchlist proposal when the queued child skipped", async () => {
    setup(() => [child('e1', 'ews_review', 'AWAITING_APPROVAL', 'Pearl Bay Foods'), child('w1', 'proposal', 'COMPLETED', 'Falcon Steel')])
    await runScan()
    const rows = await screen.findAllByRole('listitem')
    const proposal = rows.find((r) => r.textContent?.includes('Falcon Steel'))!
    expect(within(proposal).getByText('Nothing proposed')).toBeInTheDocument()
    expect(within(proposal).queryByText('Completed')).not.toBeInTheDocument()
    await screen.findByText(/3 alerts across the bank/)
    expect(screen.queryByText(/watchlist proposal.* for a credit officer to approve/)).not.toBeInTheDocument()
  })

  it('counts only watchlist children waiting for approval, once every child has settled', async () => {
    let state = 'RUNNING'
    setup(() => [child('w1', 'proposal', state, 'Falcon Steel'), child('w2', 'proposal', 'COMPLETED', 'Sadaf Build')])
    await runScan()
    await screen.findByText('Checking 1 watchlist move after the reviews…')
    expect(screen.queryByText(/for a credit officer to approve/)).not.toBeInTheDocument()
    state = 'AWAITING_APPROVAL'
    await screen.findByText('1 watchlist proposal for a credit officer to approve.', {}, { timeout: 3000 })
    expect(screen.queryByText(/Checking .* watchlist/)).not.toBeInTheDocument()
  })
})
