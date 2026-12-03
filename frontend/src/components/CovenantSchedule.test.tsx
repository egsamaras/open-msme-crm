import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { meKey } from '@/auth'
import { CovenantSchedule } from './CovenantSchedule'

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

const BREACHED = { id: 't2', test_date: '2026-09-30', value: '0.9800', status: 'BREACHED', waiver_id: null, latest: true }
const EARLIER = { id: 't1', test_date: '2026-06-30', value: null, status: 'NOT_TESTABLE', waiver_id: null, latest: false }
const ITEM = {
  covenant_key: 'DSCR>=1.25', metric: 'DSCR', operator: '>=', threshold: '1.25', frequency: 'QUARTERLY',
  next_test_date: '2026-12-31', tests: [BREACHED, EARLIER], active_waiver: null, open_proposal: null,
}
const SCHEDULE = {
  facility_id: 'f1', company_id: 'c1', product: 'TERM_LOAN', covenants: [ITEM],
  can_request_waiver: true, waiver_max_until: '2099-12-31',
}
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD', agents: { paused: [], blocked: {} } }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'proposal', status: 'RUNNING', company_id: 'c1', company_name: 'Pearl Bay Foods',
  deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}
const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }

function setup(schedule: unknown = SCHEDULE, live?: unknown[]) {
  const calls: { method: string; path: string; body?: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      calls.push({ method: 'POST', path, body: await req.json() })
      return json(202, RUN)
    }
    calls.push({ method: 'GET', path })
    if (path === '/api/info') return json(200, INFO)
    if (path === '/api/facilities/f1/covenants') return json(200, schedule)
    if (path === '/api/agent-runs/r1') return json(200, { ...RUN, status: 'AWAITING_APPROVAL', trace: [], result: null, cited_records: [], approval_ids: ['a1'] })
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, RM)
  render(<QueryClientProvider client={qc}><MemoryRouter><CovenantSchedule companyId="c1" facilityId="f1" live={live as never} /></MemoryRouter></QueryClientProvider>)
  return calls
}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

describe('CovenantSchedule', () => {
  it('lists the tests and lets the RM ask for a waiver of a breached one', async () => {
    const calls = setup()
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(section).toHaveTextContent('Tested quarterly · next test 31 Dec 2026')
    const breached = within(section).getByRole('row', { name: /30 Sept? 2026/ })
    expect(breached).toHaveTextContent('0.98')
    expect(breached).toHaveTextContent('Breached')
    expect(within(section).getByRole('row', { name: /30 Jun 2026/ })).toHaveTextContent('Waiting for accounts')

    const user = userEvent.setup()
    await user.click(within(breached).getByRole('button', { name: /^Request a waiver for the 30 Sept? 2026 test of DSCR >= 1\.25$/ }))
    const dialog = screen.getByRole('dialog', { name: 'Request a covenant waiver' })
    expect(dialog).toHaveTextContent(/DSCR >= 1\.25 breached on the test of 30 Sept? 2026/)
    const until = within(dialog).getByLabelText('Waived until')
    await user.clear(until)
    await user.type(until, '2027-03-31')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'A late contract payment cut the quarter.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    expect(calls.find((c) => c.path === '/api/covenant-tests/t2/waiver-proposal')?.body).toEqual({
      valid_until: '2027-03-31',
      note: 'A late contract payment cut the quarter.',
    })
    act(() => {
      FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status: 'AWAITING_APPROVAL' }) }))
    })
    expect(await within(dialog).findByRole('link', { name: 'Open the approval' })).toBeInTheDocument()
  })

  it('moves focus to the schedule when the waiver button has gone by the time the dialog closes', async () => {
    const schedule = { ...SCHEDULE, covenants: [ITEM] }
    setup(schedule)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: /^Request a waiver for the 30 Sept? 2026 test/ }))
    const dialog = screen.getByRole('dialog', { name: 'Request a covenant waiver' })
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'A late contract payment cut the quarter.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    // The refetch that follows shows the request waiting, so the button that opened the dialog goes.
    schedule.covenants = [{ ...ITEM, open_proposal: { action: 'REQUEST_COVENANT_WAIVER', subject_key: 'waiver:f1:DSCR>=1.25', run_id: 'r1', approval_id: 'a1' } } as never]
    act(() => {
      FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status: 'AWAITING_APPROVAL' }) }))
    })
    await vi.waitFor(() => expect(screen.queryByRole('button', { name: /^Request a waiver/ })).not.toBeInTheDocument())
    await user.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(screen.getByRole('region', { name: 'Covenant schedule' })).toHaveFocus()
  })

  it('shows a waiver in force and a request waiting, with no button', async () => {
    const waived = { ...BREACHED, status: 'WAIVED', waiver_id: 'w1' }
    const waiver = { id: 'w1', valid_from: '2026-09-30', valid_until: '2027-01-31', approved_by_name: 'Omar Faris', approval_item_id: 'a0', note: 'x' }
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, tests: [waived], active_waiver: waiver }] })
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(section).toHaveTextContent('Waived until 31 Jan 2027, approved by Omar Faris.')
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
  })

  it('points to a waiting request instead of offering a second one', async () => {
    const waiting = { action: 'REQUEST_COVENANT_WAIVER', subject_key: 'waiver:f1:DSCR>=1.25', run_id: 'r1', approval_id: 'a1' }
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, open_proposal: waiting }] })
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(within(section).getByRole('link', { name: 'Approvals' })).toHaveAttribute('href', '/approvals#approval-a1')
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
  })

  it('offers no waiver to a viewer who may not ask', async () => {
    setup({ ...SCHEDULE, can_request_waiver: false })
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(within(section).getByRole('row', { name: /30 Sept? 2026/ })).toHaveTextContent('Breached')
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
  })

  it('offers a waiver only on the latest test when an older test also breached', async () => {
    const older = { id: 't0', test_date: '2026-06-30', value: '1.0100', status: 'BREACHED', waiver_id: null, latest: false }
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, tests: [BREACHED, older] }] })
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    const june = within(section).getByRole('row', { name: /30 Jun 2026/ })
    expect(june).toHaveTextContent('Breached')
    expect(within(june).queryByRole('button')).not.toBeInTheDocument()
    expect(within(within(section).getByRole('row', { name: /30 Sept? 2026/ })).getByRole('button', { name: /^Request a waiver/ })).toBeInTheDocument()
    expect(within(section).getAllByRole('button', { name: /^Request a waiver/ })).toHaveLength(1)
  })

  it('offers no waiver for a breach from terms the facility no longer carries', async () => {
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, tests: [{ ...BREACHED, in_force: false }, EARLIER] }] })
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(within(section).getByRole('row', { name: /30 Sept? 2026/ })).toHaveTextContent('Earlier terms')
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
  })

  it('before any recorded test, says none is recorded and shows a breach on the latest accounts', async () => {
    // An upgraded database before its first scan: the schedule has no tests, the facility list still has the live result.
    const live = [{ metric: 'DSCR', operator: '>=', threshold: '1.2500', actual: '0.9100', passes: false, tested_on: '2026-09-30' }]
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, tests: [] }] }, live)
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(section).not.toHaveTextContent('No test dates have passed yet')
    expect(section).toHaveTextContent('No test recorded yet. The portfolio scan records each test after its date passes.')
    expect(section).toHaveTextContent(/On the latest accounts \(30 Sept? 2026\): actual 0\.91/)
    expect(within(section).getByText('Breach')).toBeInTheDocument()
    expect(within(section).queryByRole('table')).not.toBeInTheDocument()
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
  })

  it('shows a passing or untestable live result, and only for the matching covenant', async () => {
    const other = { ...ITEM, covenant_key: 'CURRENT_RATIO>=1.1', metric: 'CURRENT_RATIO', threshold: '1.1', tests: [] }
    const live = [
      { metric: 'DSCR', operator: '>=', threshold: '1.25', actual: '1.4000', passes: true, tested_on: '2026-09-30' },
      { metric: 'CURRENT_RATIO', operator: '>=', threshold: '1.5', actual: null, passes: null, tested_on: null },
    ]
    setup({ ...SCHEDULE, covenants: [{ ...ITEM, tests: [] }, other] }, live)
    const dscr = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(within(dscr).getByText('Pass')).toBeInTheDocument()
    const current = screen.getByRole('region', { name: 'Covenant Current ratio >= 1.1' })
    expect(current).toHaveTextContent('No test recorded yet.')
    expect(current).not.toHaveTextContent('On the latest accounts')
  })

  it('shows recorded tests rather than the live result once a test exists', async () => {
    const live = [{ metric: 'DSCR', operator: '>=', threshold: '1.25', actual: '1.4000', passes: true, tested_on: '2026-11-30' }]
    setup(SCHEDULE, live)
    const section = await screen.findByRole('region', { name: 'Covenant DSCR >= 1.25' })
    expect(section).not.toHaveTextContent('On the latest accounts')
    expect(section).not.toHaveTextContent('No test recorded yet')
  })
})
