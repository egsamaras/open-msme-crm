import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AccountDetail } from '@/api/queries'
import { meKey } from '@/auth'
import { KybFlagBanner } from './KybPanel'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

/** Stands in for the browser's EventSource: the test sends the run's final status. */
class FakeEventSource extends EventTarget {
  static opened: FakeEventSource[] = []
  closed = false
  constructor() {
    super()
    FakeEventSource.opened.push(this)
  }
  close() {
    this.closed = true
  }
}

const FLAGGED: AccountDetail = {
  id: 'c1', legal_name: 'Marina Cafe Group W.L.L.', trading_name: 'Marina Cafe', cr_number: 'QA-1',
  country: 'QA', industry: 'Food', tier: 'MICRO', annual_turnover: '1.00', currency: 'QAR',
  risk_rating: 5, kyb_status: 'FLAGGED', kyb_next_review: null, rm_id: 'u1', rm_name: 'Layla Rahman',
  ubo_threshold_pct: '25.00', owners: [], contacts: [], kyb_clear_target: 'VERIFIED', open_proposals: [],
  watch_status: 'STANDARD',
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }
const CREDIT = { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null }
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD' }
const RUN = {
  id: 'r1', thread_id: 't1', agent_name: 'proposal', status: 'RUNNING', company_id: 'c1', company_name: 'Marina Cafe',
  deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-12-02T10:00:00Z', finished_at: null,
}

let rerenderWith: (account: AccountDetail) => void = () => {}

function setup(
  account: AccountDetail,
  opts: { me?: typeof RM; blocked?: Record<string, string>; run?: Record<string, unknown>; runs?: Record<string, unknown>[] } = {},
) {
  const posts: { path: string; body: unknown }[] = []
  // `runs` gives the stored run's successive reads (the last one repeats); `run` is one read.
  const reads = [...(opts.runs ?? [opts.run ?? {}])]
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      posts.push({ path, body: await req.json() })
      return json(202, RUN)
    }
    if (path === '/api/info') return json(200, { ...INFO, agents: { paused: [], blocked: opts.blocked ?? {} } })
    if (path === '/api/agent-runs/r1') {
      const read = reads.length > 1 ? reads.shift()! : reads[0]
      return json(200, { ...RUN, trace: [], result: null, cited_records: [], approval_ids: [], ...read })
    }
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, opts.me ?? RM)
  const view = render(<QueryClientProvider client={qc}><MemoryRouter><KybFlagBanner account={account} /></MemoryRouter></QueryClientProvider>)
  rerenderWith = (next) => view.rerender(<QueryClientProvider client={qc}><MemoryRouter><KybFlagBanner account={next} /></MemoryRouter></QueryClientProvider>)
  return posts
}

beforeEach(() => {
  FakeEventSource.opened = []
  vi.stubGlobal('EventSource', FakeEventSource)
})
afterEach(() => vi.unstubAllGlobals())

function finish(status: string) {
  act(() => {
    FakeEventSource.opened[0]!.dispatchEvent(new MessageEvent('status', { data: JSON.stringify({ status }) }))
  })
}

function dropStream() {
  act(() => {
    FakeEventSource.opened[0]!.dispatchEvent(new Event('error'))
  })
}

async function openAndSend(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: 'Ask to clear the flag' }))
  const dialog = screen.getByRole('dialog')
  await user.type(within(dialog).getByLabelText(/Why, in your words/), 'The licence is valid after all.')
  await user.keyboard('{Tab}{Tab}')
  expect(within(dialog).getByRole('button', { name: 'Send for approval' })).toHaveFocus()
  await user.keyboard('{Enter}')
  await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
  return dialog
}

describe('asking to clear a KYB flag', () => {
  it('sends the note, then says it went for approval and links to the card', async () => {
    const posts = setup(FLAGGED, { run: { status: 'AWAITING_APPROVAL', approval_ids: ['a1'] } })
    const user = userEvent.setup()
    expect(screen.getByRole('region', { name: 'KYB flag' })).toHaveTextContent('It would move to Verified')
    await user.click(screen.getByRole('button', { name: 'Ask to clear the flag' }))
    const dialog = screen.getByRole('dialog', { name: 'Ask to clear the KYB flag' })
    expect(dialog).toHaveTextContent('Will move to Verified')
    const send = within(dialog).getByRole('button', { name: 'Send for approval' })
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'too short')
    expect(send).toBeDisabled()
    await user.type(within(dialog).getByLabelText(/Why, in your words/), ': the original licence was sent again.')
    await user.click(send)
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    expect(posts).toEqual([
      { path: '/api/accounts/c1/proposals/clear-kyb-flag', body: { note: 'too short: the original licence was sent again.' } },
    ])
    finish('AWAITING_APPROVAL')
    const link = await within(dialog).findByRole('link', { name: 'Open the approval' })
    await vi.waitFor(() => expect(link).toHaveAttribute('href', '/approvals#approval-a1'))
    expect(dialog).toHaveTextContent('Someone other than you must approve it.')
  })

  it('says the flag stays and offers no request while an owner has a confirmed screening hit', () => {
    const hit = { id: 'o1', full_name: 'Yousef Darwish', is_ubo: true, nationality: null, ownership_pct: '60.00', pep_status: 'CLEAR', sanctions_status: 'HIT' } as const
    setup({ ...FLAGGED, owners: [hit] })
    const banner = screen.getByRole('region', { name: 'KYB flag' })
    expect(banner).toHaveTextContent('The flag stays while an owner has a confirmed screening hit.')
    expect(banner).not.toHaveTextContent('It would move to')
    expect(screen.queryByRole('button', { name: 'Ask to clear the flag' })).not.toBeInTheDocument()
  })

  it('treats a confirmed PEP hit the same way', () => {
    const hit = { id: 'o1', full_name: 'Yousef Darwish', is_ubo: true, nationality: null, ownership_pct: '60.00', pep_status: 'HIT', sanctions_status: 'CLEAR' } as const
    setup({ ...FLAGGED, owners: [hit] })
    expect(screen.getByRole('region', { name: 'KYB flag' })).toHaveTextContent('The flag stays while an owner has a confirmed screening hit.')
    expect(screen.queryByRole('button', { name: 'Ask to clear the flag' })).not.toBeInTheDocument()
  })

  it('returns focus to the button, or to the banner once the button has become a waiting line', async () => {
    setup(FLAGGED)
    const user = userEvent.setup()
    const ask = screen.getByRole('button', { name: 'Ask to clear the flag' })
    await user.click(ask)
    await user.keyboard('{Escape}')
    expect(ask).toHaveFocus()

    await user.click(ask)
    // The account refetches while the dialog is open: the request now waits, so the button goes.
    rerenderWith({ ...FLAGGED, open_proposals: [{ action: 'CLEAR_KYB_FLAG', subject_key: 'kyb_clear:c1', run_id: 'r1', approval_id: 'a1' }] })
    expect(screen.queryByRole('button', { name: 'Ask to clear the flag' })).not.toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('region', { name: 'KYB flag' })).toHaveFocus()
  })

  it('says why nothing was proposed when the flag went meanwhile', async () => {
    setup(FLAGGED, { run: { status: 'COMPLETED', result: { skipped: 'The account is not flagged' } } })
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Ask to clear the flag' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'The licence is valid after all.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    finish('COMPLETED')
    expect(await within(dialog).findByText('Nothing was proposed: The account is not flagged.')).toBeInTheDocument()
  })

  it('offers a retry when the draft fails', async () => {
    setup(FLAGGED, { run: { status: 'FAILED' } })
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Ask to clear the flag' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'The licence is valid after all.')
    await user.click(within(dialog).getByRole('button', { name: 'Send for approval' }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    finish('FAILED')
    await user.click(await within(dialog).findByRole('button', { name: 'Try again' }))
    expect(within(dialog).getByRole('button', { name: 'Send for approval' })).toBeEnabled()
  })

  it('disables sending while the drafter is paused, with the reason', async () => {
    const why = 'Proposal drafter is paused: Prompt under review'
    const posts = setup(FLAGGED, { blocked: { proposal: why } })
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Ask to clear the flag' }))
    const dialog = screen.getByRole('dialog')
    await user.type(within(dialog).getByLabelText(/Why, in your words/), 'The licence is valid after all.')
    const send = within(dialog).getByRole('button', { name: 'Send for approval' })
    await vi.waitFor(() => expect(send).toBeDisabled())
    expect(send).toHaveAccessibleDescription(why)
    expect(posts).toEqual([])
  })

  it('points to the waiting request instead of offering a second one', () => {
    setup({ ...FLAGGED, open_proposals: [{ action: 'CLEAR_KYB_FLAG', subject_key: 'kyb_flag:c1', run_id: 'r1', approval_id: 'a1' }] })
    expect(screen.queryByRole('button', { name: 'Ask to clear the flag' })).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Approvals' })).toHaveAttribute('href', '/approvals#approval-a1')
  })

  it('shows no button to a credit officer, and nothing on an account that is not flagged', () => {
    setup(FLAGGED, { me: CREDIT })
    expect(screen.getByRole('region', { name: 'KYB flag' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Ask to clear the flag' })).not.toBeInTheDocument()
  })

  it('renders nothing for an account that is not flagged', () => {
    setup({ ...FLAGGED, kyb_status: 'VERIFIED', kyb_clear_target: null })
    expect(screen.queryByRole('region', { name: 'KYB flag' })).not.toBeInTheDocument()
  })

  it('keeps focus in the dialog after sending, so Escape still closes it', async () => {
    setup(FLAGGED)
    const user = userEvent.setup()
    const dialog = await openAndSend(user)
    expect(within(dialog).getByText('Drafting the rationale for the reviewer…')).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Close' })).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('puts focus back on the note after Try again', async () => {
    setup(FLAGGED, { run: { status: 'FAILED' } })
    const user = userEvent.setup()
    const dialog = await openAndSend(user)
    finish('FAILED')
    await user.click(await within(dialog).findByRole('button', { name: 'Try again' }))
    expect(within(dialog).getByLabelText(/Why, in your words/)).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('keeps drafting when the stream drops while the run goes on, then says it went for approval', async () => {
    setup(FLAGGED, { runs: [{ status: 'RUNNING' }, { status: 'AWAITING_APPROVAL', approval_ids: ['a1'] }] })
    const user = userEvent.setup()
    const dialog = await openAndSend(user)
    dropStream()
    expect(within(dialog).queryByText(/The draft failed/)).not.toBeInTheDocument()
    expect(within(dialog).getByText('Drafting the rationale for the reviewer…')).toBeInTheDocument()
    // The stored run is polled until it stops running.
    const link = await within(dialog).findByRole('link', { name: 'Open the approval' }, { timeout: 4000 })
    expect(link).toHaveAttribute('href', '/approvals#approval-a1')
    expect(within(dialog).queryByText(/The draft failed/)).not.toBeInTheDocument()
  })

  it('says the draft failed when the stream drops and the stored run failed', async () => {
    setup(FLAGGED, { run: { status: 'FAILED' } })
    const user = userEvent.setup()
    const dialog = await openAndSend(user)
    dropStream()
    expect(await within(dialog).findByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })
})
