import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import App from './App'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }
const RM2 = { id: 'u2', email: 'rm2@demo.local', full_name: 'Yusuf Darwish', role: 'RM', branch: null }
const CREDIT = { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null }
/** The kill switch is off: no agent paused. */
const RUNNING = { paused: [], blocked: {} }
const DEV_INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD', agents: RUNNING }

/** A pending escalation; the RM can't review it (four-eyes), the credit officer can. */
function escalation(reviewer: 'rm' | 'credit') {
  return {
    id: 'a1', action_type: 'ESCALATE_EWS', status: 'PENDING', proposed_payload: { summary: 'Cash flow fell', rm_task_title: 'Call the owner' },
    edited_payload: null, company_id: 'c2', company_name: 'Dunes Freight', initiator_id: 'u1', initiator_name: 'Layla Rahman',
    reviewer_name: null, review_note: null, created_at: '2026-11-26T10:00:00Z', resolved_at: null,
    required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true,
    can_review: reviewer === 'credit', review_blocker: reviewer === 'credit' ? null : 'Needs a credit officer to review.',
    reviewer_role: 'CREDIT_OFFICER', suggested_reviewer: reviewer === 'credit' ? null : { id: CREDIT.id, full_name: CREDIT.full_name, role: CREDIT.role },
    outcome: null, outbox_message_id: null,
    run: { id: 'r1', thread_id: 't1', agent_name: 'ews_review', status: 'AWAITING_APPROVAL', company_id: 'c2', company_name: 'Dunes Freight', deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-11-26T10:00:00Z', finished_at: null },
  }
}
const ACCOUNT = {
  id: 'c1', legal_name: 'Falcon Light Steel Fabrication LLC', trading_name: 'Falcon Steel',
  cr_number: 'AE-123', country: 'AE', industry: 'Manufacturing', tier: 'MEDIUM', currency: 'AED',
  annual_turnover: '30000000.00', risk_rating: 7, kyb_status: 'VERIFIED', kyb_next_review: null,
  rm_name: 'Layla Rahman', total_limit: '1000000.00', total_utilized: '950000.00', open_ews: 0,
}

/** Stands in for the browser's EventSource: the test sends the run's events and sees it closed. */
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

function renderApp(routes: Record<string, () => Response | Promise<Response>>) {
  vi.stubGlobal('fetch', vi.fn(async (input: Request) => {
    const path = new URL(input.url).pathname
    const handler = routes[`${input.method} ${path}`]
    return handler ? handler() : json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}><App /></QueryClientProvider>)
}

afterEach(() => {
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

describe('App', () => {
  it('shows the sign-in form when signed out, and signs in', async () => {
    let signedIn = false
    renderApp({
      'GET /api/auth/session': () => json(200, { user: signedIn ? RM : null }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'POST /api/auth/login': () => { signedIn = true; return json(200, RM) },
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Password'), 'demo1234')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Good day, Layla')).toBeInTheDocument()
    expect(screen.getByText('AI: mock mode')).toBeInTheDocument()
    expect(await screen.findByText('Across 1 GCC market')).toBeInTheDocument()
    // Compliance-only navigation is hidden for an RM.
    expect(screen.queryByRole('link', { name: /audit trail/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Governance' })).not.toBeInTheDocument()
  })

  it('shows the app version and build at the foot of the sidebar', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, { version: '0.1.0', git_sha: 'abcdef012345', environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    expect(await screen.findByText('v0.1.0 · abcdef012345')).toBeInTheDocument()
  })

  it('shows the version alone when the build is not known', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, { version: '0.1.0', git_sha: null, environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    expect(await screen.findByText('v0.1.0')).toBeInTheDocument()
    expect(screen.queryByText(/·/, { selector: '.font-mono' })).not.toBeInTheDocument()
  })

  it('names the provider and model in the header badge for a real model', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'anthropic', llm_model: 'test-model-1', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    expect(await screen.findByText('AI: anthropic · test-model-1')).toBeInTheDocument()
    expect(screen.queryByText('AI: mock mode')).not.toBeInTheDocument()
  })

  it('gives a replay badge the calm colour, not the live-model amber', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'replay', llm_model: null, dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    const badge = (await screen.findByText('AI: replay')).closest('[title]')
    expect(badge).toHaveClass('bg-brand-50')
    expect(badge).not.toHaveClass('bg-amber-50')
  })

  it('lets a long model name shrink and cut off instead of widening the header', async () => {
    const label = 'AI: openai_compatible · Qwen/Qwen2.5-72B-Instruct-GPTQ-Int4'
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'openai_compatible', llm_model: 'Qwen/Qwen2.5-72B-Instruct-GPTQ-Int4', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    const text = await screen.findByText(label)
    expect(text).toHaveClass('truncate')
    const badge = text.closest('[title]')
    expect(badge).toHaveAttribute('title', label)
    expect(badge).toHaveClass('max-w-full', 'min-w-0', 'bg-amber-50')
  })

  it.each([RM, CREDIT])('hides the governance page from $role', async (me) => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: me }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    expect(await screen.findByRole('link', { name: 'Agent register' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Governance' })).not.toBeInTheDocument()
  })

  it.each([{ ...RM, id: 'u4', role: 'COMPLIANCE' }, { ...RM, id: 'u5', role: 'ADMIN' }])('links $role to the governance page', async (me) => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: me }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'GET /api/governance/metrics': () => json(500, { detail: 'Metrics are down' }),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('link', { name: 'Governance' }))
    expect(await screen.findByRole('heading', { name: 'Governance', level: 1 })).toBeInTheDocument()
    expect(await screen.findByRole('alert')).toHaveTextContent('Metrics are down')
  })

  it.each([RM, CREDIT, { ...RM, id: 'u4', role: 'COMPLIANCE' }])('links every role ($role) to the agent register', async (me) => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: me }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'GET /api/agents/register': () => json(200, { agents: [] }),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('link', { name: 'Agent register' }))
    expect(await screen.findByRole('heading', { name: 'Agent register', level: 1 })).toBeInTheDocument()
    expect(await screen.findByText('No agents registered')).toBeInTheDocument()
  })

  it('shows none of the previous persona\'s rows after "View as" switches', async () => {
    let who = RM
    window.history.replaceState(null, '', '/accounts')
    renderApp({
      'GET /api/auth/session': () => json(200, { user: who }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/auth/personas': () => json(200, [RM, RM2]),
      'POST /api/auth/dev-switch': () => { who = RM2; return json(200, RM2) },
      // Yusuf's list never arrives, so any row on screen after the switch is left over from Layla.
      'GET /api/accounts': () => (who === RM ? json(200, [ACCOUNT]) : new Promise<Response>(() => {})),
    })
    expect(await screen.findByRole('link', { name: 'Falcon Steel' })).toBeInTheDocument()

    await userEvent.setup().selectOptions(await screen.findByLabelText('View as'), RM2.id)
    expect(await screen.findByText('Yusuf Darwish')).toBeInTheDocument()
    expect(screen.getByText('Loading accounts…')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Falcon Steel' })).not.toBeInTheDocument()
  })

  it('drops the previous persona\'s scan steps, and closes its stream, after "View as" switches', async () => {
    let who = RM
    FakeEventSource.opened = []
    vi.stubGlobal('EventSource', FakeEventSource)
    window.history.replaceState(null, '', '/risk')
    renderApp({
      'GET /api/auth/session': () => json(200, { user: who }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD', agents: RUNNING }),
      'GET /api/auth/personas': () => json(200, [RM, RM2]),
      'POST /api/auth/dev-switch': () => { who = RM2; return json(200, RM2) },
      'GET /api/ews': () => json(200, []),
      'POST /api/agents/ews-scan': () => json(202, { id: 'run1', status: 'RUNNING' }),
    })
    const user = userEvent.setup()
    // The Risk radar page loads on demand, so give it time on a slow machine.
    await user.click(await screen.findByRole('button', { name: 'Run portfolio scan' }, { timeout: 5000 }))
    await vi.waitFor(() => expect(FakeEventSource.opened).toHaveLength(1))
    const stream = FakeEventSource.opened[0]!
    act(() => {
      const step = { type: 'node', node: 'scan_portfolio', ms: 12, at: '2026-11-26T10:00:00Z' }
      stream.dispatchEvent(new MessageEvent('trace', { data: JSON.stringify(step) }))
    })
    expect(await screen.findByText('scan_portfolio')).toBeInTheDocument()

    await user.selectOptions(await screen.findByLabelText('View as'), RM2.id)
    expect(await screen.findByText('Yusuf Darwish')).toBeInTheDocument()
    expect(screen.queryByText('scan_portfolio')).not.toBeInTheDocument()
    expect(stream.closed).toBe(true)
  })

  it('shows a wrong-password message', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: null }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'POST /api/auth/login': () => json(401, { detail: 'Wrong email or password' }),
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Password'), 'nope')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Wrong email or password')
  })

  it('says how long to wait after too many failed sign-ins', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: null }),
      'GET /api/info': () => json(200, { environment: 'test', llm_provider: 'mock', dev_persona_switch: false, default_currency: 'BHD', agents: RUNNING }),
      'POST /api/auth/login': () => json(429, { detail: 'Too many failed sign-ins. Try again in 15 minutes.' }),
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Password'), 'nope')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Too many failed sign-ins. Try again in 15 minutes.')
  })

  it('signs in with one click as a demo persona, without a password', async () => {
    let who: typeof CREDIT | null = null
    renderApp({
      'GET /api/auth/session': () => json(200, { user: who }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'POST /api/auth/dev-switch': () => { who = CREDIT; return json(200, CREDIT) },
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    const user = userEvent.setup()
    // The normal form stays.
    expect(await screen.findByLabelText('Password')).toBeInTheDocument()
    await user.click(await screen.findByRole('button', { name: 'Sign in as Omar Faris (Credit officer)' }))
    expect(await screen.findByText('Good day, Omar')).toBeInTheDocument()
    const call = vi.mocked(fetch).mock.calls.map(([r]) => r as Request).find((r) => new URL(r.url).pathname === '/api/auth/dev-switch')!
    expect(await call.clone().json()).toEqual({ user_id: CREDIT.id })
  })

  it('hands a blocked approval to the suggested reviewer and keeps the card in view', async () => {
    let who = RM
    window.history.replaceState(null, '', '/approvals')
    renderApp({
      'GET /api/auth/session': () => json(200, { user: who }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'POST /api/auth/dev-switch': () => { who = CREDIT; return json(200, CREDIT) },
      'GET /api/approvals': () => json(200, [escalation(who === RM ? 'rm' : 'credit')]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: who === RM ? 0 : 1, pending_total: 1 }),
      'POST /api/approvals/a1/resolve': () => json(200, {
        ...escalation('credit'), status: 'APPROVED', reviewer_name: 'Omar Faris', resolved_at: '2026-11-26T11:00:00Z',
        outcome: '1 alert moved to Investigating; call task created for Layla Rahman',
      }),
    })
    const user = userEvent.setup()
    const card = await screen.findByRole('article', { name: 'Escalate an early-warning alert: Dunes Freight' }, { timeout: 5000 })
    expect(card).toHaveTextContent('Needs a credit officer to review.')
    expect(within(card).queryByRole('button', { name: 'Approve' })).not.toBeInTheDocument()

    await user.click(within(card).getByRole('button', { name: 'Review as Omar Faris (Credit officer)' }))
    const again = await screen.findByRole('button', { name: 'Approve' })
    expect(screen.getByText('Omar Faris')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/approvals')
    expect(window.location.hash).toBe('#approval-a1')
    expect(screen.getByRole('article', { name: 'Escalate an early-warning alert: Dunes Freight' })).toHaveFocus()

    // The decision's outcome is announced politely.
    await user.click(again)
    await vi.waitFor(() =>
      expect(screen.getAllByRole('status').some((s) => /1 alert moved to Investigating; call task created for Layla Rahman\./.test(s.textContent ?? ''))).toBe(true),
    )
  })

  it('shows a site-wide banner while agents are paused and keeps approving off for a paused agent', async () => {
    window.history.replaceState(null, '', '/approvals')
    const rejected = vi.fn()
    renderApp({
      'GET /api/auth/session': () => json(200, { user: CREDIT }),
      'GET /api/info': () => json(200, {
        ...DEV_INFO,
        agents: {
          paused: [{ agent_name: 'ews_review', title: 'Early-warning review', reason: 'Outreach wording under review.', paused_at: '2026-12-01T09:30:00Z' }],
          blocked: { ews_review: 'Early-warning review is paused: Outreach wording under review' },
        },
      }),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals': () => json(200, [escalation('credit')]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 1, pending_total: 1 }),
      'POST /api/approvals/a1/resolve': () => {
        rejected()
        return json(200, { ...escalation('credit'), status: 'REJECTED', reviewer_name: 'Omar Faris', review_note: 'Not now', resolved_at: '2026-12-01T10:00:00Z' })
      },
    })
    const banner = await screen.findByRole('region', { name: 'Agents paused' })
    expect(banner).toHaveTextContent('Early-warning review since')
    expect(banner).toHaveTextContent('Outreach wording under review.')
    expect(within(banner).getByRole('link', { name: 'Agent register' })).toHaveAttribute('href', '/agents')

    const card = await screen.findByRole('article', { name: 'Escalate an early-warning alert: Dunes Freight' }, { timeout: 5000 })
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(
      "Early-warning review is paused (Outreach wording under review), so this can't be approved yet. You can still reject it.",
    )
    const user = userEvent.setup()
    await user.type(within(card).getByLabelText(/^Note \(/), 'Not now')
    await user.click(within(card).getByRole('button', { name: 'Reject' }))
    await vi.waitFor(() => expect(rejected).toHaveBeenCalledTimes(1))
  })

  it('names the global pause in the banner', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, {
        ...DEV_INFO,
        agents: { paused: [{ agent_name: null, title: 'All agents', reason: 'Incident 42', paused_at: '2026-12-01T09:30:00Z' }], blocked: { briefing: 'All agents are paused: Incident 42' } },
      }),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    const banner = await screen.findByRole('region', { name: 'All agents are paused' })
    expect(banner).toHaveTextContent('All agents since')
    expect(banner).toHaveTextContent('Incident 42')
  })

  it('shows a pause without its reason when /api/info leaves it out', async () => {
    window.history.replaceState(null, '', '/approvals')
    renderApp({
      'GET /api/auth/session': () => json(200, { user: CREDIT }),
      'GET /api/info': () => json(200, {
        ...DEV_INFO,
        agents: {
          paused: [{ agent_name: 'ews_review', title: 'Early-warning review', reason: null, paused_at: '2026-12-01T09:30:00Z' }],
          blocked: { ews_review: 'Early-warning review is paused' },
        },
      }),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals': () => json(200, [escalation('credit')]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 1, pending_total: 1 }),
    })
    const banner = await screen.findByRole('region', { name: 'Agents paused' })
    const item = within(banner).getByRole('listitem').textContent
    expect(item).toMatch(/^Early-warning review since /)
    expect(item).not.toMatch(/: |null/)
    const card = await screen.findByRole('article', { name: 'Escalate an early-warning alert: Dunes Freight' }, { timeout: 5000 })
    expect(within(card).getByRole('button', { name: 'Approve' })).toHaveAccessibleDescription(
      "Early-warning review is paused, so this can't be approved yet. You can still reject it.",
    )
  })

  it('refreshes the pause state when an approval is refused because the agent was just paused', async () => {
    window.history.replaceState(null, '', '/approvals')
    let paused = false
    const pausedInfo = {
      ...DEV_INFO,
      agents: {
        paused: [{ agent_name: 'ews_review', title: 'Early-warning review', reason: 'Outreach wording under review', paused_at: '2026-12-01T09:30:00Z' }],
        blocked: { ews_review: 'Early-warning review is paused: Outreach wording under review' },
      },
    }
    renderApp({
      'GET /api/auth/session': () => json(200, { user: CREDIT }),
      'GET /api/info': () => json(200, paused ? pausedInfo : DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals': () => json(200, [escalation('credit')]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 1, pending_total: 1 }),
      'POST /api/approvals/a1/resolve': () => {
        paused = true // an admin paused the review since this page read /api/info
        return json(409, { detail: 'Agent paused. Early-warning review is paused: Outreach wording under review. You can reject it now, or approve it once the agent is resumed.' })
      },
    })
    const card = await screen.findByRole('article', { name: 'Escalate an early-warning alert: Dunes Freight' }, { timeout: 5000 })
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeEnabled()
    await userEvent.setup().click(approve)
    expect(await screen.findByRole('region', { name: 'Agents paused' })).toHaveTextContent('Outreach wording under review')
    await vi.waitFor(() => expect(within(card).getByRole('button', { name: 'Approve' })).toBeDisabled())
  })

  it('clears the pause banner straight after a demo reset, which lifts every pause', async () => {
    let reset = false
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, reset ? DEV_INFO : {
        ...DEV_INFO,
        agents: { paused: [{ agent_name: null, title: 'All agents', reason: 'Incident 42', paused_at: '2026-12-01T09:30:00Z' }], blocked: { briefing: 'All agents are paused: Incident 42' } },
      }),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 0, pending_total: 0 }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'POST /api/dev/reset': () => { reset = true; return json(200, RM) },
    })
    const user = userEvent.setup()
    expect(await screen.findByRole('region', { name: 'All agents are paused' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Reset demo data' }))
    await user.click(within(screen.getByRole('dialog', { name: 'Reset demo data?' })).getByRole('button', { name: 'Wipe and re-seed' }))
    await vi.waitFor(() => expect(screen.queryByRole('region', { name: /paused/ })).not.toBeInTheDocument())
  })

  it('refetches /api/info on sign-in, so a signed-in user sees the pause reason', async () => {
    let signedIn = false
    const notice = { agent_name: null, title: 'All agents', paused_at: '2026-12-01T09:30:00Z' }
    renderApp({
      'GET /api/auth/session': () => json(200, { user: signedIn ? RM : null }),
      'GET /api/info': () => json(200, {
        ...DEV_INFO,
        dev_persona_switch: false,
        agents: { paused: [{ ...notice, reason: signedIn ? 'Incident 42' : null }], blocked: { briefing: signedIn ? 'All agents are paused: Incident 42' : 'All agents are paused' } },
      }),
      'POST /api/auth/login': () => { signedIn = true; return json(200, RM) },
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 0, pending_total: 0 }),
    })
    const user = userEvent.setup()
    await user.type(await screen.findByLabelText('Password'), 'demo1234')
    await user.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText('Good day, Layla')).toBeInTheDocument()
    await vi.waitFor(() => expect(screen.getByRole('region', { name: 'All agents are paused' })).toHaveTextContent('Incident 42'))
  })

  it('shows no banner while every agent is running', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
    })
    expect(await screen.findByText('Good day, Layla')).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: /paused/ })).not.toBeInTheDocument()
  })

  it('resets the demo after confirming, then starts again at home', async () => {
    let resets = 0
    window.history.replaceState(null, '', '/approvals')
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals': () => json(200, []),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 0, pending_total: 0 }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'POST /api/dev/reset': () => { resets += 1; return json(200, RM) },
    })
    const user = userEvent.setup()
    const trigger = await screen.findByRole('button', { name: 'Reset demo data' })

    // Cancel leaves everything as it was.
    await user.click(trigger)
    const dialog = screen.getByRole('dialog', { name: 'Reset demo data?' })
    expect(dialog).toHaveTextContent('audit trail')
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(trigger).toHaveFocus()
    expect(resets).toBe(0)

    await user.click(trigger)
    await user.click(within(screen.getByRole('dialog', { name: 'Reset demo data?' })).getByRole('button', { name: 'Wipe and re-seed' }))
    expect(await screen.findByText('Good day, Layla')).toBeInTheDocument()
    expect(window.location.pathname).toBe('/')
    expect(resets).toBe(1)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('still switches persona after a reset', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'GET /api/approvals/count': () => json(200, { pending_for_me: 0, pending_total: 0 }),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'POST /api/dev/reset': () => json(200, RM),
      'POST /api/auth/dev-switch': () => json(200, CREDIT),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Reset demo data' }))
    await user.click(within(screen.getByRole('dialog', { name: 'Reset demo data?' })).getByRole('button', { name: 'Wipe and re-seed' }))
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    // The signed-in user stays observed after the cache is wiped, so the switch shows at once.
    await user.selectOptions(await screen.findByLabelText('View as'), 'Credit officer — Omar Faris')
    expect(await screen.findByText('Good day, Omar')).toBeInTheDocument()
  })

  it('says why a reset failed and keeps the dialog open', async () => {
    renderApp({
      'GET /api/auth/session': () => json(200, { user: RM }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM]),
      'GET /api/accounts': () => json(200, [ACCOUNT]),
      'POST /api/dev/reset': () => json(409, { detail: 'An agent is still writing; try again in a moment' }),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Reset demo data' }))
    const dialog = screen.getByRole('dialog', { name: 'Reset demo data?' })
    await user.click(within(dialog).getByRole('button', { name: 'Wipe and re-seed' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('An agent is still writing')
  })
  it('takes the tour: switches to the step\'s persona and opens the deal drawer from the address', async () => {
    let who: typeof RM | typeof CREDIT = CREDIT
    const GULF = { ...ACCOUNT, id: 'c-gulf', legal_name: 'Gulf Spice Trading Company', trading_name: 'Gulf Spice' }
    const DEAL = {
      id: 'd-gulf', company_id: 'c-gulf', company_name: 'Gulf Spice', title: 'Working capital', product: 'MURABAHA',
      requested_amount: '250000.00', currency: 'BHD', stage: 'CREDIT_UNDERWRITING', probability_pct: 60,
      expected_close: null, owner_name: 'Layla Rahman', has_draft_cam: false,
    }
    renderApp({
      'GET /api/auth/session': () => json(200, { user: who }),
      'GET /api/info': () => json(200, DEV_INFO),
      'GET /api/auth/personas': () => json(200, [RM, CREDIT]),
      'POST /api/auth/dev-switch': () => { who = RM; return json(200, RM) },
      'GET /api/dev/tour': () => json(200, { scan_run: true, escalations_resolved: true, cam_approved: false, kyb_approved: false, briefing_run: false }),
      // Only Layla holds Gulf Spice, so the lookup must run after the switch.
      'GET /api/accounts': () => json(200, who === RM ? [GULF] : []),
      'GET /api/deals': () => json(200, who === RM ? [DEAL] : []),
      'GET /api/deals/d-gulf': () => json(200, { ...DEAL, allowed_stages: [], checklist: [], checklist_complete: true }),
    })
    const user = userEvent.setup()
    const tour = await screen.findByRole('region', { name: 'Demo tour' })
    expect(tour).toHaveTextContent('2 of 5 steps done')
    await within(tour).findByText('As Layla Rahman, then Omar Faris.')
    await user.click(within(tour).getByRole('button', { name: 'Take me there: Draft a credit memo, as Layla Rahman' }))

    expect(await screen.findByRole('dialog', { name: 'Gulf Spice' })).toBeInTheDocument()
    expect(window.location.pathname + window.location.search).toBe('/deals?deal=d-gulf')
    expect(screen.getByText('Layla Rahman', { selector: '.font-medium' })).toBeInTheDocument()
    const call = vi.mocked(fetch).mock.calls.map(([r]) => r as Request).find((r) => new URL(r.url).pathname === '/api/auth/dev-switch')!
    expect(await call.clone().json()).toEqual({ user_id: RM.id })

    // Closing the drawer takes the deal out of the address.
    await user.click(screen.getByRole('button', { name: 'Close' }))
    expect(window.location.search).toBe('')
  })
})
