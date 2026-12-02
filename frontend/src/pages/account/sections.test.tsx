import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AccountDetail } from '@/api/queries'
import { meKey } from '@/auth'
import { inDays, inTimezone, shown } from '@/test/dates'
import { DocumentsTab, InteractionsTab, OverviewTab } from './sections'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const ACCOUNT: AccountDetail = {
  id: 'c1', legal_name: 'Falcon Light Steel Fabrication LLC', trading_name: 'Falcon Steel', cr_number: 'AE-123',
  country: 'AE', industry: 'Manufacturing', tier: 'MEDIUM', annual_turnover: '30000000.00', currency: 'AED',
  risk_rating: 7, kyb_status: 'VERIFIED', kyb_next_review: null, rm_id: 'u1', rm_name: 'Layla Rahman',
  ubo_threshold_pct: '25.00', owners: [], contacts: [], watch_status: 'STANDARD',
}

function doc(fileName: string, expiryDate: string) {
  return {
    id: fileName, deal_id: null, doc_type: 'TRADE_LICENSE', file_name: fileName, expiry_date: expiryDate,
    verification_status: 'VERIFIED', created_at: '2026-01-05T09:00:00Z', has_text: false,
    check_run_id: null, check_run_status: null,
  }
}

function renderTab(docs: unknown[]) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) =>
    new URL(req.url).pathname === `/api/accounts/${ACCOUNT.id}/documents` ? json(200, docs) : json(404, { detail: 'not mocked' }),
  ))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // A credit officer reads documents but doesn't upload them, so there's no upload form.
  qc.setQueryData(meKey, { id: 'u3', email: 'credit@demo.local', full_name: 'Test User', role: 'CREDIT_OFFICER', branch: null })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <DocumentsTab account={ACCOUNT} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

/** A document's row, found by its file name. */
const item = (fileName: string) => screen.getByText(new RegExp(`^${fileName} · expires`)).closest('li')!

afterEach(() => {
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
})

describe('DocumentsTab', () => {
  it('words an expiry as the accounts list does, next to the date as written, even west of UTC', async () => {
    inTimezone('America/New_York')
    renderTab([doc('lapsed.pdf', inDays(-1)), doc('today.pdf', inDays(0)), doc('tomorrow.pdf', inDays(1)), doc('later.pdf', inDays(31))])
    expect(await screen.findByText(`today.pdf · expires ${shown(0)}`)).toBeInTheDocument()
    expect(within(item('lapsed.pdf')).getByText('Expired')).toBeInTheDocument()
    expect(within(item('today.pdf')).getByText('Expires today')).toBeInTheDocument()
    expect(within(item('tomorrow.pdf')).getByText('1 day left')).toBeInTheDocument()
    expect(item('later.pdf')).not.toHaveTextContent(/Expired|Expires today|left/)
    // The same colours as the accounts list: rose once expired, amber until then.
    expect(within(item('lapsed.pdf')).getByText('Expired')).toHaveClass('bg-rose-50')
    expect(within(item('today.pdf')).getByText('Expires today')).toHaveClass('bg-amber-50')
    expect(within(item('tomorrow.pdf')).getByText('1 day left')).toHaveClass('bg-amber-50')
  })
})

function email(id: string, subject: string) {
  return {
    id, company_id: ACCOUNT.id, company_name: 'Falcon Steel', recipient: 'owner@falcon.example', subject,
    body: `Body of ${subject}`, status: 'SIMULATED', created_at: '2026-11-26T10:00:00Z', approval_item_id: 'a1',
  }
}

function renderInteractions(outbox: () => Response, entry = `/accounts/${ACCOUNT.id}?tab=interactions`) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const url = new URL(req.url)
    if (url.pathname === `/api/accounts/${ACCOUNT.id}/interactions`) return json(200, [])
    if (url.pathname === '/api/outbox' && url.searchParams.get('company_id') === ACCOUNT.id) return outbox()
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[entry]}>
        <InteractionsTab account={ACCOUNT} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('Simulated emails', () => {
  const section = () => screen.getByRole('region', { name: 'Simulated emails' })

  it('says when no email has been sent', async () => {
    renderInteractions(() => json(200, []))
    expect(await within(section()).findByText('No emails sent yet')).toBeInTheDocument()
  })

  it('lists each email as SIMULATED, with its body behind its subject', async () => {
    renderInteractions(() => json(200, [email('m1', 'Quick catch-up?')]))
    const subject = await within(section()).findByRole('button', { name: 'Quick catch-up?' })
    const row = subject.closest('li')!
    expect(within(row).getByText('SIMULATED')).toBeInTheDocument()
    expect(row).toHaveTextContent('To owner@falcon.example')
    expect(subject).toHaveAttribute('aria-expanded', 'false')
    expect(within(row).getByText('Body of Quick catch-up?')).not.toBeVisible()
    await userEvent.setup().click(subject)
    expect(subject).toHaveAttribute('aria-expanded', 'true')
    expect(within(row).getByText('Body of Quick catch-up?')).toBeVisible()
  })

  it('opens the email an approval links to', async () => {
    renderInteractions(() => json(200, [email('m1', 'First'), email('m2', 'Second')]), `/accounts/${ACCOUNT.id}?tab=interactions#outbox-m2`)
    expect(await within(section()).findByRole('button', { name: 'Second' })).toHaveAttribute('aria-expanded', 'true')
    expect(within(section()).getByRole('button', { name: 'First' })).toHaveAttribute('aria-expanded', 'false')
  })

  it('offers a retry when the outbox fails to load', async () => {
    renderInteractions(() => json(500, { detail: 'Outbox unavailable' }))
    expect(await within(section()).findByRole('alert')).toHaveTextContent('Outbox unavailable')
    expect(within(section()).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })
})

describe('OverviewTab', () => {
  const deal = {
    id: 'd9', company_id: ACCOUNT.id, company_name: 'Falcon Steel', currency: 'AED', title: 'LC line', product: 'TRADE_FINANCE_LC',
    stage: 'LEAD', requested_amount: '500000.00', probability_pct: 10, expected_close: null, owner_name: 'Layla Rahman', has_draft_cam: false,
  }

  function renderOverview(role: 'RM' | 'CREDIT_OFFICER') {
    let created = false
    vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
      const url = new URL(req.url)
      if (url.pathname === '/api/deals' && req.method === 'POST') {
        created = true
        return json(201, { ...deal, checklist: [], checklist_complete: false, allowed_stages: [] })
      }
      if (url.pathname === '/api/deals') return json(200, created ? [deal] : [])
      if (url.pathname === `/api/accounts/${ACCOUNT.id}/tasks`) return json(200, [])
      return json(404, { detail: 'not mocked' })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    qc.setQueryData(meKey, { id: 'u1', email: 'x@demo.local', full_name: 'Test User', role, branch: null })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <OverviewTab account={ACCOUNT} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  }

  it('lets an RM open a deal on the account and marks it in the pipeline', async () => {
    renderOverview('RM')
    expect(await screen.findByText('No deals for this account')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add task' })).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New deal' }))
    const dialog = screen.getByRole('dialog', { name: 'New deal' })
    await user.type(within(dialog).getByLabelText('Title'), 'LC line')
    await user.selectOptions(within(dialog).getByLabelText('Product'), 'Trade finance (LC)')
    await user.type(within(dialog).getByLabelText('Requested amount (AED)'), '500000')
    await user.click(within(dialog).getByRole('button', { name: 'Create deal' }))
    const row = (await screen.findByText('New')).closest('li')!
    expect(row).toHaveTextContent('Trade finance (LC)')
  })

  it('keeps the reviews card after the only review is recorded, so focus lands on its heading', async () => {
    const review = {
      kind: 'ANNUAL_REVIEW', company_id: ACCOUNT.id, company_name: 'Falcon Steel', currency: 'AED', facility_id: null,
      product: null, sanctioned_limit: null, due_date: '2026-11-22', days_left: -10,
      subject_key: 'review:c1:2026-11-22', proposal_state: 'NOT_PROPOSED', proposed_on: null, approval_id: null,
      open_renewal_deal_id: null, can_propose_task: false, can_start_renewal_deal: false, can_record_review: true,
    } as const
    const due: AccountDetail = { ...ACCOUNT, reviews_due: [review] }
    vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
      const url = new URL(req.url)
      if (url.pathname === `/api/accounts/${ACCOUNT.id}/credit-review`) return json(200, { ...ACCOUNT, reviews_due: [] })
      if (url.pathname === '/api/deals') return json(200, [])
      if (url.pathname === `/api/accounts/${ACCOUNT.id}/tasks`) return json(200, [])
      return json(404, { detail: 'not mocked' })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    qc.setQueryData(meKey, { id: 'u3', email: 'credit@demo.local', full_name: 'Test User', role: 'CREDIT_OFFICER', branch: null })
    const tree = (account: AccountDetail) => (
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <OverviewTab account={account} />
        </MemoryRouter>
      </QueryClientProvider>
    )
    const { rerender } = render(tree(due))
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Record annual review' }))
    const dialog = screen.getByRole('dialog', { name: 'Record the annual credit review' })
    await user.type(within(dialog).getByLabelText('What the review covered'), 'Financials and covenants reviewed for the year.')
    await user.click(within(dialog).getByRole('button', { name: 'Record review' }))
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Record annual review' })).toHaveFocus()
    // The account refetch comes back with nothing due: the card stays and takes the focus.
    rerender(tree({ ...due, reviews_due: [] }))
    const heading = screen.getByRole('heading', { name: 'Reviews and renewals due' })
    expect(screen.getByText('Nothing due in the next few weeks.')).toBeInTheDocument()
    await vi.waitFor(() => expect(heading).toHaveFocus())
  })

  it('shows no reviews card on an account with nothing due', async () => {
    renderOverview('RM')
    expect(await screen.findByText('No deals for this account')).toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Reviews and renewals due' })).not.toBeInTheDocument()
  })

  it('offers a credit officer tasks but not deals, as the server does', async () => {
    renderOverview('CREDIT_OFFICER')
    expect(await screen.findByText('No deals for this account')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add task' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'New deal' })).not.toBeInTheDocument()
  })
})
