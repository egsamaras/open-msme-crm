import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { meKey } from '@/auth'
import { ScreeningPanel } from './ScreeningPanel'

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

const RESULT = {
  id: 's1', company_id: 'c1', owner_id: 'o1', owner_name: 'Yousef Darwish', ownership_pct: '60.00',
  list_type: 'SANCTIONS', entry_id: 'FTL-S-001', entry_name: 'Yousef Darweesh', score: '92.31',
  matched_fields: { name: 'Youssef Darwich', name_score: '92.31', country: 'same' },
  status: 'POSSIBLE_MATCH', screened_at: '2026-12-01T09:00:00Z', resolved_by_name: null, resolved_at: null,
  approval_item_id: null, open_proposal: null,
}
const OVERVIEW = { list_label: 'Fictional test list', match_score: '85', owners: [], results: [RESULT] }

const USERS = {
  COMPLIANCE: { id: 'u4', email: 'compliance@demo.local', full_name: 'Noura Saleh', role: 'COMPLIANCE', branch: null },
  CREDIT_OFFICER: { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null },
  RM: { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null },
}
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD', agents: { paused: [], blocked: {} } }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'proposal', status: 'RUNNING', company_id: 'c1', company_name: 'Oasis Clinics',
  deal_id: null, triggered_by_name: 'Noura Saleh', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}

function setup(role: keyof typeof USERS, overview: unknown = OVERVIEW) {
  const calls: { method: string; path: string; body?: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      const body = path.endsWith('/proposal') ? await req.json() : undefined
      calls.push({ method: 'POST', path, body })
      return path.endsWith('/proposal') ? json(202, RUN) : json(200, overview)
    }
    calls.push({ method: 'GET', path })
    if (path === '/api/info') return json(200, INFO)
    if (path === '/api/accounts/c1/screening') return json(200, overview)
    if (path === '/api/agent-runs/r1') return json(200, { ...RUN, status: 'AWAITING_APPROVAL', trace: [], result: null, cited_records: [], approval_ids: ['a1'] })
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, USERS[role])
  render(<QueryClientProvider client={qc}><MemoryRouter><ScreeningPanel companyId="c1" /></MemoryRouter></QueryClientProvider>)
  return calls
}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

describe('ScreeningPanel', () => {
  it('lets compliance screen again and ask for a decision on a match', async () => {
    const calls = setup('COMPLIANCE')
    const panel = await screen.findByRole('region', { name: 'Owner screening' })
    const row = await within(panel).findByRole('row', { name: /Yousef Darwish/ })
    expect(panel).toHaveTextContent('fictional test list')
    expect(row).toHaveTextContent('Sanctions: Yousef Darweesh')
    expect(row).toHaveTextContent('92.31')
    expect(row).toHaveTextContent('Possible match')

    const user = userEvent.setup()
    await user.click(within(panel).getByRole('button', { name: 'Run screening' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST' && c.path === '/api/accounts/c1/screening')).toBe(true))

    await user.click(within(row).getByRole('button', { name: 'Ask for a decision on Yousef Darwish' }))
    const dialog = screen.getByRole('dialog', { name: 'Ask for a screening decision' })
    await user.click(within(dialog).getByRole('radio', { name: 'True match' }))
    expect(dialog).toHaveTextContent('flags the account')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Passport number matches the entry.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    expect(calls.find((c) => c.path === '/api/screening-results/s1/proposal')?.body).toEqual({
      decision: 'TRUE_MATCH',
      note: 'Passport number matches the entry.',
    })
    act(() => {
      FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status: 'AWAITING_APPROVAL' }) }))
    })
    expect(await within(dialog).findByRole('link', { name: 'Open the approval' })).toBeInTheDocument()
  })

  it('moves focus to the panel heading when the decision button has gone by the time the dialog closes', async () => {
    const overview = { ...OVERVIEW, results: [RESULT] }
    setup('COMPLIANCE', overview)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Ask for a decision on Yousef Darwish' }))
    const dialog = screen.getByRole('dialog', { name: 'Ask for a screening decision' })
    await user.click(within(dialog).getByRole('radio', { name: 'True match' }))
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Passport number matches the entry.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    overview.results = [{ ...RESULT, open_proposal: { action: 'RESOLVE_SCREENING_HIT', subject_key: 'screening:s1', run_id: 'r1', approval_id: 'a1' } } as never]
    act(() => {
      FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status: 'AWAITING_APPROVAL' }) }))
    })
    await vi.waitFor(() => expect(screen.queryByRole('button', { name: /Ask for a decision/ })).not.toBeInTheDocument())
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(screen.getByRole('heading', { name: 'Owner screening' })).toHaveFocus()
  })

  it('shows a credit officer the matches but no actions', async () => {
    setup('CREDIT_OFFICER')
    const panel = await screen.findByRole('region', { name: 'Owner screening' })
    await within(panel).findByRole('row', { name: /Yousef Darwish/ })
    expect(within(panel).queryByRole('button')).not.toBeInTheDocument()
  })

  it('points to a decision already waiting', async () => {
    setup('COMPLIANCE', { ...OVERVIEW, results: [{ ...RESULT, open_proposal: { action: 'RESOLVE_SCREENING_HIT', subject_key: 'screening:s1', run_id: 'r1', approval_id: 'a1' } }] })
    const row = await screen.findByRole('row', { name: /Yousef Darwish/ })
    expect(within(row).getByRole('link', { name: 'Approvals' })).toHaveAttribute('href', '/approvals#approval-a1')
    expect(within(row).queryByRole('button', { name: /Ask for a decision/ })).not.toBeInTheDocument()
  })

  it('renders nothing for an RM and asks the server for nothing', () => {
    const calls = setup('RM')
    expect(screen.queryByRole('region', { name: 'Owner screening' })).not.toBeInTheDocument()
    expect(calls.filter((c) => c.path.includes('screening'))).toEqual([])
  })
})
