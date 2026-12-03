import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DealDetail } from '@/api/queries'
import { meKey } from '@/auth'
import { CreditDecisionPanel } from './CreditDecisionPanel'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const USERS = {
  CREDIT_OFFICER: { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null },
  RM: { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null },
  COMPLIANCE: { id: 'u4', email: 'compliance@demo.local', full_name: 'Noura Saleh', role: 'COMPLIANCE', branch: null },
}

const DEAL = {
  id: 'd1', company_id: 'c1', company_name: 'Sadaf Build', currency: 'OMR', title: 'Sadaf — Murabaha',
  product: 'MURABAHA', stage: 'APPROVAL', requested_amount: '250000.00', probability_pct: 80,
  expected_close: '2026-12-20', owner_name: 'Layla Rahman', has_draft_cam: false, checklist: [],
  checklist_complete: true, allowed_stages: [], blockers: [], decision: null, decision_blockers: [], booking_blockers: [],
} as unknown as DealDetail

const DECISION = {
  id: 'cd1', outcome: 'APPROVED_WITH_CONDITIONS', approved_amount: '250000.00', tenor_months: 36, rate_pct: '6.7500',
  covenants: [{ metric: 'DSCR', operator: '>=', threshold: '1.25', frequency: 'QUARTERLY' }],
  note: 'Approved on the memo.', decided_by_name: 'Omar Faris', decided_at: '2026-12-02T10:00:00Z', facility_id: null,
  conditions: [{ id: 'k1', text: 'Signed board resolution', status: 'OPEN', met_by_name: null, met_at: null, met_note: null }],
}

function setup(role: keyof typeof USERS, deal: DealDetail, reply: unknown = deal) {
  const calls: { method: string; path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    calls.push({ method: req.method, path, body: req.method === 'GET' ? undefined : await req.json() })
    return json(req.method === 'POST' && path.endsWith('/decision') ? 201 : 200, reply)
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, USERS[role])
  render(<QueryClientProvider client={qc}><MemoryRouter><CreditDecisionPanel deal={deal} /></MemoryRouter></QueryClientProvider>)
  return calls
}

/** The drawer reads the deal from the query cache, so a saved mutation re-renders the panel. */
function CachedPanel({ initial, saved }: { initial: DealDetail; saved: DealDetail }) {
  // A refetch after the save returns the saved deal, as the server would.
  const q = useQuery({ queryKey: ['deals', initial.id], queryFn: () => saved, initialData: initial, staleTime: Infinity })
  return <CreditDecisionPanel deal={q.data} />
}

function setupCached(role: keyof typeof USERS, deal: DealDetail, reply: DealDetail) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => json(req.method === 'POST' && req.url.endsWith('/decision') ? 201 : 200, reply)))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, USERS[role])
  render(<QueryClientProvider client={qc}><MemoryRouter><CachedPanel initial={deal} saved={reply} /></MemoryRouter></QueryClientProvider>)
}

const heading = () => screen.getByRole('heading', { name: 'Credit decision' })

afterEach(() => vi.unstubAllGlobals())

describe('CreditDecisionPanel', () => {
  it('lets a credit officer record an approval with a condition and a covenant', async () => {
    const calls = setup('CREDIT_OFFICER', DEAL)
    const user = userEvent.setup()
    const form = screen.getByRole('form', { name: 'Record the credit decision' })
    await user.selectOptions(within(form).getByLabelText('Outcome'), 'APPROVED_WITH_CONDITIONS')
    await user.clear(within(form).getByLabelText('Approved amount (OMR)'))
    await user.type(within(form).getByLabelText('Approved amount (OMR)'), '200000')
    await user.type(within(form).getByLabelText('Rate (%)'), '6.75')
    await user.type(within(form).getByLabelText('Conditions precedent (one per line)'), 'Signed board resolution{Enter} {Enter}Insurance assigned')
    await user.click(within(form).getByRole('button', { name: 'Add covenant' }))
    await user.selectOptions(within(form).getByLabelText('Covenant 1 frequency'), 'ANNUAL')
    await user.type(within(form).getByLabelText('Decision note'), 'Cash flow covers the new debt service.')
    await user.click(within(form).getByRole('button', { name: 'Record decision' }))

    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    expect(calls.find((c) => c.method === 'POST')).toEqual({
      method: 'POST',
      path: '/api/deals/d1/decision',
      body: {
        outcome: 'APPROVED_WITH_CONDITIONS',
        note: 'Cash flow covers the new debt service.',
        approved_amount: '200000',
        tenor_months: 36,
        rate_pct: '6.75',
        conditions: ['Signed board resolution', 'Insurance assigned'],
        covenants: [{ metric: 'DSCR', operator: '>=', threshold: '1.25', frequency: 'ANNUAL' }],
      },
    })
  })

  it('sends a decline with no terms', async () => {
    const calls = setup('CREDIT_OFFICER', DEAL)
    const user = userEvent.setup()
    await user.selectOptions(screen.getByLabelText('Outcome'), 'DECLINED')
    expect(screen.queryByLabelText('Rate (%)')).not.toBeInTheDocument()
    expect(screen.getByText('A decline moves the deal to Lost.')).toBeInTheDocument()
    await user.type(screen.getByLabelText('Decision note'), 'Debt service not covered.')
    await user.click(screen.getByRole('button', { name: 'Record decision' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    expect(calls.find((c) => c.method === 'POST')?.body).toEqual({ outcome: 'DECLINED', note: 'Debt service not covered.' })
  })

  it('tells others the decision is waiting', () => {
    setup('RM', { ...DEAL, decision_blockers: ['Only a credit officer or an admin records the credit decision'] })
    expect(screen.queryByRole('form', { name: 'Record the credit decision' })).not.toBeInTheDocument()
    expect(screen.getByText('Waiting for a credit officer to record the decision.')).toBeInTheDocument()
  })

  it('tells a credit officer the separation-of-duties rule that keeps them from deciding', () => {
    const why = "The person who drafted this deal's credit memo can't record its credit decision"
    setup('CREDIT_OFFICER', { ...DEAL, decision_blockers: [why] })
    expect(screen.queryByRole('form', { name: 'Record the credit decision' })).not.toBeInTheDocument()
    expect(screen.queryByText('Waiting for a credit officer to record the decision.')).not.toBeInTheDocument()
    const reasons = screen.getByRole('list', { name: "Why you can't record this decision" })
    expect(within(reasons).getByRole('listitem')).toHaveTextContent(`${why}.`)
    expect(screen.getByText('Another credit officer records it.')).toBeInTheDocument()
  })

  it('lets the RM mark a condition met; booking stays blocked and is for credit only', async () => {
    const deal = { ...DEAL, decision: DECISION, booking_blockers: ['1 condition precedent still open'] } as unknown as DealDetail
    const calls = setup('RM', deal)
    const panel = screen.getByRole('region', { name: 'Credit decision' })
    expect(panel).toHaveTextContent('Approved with conditions')
    expect(panel).toHaveTextContent('DSCR >= 1.25 · Quarterly')
    expect(panel).toHaveTextContent('1 condition precedent still open')
    expect(screen.queryByRole('button', { name: 'Book facility' })).not.toBeInTheDocument()

    const user = userEvent.setup()
    await user.type(screen.getByLabelText('How it was met: Signed board resolution'), 'Resolution received.')
    await user.click(screen.getByRole('button', { name: 'Mark met' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'PATCH')).toBe(true))
    expect(calls.find((c) => c.method === 'PATCH')).toEqual({
      method: 'PATCH', path: '/api/deals/d1/conditions/k1', body: { note: 'Resolution received.' },
    })
  })

  it('shows compliance no condition or booking controls', () => {
    setup('COMPLIANCE', { ...DEAL, decision: DECISION, booking_blockers: ['1 condition precedent still open'] } as unknown as DealDetail)
    expect(screen.queryByRole('button', { name: 'Mark met' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Book facility' })).not.toBeInTheDocument()
  })

  it('disables Book while something blocks it, and books when clear', async () => {
    const met = { ...DECISION, conditions: [{ ...DECISION.conditions[0], status: 'MET', met_by_name: 'Layla Rahman', met_at: '2026-12-02T11:00:00Z', met_note: 'Received.' }] }
    const blocked = { ...DEAL, decision: met, booking_blockers: ['The account\'s KYB is flagged'] } as unknown as DealDetail
    setup('CREDIT_OFFICER', blocked)
    expect(screen.getByRole('button', { name: 'Book facility' })).toBeDisabled()
    vi.unstubAllGlobals()
    document.body.innerHTML = ''

    const ready = { ...DEAL, decision: met, booking_blockers: [] } as unknown as DealDetail
    const calls = setup('CREDIT_OFFICER', ready)
    expect(screen.getByText(/Ready to book/)).toBeInTheDocument()
    const user = userEvent.setup()
    await user.clear(screen.getByLabelText('First drawdown (OMR)'))
    await user.type(screen.getByLabelText('First drawdown (OMR)'), '5000')
    await user.click(screen.getByRole('button', { name: 'Book facility' }))
    await vi.waitFor(() => expect(calls.some((c) => c.path === '/api/deals/d1/book')).toBe(true))
    expect(calls.find((c) => c.path === '/api/deals/d1/book')?.body).toEqual({ initial_drawdown: '5000' })
  })

  it('links to the facilities once booked, and hides itself before Approval', () => {
    setup('RM', { ...DEAL, stage: 'DISBURSED', decision: { ...DECISION, facility_id: 'f1' } } as unknown as DealDetail)
    expect(screen.getByRole('link', { name: "Open the account's facilities" })).toHaveAttribute('href', '/accounts/c1?tab=facilities')
    vi.unstubAllGlobals()
    document.body.innerHTML = ''
    setup('CREDIT_OFFICER', { ...DEAL, stage: 'CREDIT_UNDERWRITING' } as unknown as DealDetail)
    expect(screen.queryByRole('region', { name: 'Credit decision' })).not.toBeInTheDocument()
  })
  it('books a renewal deal in place, with no first drawdown', async () => {
    const decided = { ...DECISION, outcome: 'APPROVED', conditions: [] }
    const renewal = { ...DEAL, renews_facility_id: 'f2', decision: decided, booking_blockers: [] } as unknown as DealDetail
    const calls = setup('CREDIT_OFFICER', renewal)
    expect(screen.getByText(/This is a renewal: booking updates the existing facility/)).toBeInTheDocument()
    expect(screen.queryByLabelText(/First drawdown/)).not.toBeInTheDocument()
    await userEvent.setup().click(screen.getByRole('button', { name: 'Book the renewal' }))
    await vi.waitFor(() => expect(calls.some((c) => c.path === '/api/deals/d1/book')).toBe(true))
    expect(calls.find((c) => c.path === '/api/deals/d1/book')?.body).toEqual({ initial_drawdown: '0' })
  })

  it('starts a renewal decision from the covenants the facility carries', async () => {
    const renewal = {
      ...DEAL, renews_facility_id: 'f2',
      renewed_covenants: [{ metric: 'DEBT_TO_EQUITY', operator: '<=', threshold: '3.00', frequency: 'ANNUAL' }],
    } as unknown as DealDetail
    const calls = setup('CREDIT_OFFICER', renewal)
    const user = userEvent.setup()
    const form = screen.getByRole('form', { name: 'Record the credit decision' })
    expect(within(form).getByLabelText('Covenant 1 metric')).toHaveValue('DEBT_TO_EQUITY')
    expect(within(form).getByLabelText('Covenant 1 threshold')).toHaveValue('3.00')
    await user.type(within(form).getByLabelText('Rate (%)'), '6.5')
    await user.type(within(form).getByLabelText('Decision note'), 'Renewed on the same terms.')
    await user.click(within(form).getByRole('button', { name: 'Record decision' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    const posted = calls.find((c) => c.method === 'POST')!.body as { covenants: unknown }
    expect(posted.covenants).toEqual([
      { metric: 'DEBT_TO_EQUITY', operator: '<=', threshold: '3.00', frequency: 'ANNUAL' },
    ])
  })

  it("shows a renewal's drawn amount under the approved amount and marks a lower limit", async () => {
    const renewal = { ...DEAL, renews_facility_id: 'f2', requested_amount: '150000.00', renewed_utilized_amount: '180000.00' } as unknown as DealDetail
    setup('CREDIT_OFFICER', renewal)
    const user = userEvent.setup()
    const form = screen.getByRole('form', { name: 'Record the credit decision' })
    const amount = within(form).getByLabelText('Approved amount (OMR)')
    expect(amount).toHaveAccessibleDescription(/Drawn now: OMR\s?180,000; the renewed limit must be at least this\./)
    expect(amount).toHaveAttribute('aria-invalid', 'true')
    await user.clear(amount)
    await user.type(amount, '180000')
    expect(amount).not.toHaveAttribute('aria-invalid')
    expect(within(form).getByRole('button', { name: 'Record decision' })).toBeEnabled()
  })

  it('shows no drawn amount on a new deal', () => {
    setup('CREDIT_OFFICER', { ...DEAL, renewed_utilized_amount: '180000.00' } as unknown as DealDetail)
    const form = screen.getByRole('form', { name: 'Record the credit decision' })
    expect(form).not.toHaveTextContent('Drawn now')
    expect(within(form).getByLabelText('Approved amount (OMR)')).not.toHaveAccessibleDescription()
  })

  it('keeps focus in the form when a covenant row is removed', async () => {
    const renewal = {
      ...DEAL, renews_facility_id: 'f2', renewed_utilized_amount: '0.00',
      renewed_covenants: [
        { metric: 'DEBT_TO_EQUITY', operator: '<=', threshold: '3.00', frequency: 'ANNUAL' },
        { metric: 'CURRENT_RATIO', operator: '>=', threshold: '1.20', frequency: 'QUARTERLY' },
      ],
    } as unknown as DealDetail
    setup('CREDIT_OFFICER', renewal)
    const user = userEvent.setup()
    const form = screen.getByRole('form', { name: 'Record the credit decision' })
    await user.click(within(form).getByRole('button', { name: 'Remove covenant 1' }))
    // The row that took its place: the current ratio covenant, now row 1.
    expect(within(form).getByLabelText('Covenant 1 metric')).toHaveValue('CURRENT_RATIO')
    expect(within(form).getByLabelText('Covenant 1 metric')).toHaveFocus()
    await user.click(within(form).getByRole('button', { name: 'Remove covenant 1' }))
    expect(within(form).getByRole('button', { name: 'Add covenant' })).toHaveFocus()
  })

  it('makes the officer confirm the covenants a renewal removes, and sends them', async () => {
    const decided = { ...DECISION, outcome: 'APPROVED', conditions: [], covenants: [] }
    const renewal = {
      ...DEAL, renews_facility_id: 'f2', decision: decided, booking_blockers: [], covenants_dropped_on_booking: ['DSCR>=1.25', 'DEBT_TO_EBITDA<=3.5'],
    } as unknown as DealDetail
    const calls = setup('CREDIT_OFFICER', renewal)
    const group = screen.getByRole('group', { name: 'Covenants removed or re-termed on booking' })
    expect(within(group).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['DSCR >= 1.25', 'Debt to EBITDA <= 3.5'])
    expect(group).not.toHaveTextContent('DEBT_TO_EBITDA')
    const book = screen.getByRole('button', { name: 'Book the renewal' })
    expect(book).toBeDisabled()
    const user = userEvent.setup()
    await user.click(within(group).getByLabelText('Remove or re-term these covenants when booking'))
    expect(book).toBeEnabled()
    await user.click(book)
    await vi.waitFor(() => expect(calls.some((c) => c.path === '/api/deals/d1/book')).toBe(true))
    expect(calls.find((c) => c.path === '/api/deals/d1/book')?.body).toEqual({ initial_drawdown: '0', drop_covenants: ['DSCR>=1.25', 'DEBT_TO_EBITDA<=3.5'] })
  })

  it('keeps focus in the panel when the recorded decision replaces the form', async () => {
    const decided = { ...DEAL, decision: { ...DECISION, outcome: 'APPROVED', conditions: [] }, booking_blockers: ['Something blocks it'] } as unknown as DealDetail
    setupCached('CREDIT_OFFICER', DEAL, decided)
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('Rate (%)'), '6.75')
    await user.type(screen.getByLabelText('Decision note'), 'Cash flow covers the new debt service.')
    await user.click(screen.getByRole('button', { name: 'Record decision' }))
    await vi.waitFor(() => expect(screen.queryByRole('form', { name: 'Record the credit decision' })).not.toBeInTheDocument())
    expect(heading()).toHaveFocus()
  })

  it('keeps focus in the panel when marking a condition met removes its form', async () => {
    const open = { ...DEAL, decision: DECISION, booking_blockers: ['1 condition precedent still open'] } as unknown as DealDetail
    const met = { ...open, decision: { ...DECISION, conditions: [{ ...DECISION.conditions[0], status: 'MET', met_by_name: 'Layla Rahman', met_at: '2026-12-02T11:00:00Z', met_note: 'Received.' }] } } as unknown as DealDetail
    setupCached('RM', open, met)
    const user = userEvent.setup()
    await user.type(screen.getByLabelText('How it was met: Signed board resolution'), 'Resolution received.')
    await user.click(screen.getByRole('button', { name: 'Mark met' }))
    await vi.waitFor(() => expect(screen.queryByRole('button', { name: 'Mark met' })).not.toBeInTheDocument())
    expect(heading()).toHaveFocus()
  })

  it('keeps focus in the panel when booking replaces the form', async () => {
    const decided = { ...DECISION, outcome: 'APPROVED', conditions: [] }
    const ready = { ...DEAL, decision: decided, booking_blockers: [] } as unknown as DealDetail
    const booked = { ...ready, stage: 'DISBURSED', decision: { ...decided, facility_id: 'f1' } } as unknown as DealDetail
    setupCached('CREDIT_OFFICER', ready, booked)
    await userEvent.setup().click(screen.getByRole('button', { name: 'Book facility' }))
    await vi.waitFor(() => expect(screen.getByText(/Facility booked\./)).toBeInTheDocument())
    expect(heading()).toHaveFocus()
  })
})
