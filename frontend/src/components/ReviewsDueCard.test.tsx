import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReviewDue } from '@/api/renewals'
import { meKey } from '@/auth'
import { whenText } from '@/lib/renewals'
import { ReviewsDueCard } from './ReviewsDueCard'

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

function finish(status: string) {
  act(() => {
    FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status }) }))
  })
}

const MATURITY: ReviewDue = {
  kind: 'MATURITY', company_id: 'c3', company_name: 'Falcon Steel', currency: 'AED', facility_id: 'f2',
  product: 'IJARA', sanctioned_limit: '150000.00', due_date: '2027-01-16', days_left: 45,
  subject_key: 'renewal:f2:2027-01-16', proposal_state: 'NOT_PROPOSED', proposed_on: null, approval_id: null,
  open_renewal_deal_id: null, can_propose_task: true, can_start_renewal_deal: true, can_record_review: false,
}

const OVERDUE: ReviewDue = {
  kind: 'ANNUAL_REVIEW', company_id: 'c1', company_name: 'Pearl Bay Foods', currency: 'BHD', facility_id: null,
  product: null, sanctioned_limit: null, due_date: '2026-11-22', days_left: -10,
  subject_key: 'review:c1:2026-11-22', proposal_state: 'NOT_PROPOSED', proposed_on: null, approval_id: null,
  open_renewal_deal_id: null, can_propose_task: true, can_start_renewal_deal: false, can_record_review: true,
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD' }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'proposal', status: 'RUNNING', company_id: 'c3', company_name: 'Falcon Steel',
  deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}

function setup(items: ReviewDue[], showCompany = true) {
  const posts: { path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      const text = await req.text()
      posts.push({ path, body: text ? JSON.parse(text) : null })
      if (path.endsWith('/renewal-deal')) return json(201, { id: 'd9', company_id: 'c3' })
      if (path.endsWith('/credit-review')) return json(200, { id: 'c1' })
      return json(202, RUN)
    }
    if (path === '/api/info') return json(200, { ...INFO, agents: { paused: [], blocked: {} } })
    if (path === '/api/agent-runs/r1') return json(200, { ...RUN, status: 'AWAITING_APPROVAL', trace: [], result: null, cited_records: [], approval_ids: ['a9'] })
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, RM)
  const tree = (list: ReviewDue[]) => <QueryClientProvider client={qc}><MemoryRouter><ReviewsDueCard items={list} showCompany={showCompany} /></MemoryRouter></QueryClientProvider>
  const { rerender } = render(tree(items))
  refresh = (list: ReviewDue[]) => rerender(tree(list))
  return posts
}

/** Re-renders the card with a refreshed list, as the parent does after a refetch. */
let refresh: (list: ReviewDue[]) => void = () => {}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

describe('the reviews and renewals card', () => {
  it('says when each item is due', () => {
    expect(whenText(45)).toBe('in 45 days')
    expect(whenText(0)).toBe('today')
    expect(whenText(-1)).toBe('overdue by 1 day')
    setup([OVERDUE, MATURITY])
    const card = screen.getByRole('region', { name: 'Reviews and renewals due' })
    const [review, renewal] = within(card).getAllByRole('listitem') as [HTMLElement, HTMLElement]
    expect(review).toHaveTextContent('Annual credit review for Pearl Bay Foods due 22 Nov 2026')
    expect(review).toHaveTextContent('overdue by 10 days')
    expect(renewal).toHaveTextContent('Ijara for Falcon Steel matures 16 Jan 2027')
    expect(renewal).toHaveTextContent('in 45 days')
    expect(within(review).getByRole('button', { name: 'Record annual review' })).toBeInTheDocument()
    expect(within(review).queryByRole('button', { name: 'Start renewal deal' })).not.toBeInTheDocument()
    expect(within(renewal).queryByRole('button', { name: 'Record annual review' })).not.toBeInTheDocument()
  })

  it('proposes a renewal pack task through the proposal dialog', async () => {
    const posts = setup([MATURITY])
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Propose task' }))
    const dialog = screen.getByRole('dialog', { name: 'Propose a renewal pack task' })
    expect(dialog).toHaveTextContent('Nothing renews by itself')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Accounts for the year are in.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toEqual({ path: '/api/facilities/f2/proposals/renewal-task', body: { note: 'Accounts for the year are in.' } })
    // A task is routine: the RM who asked may approve it, so it doesn't say someone else must.
    finish('AWAITING_APPROVAL')
    await within(dialog).findByRole('link', { name: 'Open the approval' })
    expect(dialog).toHaveTextContent("Sent for approval. The account's RM or an admin approves it.")
    expect(dialog).not.toHaveTextContent('Someone other than you')
  })

  it('returns focus to the button that opened a dialog', async () => {
    setup([OVERDUE])
    const user = userEvent.setup()
    const record = screen.getByRole('button', { name: 'Record annual review' })
    await user.click(record)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(record).toHaveFocus()

    const propose = screen.getByRole('button', { name: 'Propose task' })
    await user.click(propose)
    await user.keyboard('{Escape}')
    expect(propose).toHaveFocus()
  })

  it('moves focus to the card heading when the row goes after the dialog closes', async () => {
    setup([MATURITY])
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Propose task' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Accounts for the year are in.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    finish('AWAITING_APPROVAL')
    await user.click(await within(dialog).findByRole('button', { name: 'Close' }))
    expect(screen.getByRole('button', { name: 'Propose task' })).toHaveFocus()
    // The list refreshes: the task now waits for approval, so the button is gone.
    refresh([{ ...MATURITY, proposal_state: 'WAITING', approval_id: 'a9', can_propose_task: false }])
    expect(screen.queryByRole('button', { name: 'Propose task' })).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Reviews and renewals due' })).toHaveFocus()
  })

  it('moves focus to the card heading when a recorded review takes the row away', async () => {
    setup([OVERDUE, MATURITY])
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Record annual review' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText('What the review covered'), 'Accounts and covenants reviewed.')
    await user.click(within(dialog).getByRole('button', { name: 'Record review' }))
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    refresh([MATURITY])
    expect(screen.getByRole('heading', { name: 'Reviews and renewals due' })).toHaveFocus()
  })

  it('starts a renewal deal and links to it', async () => {
    const posts = setup([MATURITY])
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Start renewal deal' }))
    expect(await screen.findByRole('link', { name: 'Renewal deal open' })).toHaveAttribute('href', '/deals?deal=d9')
    expect(posts).toEqual([{ path: '/api/facilities/f2/renewal-deal', body: null }])
    expect(screen.queryByRole('button', { name: 'Start renewal deal' })).not.toBeInTheDocument()
    // The button went with the click: focus moves to the link that replaced it, not the page body.
    expect(screen.getByRole('link', { name: 'Renewal deal open' })).toHaveFocus()
  })

  it('records the annual review with a note', async () => {
    const posts = setup([OVERDUE], false)
    expect(screen.getByRole('listitem')).toHaveTextContent('Annual credit review due 22 Nov 2026')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Record annual review' }))
    const dialog = screen.getByRole('dialog', { name: 'Record the annual credit review' })
    const save = within(dialog).getByRole('button', { name: 'Record review' })
    expect(save).toBeDisabled()
    await user.type(within(dialog).getByLabelText('What the review covered'), 'Accounts and covenants reviewed.')
    await user.click(save)
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toEqual({ path: '/api/accounts/c1/credit-review', body: { note: 'Accounts and covenants reviewed.' } })
  })

  it('points to a waiting task and says when one was asked for', () => {
    setup([
      { ...MATURITY, proposal_state: 'WAITING', approval_id: 'a5', can_propose_task: false, open_renewal_deal_id: 'd2', can_start_renewal_deal: false },
      { ...OVERDUE, proposal_state: 'PROPOSED', proposed_on: '2026-12-01', can_propose_task: false },
    ])
    expect(screen.queryByRole('button', { name: 'Propose task' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Approvals' })).toHaveAttribute('href', '/approvals#approval-a5')
    expect(screen.getByRole('link', { name: 'Renewal deal open' })).toHaveAttribute('href', '/deals?deal=d2')
    expect(screen.getByText('Task asked for on 1 Dec 2026.')).toBeInTheDocument()
  })

  it('says when nothing is due', () => {
    setup([])
    expect(screen.getByRole('region', { name: 'Reviews and renewals due' })).toHaveTextContent('Nothing due in the next few weeks.')
  })
})
