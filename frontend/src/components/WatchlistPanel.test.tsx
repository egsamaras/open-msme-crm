import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AccountDetail } from '@/api/queries'
import { meKey } from '@/auth'
import { WatchlistPanel } from './WatchlistPanel'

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

const WATCHED: AccountDetail = {
  id: 'c7', legal_name: 'Nakheel Premium Dates Co.', trading_name: 'Nakheel Dates', cr_number: 'SA-1',
  country: 'SA', industry: 'Food', tier: 'SMALL', annual_turnover: '1.00', currency: 'SAR',
  risk_rating: 5, kyb_status: 'VERIFIED', kyb_next_review: null, rm_id: 'u1', rm_name: 'Layla Rahman',
  ubo_threshold_pct: '25.00', owners: [], contacts: [], open_proposals: [],
  watch_status: 'WATCH', watch_since: '2026-08-04', watch_review_date: '2026-12-12',
  watch_plan: 'Monthly call; review stock levels', watch_exit_blockers: [],
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }
const CREDIT = { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null }
const COMPLIANCE = { id: 'u4', email: 'compliance@demo.local', full_name: 'Noura Saleh', role: 'COMPLIANCE', branch: null }
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD' }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'proposal', status: 'RUNNING', company_id: 'c7', company_name: 'Nakheel Dates',
  deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}

let rerenderWith: (account: AccountDetail) => void = () => {}

function setup(account: AccountDetail, me: typeof RM = RM) {
  const posts: { path: string; body: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      posts.push({ path, body: await req.json() })
      return json(202, RUN)
    }
    if (path === '/api/info') return json(200, { ...INFO, agents: { paused: [], blocked: {} } })
    if (path === '/api/agent-runs/r1') return json(200, { ...RUN, trace: [], result: null, cited_records: [], approval_ids: [] })
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, me)
  const view = render(<QueryClientProvider client={qc}><MemoryRouter><WatchlistPanel account={account} /></MemoryRouter></QueryClientProvider>)
  rerenderWith = (next) => view.rerender(<QueryClientProvider client={qc}><MemoryRouter><WatchlistPanel account={next} /></MemoryRouter></QueryClientProvider>)
  return posts
}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

describe('the credit watch panel', () => {
  it('shows the entry and sends a removal request', async () => {
    const posts = setup(WATCHED)
    const panel = screen.getByRole('region', { name: 'Credit watch' })
    expect(panel).toHaveTextContent(/On the watchlist: Watch since 4 Aug 2026\. Next review 12 Dec 2026\./)
    expect(panel).toHaveTextContent('Plan: Monthly call; review stock levels')
    const user = userEvent.setup()
    await user.click(within(panel).getByRole('button', { name: 'Ask to take off the watchlist' }))
    const dialog = screen.getByRole('dialog', { name: 'Ask to take off the watchlist' })
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Two quarters back on plan.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]).toEqual({ path: '/api/accounts/c7/proposals/watchlist-exit', body: { note: 'Two quarters back on plan.' } })
  })

  it('moves focus to the panel when the buttons have become a waiting line by the time the dialog closes', async () => {
    setup(WATCHED)
    const user = userEvent.setup()
    const move = screen.getByRole('button', { name: 'Ask to move to Remedial' })
    await user.click(move)
    await user.keyboard('{Escape}')
    expect(move).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Ask to take off the watchlist' }))
    rerenderWith({ ...WATCHED, open_proposals: [{ action: 'REMOVE_FROM_WATCHLIST', subject_key: 'watch_exit:c7', run_id: 'r1', approval_id: 'a9' }] })
    expect(screen.queryByRole('button', { name: 'Ask to take off the watchlist' })).not.toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'Credit watch' })).toHaveFocus()
  })

  it('disables removal with the reason while something serious is open', () => {
    setup({ ...WATCHED, watch_exit_blockers: ['1 high or critical alert is still open; resolve it first'] })
    const button = screen.getByRole('button', { name: 'Ask to take off the watchlist' })
    expect(button).toBeDisabled()
    expect(button).toHaveAccessibleDescription(/Can't come off yet: 1 high or critical alert is still open/)
  })

  it('asks to place a standard account on the list with a plan and a review date', async () => {
    const posts = setup({ ...WATCHED, watch_status: 'STANDARD', watch_since: null, watch_review_date: null, watch_plan: null })
    const panel = screen.getByRole('region', { name: 'Credit watch' })
    expect(panel).toHaveTextContent('Credit watch: Standard.')
    const user = userEvent.setup()
    await user.click(within(panel).getByRole('button', { name: 'Ask to place on the watchlist' }))
    const dialog = screen.getByRole('dialog', { name: 'Ask to place on the watchlist' })
    await user.selectOptions(within(dialog).getByLabelText('Level'), 'REMEDIAL')
    const plan = within(dialog).getByLabelText('Action plan')
    await user.clear(plan)
    await user.type(plan, 'Weekly cash report')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'Payments are late again.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]!.path).toBe('/api/accounts/c7/proposals/watchlist')
    expect(posts[0]!.body).toMatchObject({ level: 'REMEDIAL', action_plan: 'Weekly cash report', note: 'Payments are late again.' })
    expect((posts[0]!.body as { review_date: string }).review_date).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  })

  it('points to a waiting request instead of offering another', () => {
    setup({ ...WATCHED, open_proposals: [{ action: 'REMOVE_FROM_WATCHLIST', subject_key: 'watch_exit:c7', run_id: 'r1', approval_id: 'a9' }] })
    expect(screen.queryByRole('button', { name: 'Ask to take off the watchlist' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Approvals' })).toHaveAttribute('href', '/approvals#approval-a9')
  })

  it('shows nothing to compliance on a standard account', () => {
    setup({ ...WATCHED, watch_status: 'STANDARD' }, COMPLIANCE)
    expect(screen.queryByRole('region', { name: 'Credit watch' })).not.toBeInTheDocument()
  })

  it('lets a credit officer record a review held, keeping the plan unless reworded', async () => {
    const posts = setup(WATCHED, CREDIT)
    const panel = screen.getByRole('region', { name: 'Credit watch' })
    const user = userEvent.setup()
    await user.click(within(panel).getByRole('button', { name: 'Record review' }))
    const form = within(panel).getByRole('form', { name: 'Record a watchlist review' })
    expect(within(form).getByLabelText('Action plan')).toHaveValue('Monthly call; review stock levels')
    await user.type(within(form).getByLabelText('What the review found'), 'Stock levels back to plan; sales steady.')
    await user.click(within(form).getByRole('button', { name: 'Save review' }))
    await vi.waitFor(() => expect(posts).toHaveLength(1))
    expect(posts[0]!.path).toBe('/api/accounts/c7/watchlist-review')
    expect(posts[0]!.body).toMatchObject({ note: 'Stock levels back to plan; sales steady.' })
    expect(posts[0]!.body).not.toHaveProperty('action_plan')
    expect((posts[0]!.body as { review_date: string }).review_date).toMatch(/^\d{4}-\d{2}-\d{2}$/)
  })

  it('moves focus into the review form when it opens, and back to Record review when it closes', async () => {
    setup(WATCHED, CREDIT)
    const panel = screen.getByRole('region', { name: 'Credit watch' })
    const user = userEvent.setup()
    within(panel).getByRole('button', { name: 'Record review' }).focus()
    await user.keyboard('{Enter}')
    const form = within(panel).getByRole('form', { name: 'Record a watchlist review' })
    expect(within(form).getByLabelText('Next review')).toHaveFocus()
    await user.click(within(form).getByRole('button', { name: 'Cancel' }))
    await vi.waitFor(() => expect(within(panel).getByRole('button', { name: 'Record review' })).toHaveFocus())
  })

  it('does not offer the RM a review to record', () => {
    setup(WATCHED)
    expect(screen.queryByRole('button', { name: 'Record review' })).not.toBeInTheDocument()
  })
})
