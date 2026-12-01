import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Approval } from '@/api/agents'
import { meKey } from '@/auth'
import { ApprovalsPage } from './ApprovalsPage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const EMAIL: Approval = {
  id: 'a2', action_type: 'SEND_EMAIL', status: 'PENDING',
  proposed_payload: { to_address: 'owner@falcon.example', subject: 'Catch-up?', body: 'Hello' },
  edited_payload: null, company_id: 'c1', company_name: 'Falcon Steel', initiator_id: 'u1', initiator_name: 'Layla Rahman',
  reviewer_name: null, review_note: null, created_at: '2026-11-26T10:00:00Z', resolved_at: null,
  required_roles: ['RM', 'ADMIN'], four_eyes: false, can_review: true, review_blocker: null,
  reviewer_role: 'RM', suggested_reviewer: null, outcome: null, outbox_message_id: null,
  run: { id: 'r2', thread_id: 't2', agent_name: 'ews_review', status: 'AWAITING_APPROVAL', company_id: 'c1', company_name: 'Falcon Steel', deal_id: null, triggered_by_name: 'Layla Rahman', created_at: '2026-11-26T10:00:00Z', finished_at: null },
}

const SENT: Approval = {
  ...EMAIL, status: 'APPROVED', reviewer_name: 'Layla Rahman', resolved_at: '2026-11-26T11:00:00Z',
  outcome: 'Simulated email saved to the outbox', outbox_message_id: 'm1',
}

function renderPage(routes: Record<string, (req: Request) => Response | Promise<Response>>) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const url = new URL(req.url)
    const key = `${req.method} ${url.pathname}${url.pathname === '/api/approvals' ? `?${url.searchParams.get('state')}` : ''}`
    return (await routes[key]?.(req)) ?? json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/approvals']}>
        <ApprovalsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => vi.unstubAllGlobals())

describe('ApprovalsPage', () => {
  it('announces what an approval did and links to the simulated email', async () => {
    let decided = false
    renderPage({
      'GET /api/approvals?pending': () => json(200, decided ? [] : [EMAIL]),
      'GET /api/approvals?resolved': () => json(200, [SENT]),
      'POST /api/approvals/a2/resolve': () => { decided = true; return json(200, SENT) },
    })
    const user = userEvent.setup()
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    await user.click(within(card).getByRole('button', { name: 'Approve' }))

    const status = await screen.findByText(/Simulated email saved to the outbox\./)
    const region = status.closest('[role="status"]')!
    expect(region).toHaveTextContent('Send an email (simulated): Falcon Steel.')
    expect(within(region as HTMLElement).getByRole('link', { name: 'View simulated email' }))
      .toHaveAttribute('href', '/accounts/c1?tab=interactions#outbox-m1')
    // The card leaves the waiting list; the notice stays until dismissed.
    await vi.waitFor(() => expect(screen.queryByRole('article')).not.toBeInTheDocument())
    expect(region).toHaveTextContent('Simulated email saved to the outbox.')
    await user.click(screen.getByRole('button', { name: 'Dismiss' }))
    expect(region).toBeEmptyDOMElement()

    // A decided card shows its outcome too.
    await user.click(screen.getByRole('tab', { name: 'Decided' }))
    const done = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    expect(done).toHaveTextContent('Approved by Layla Rahman')
    expect(done).toHaveTextContent('Simulated email saved to the outbox.')
    expect(within(done).getByRole('link', { name: 'View simulated email' })).toHaveAttribute('href', '/accounts/c1?tab=interactions#outbox-m1')
  })

  it('says a rejection changed nothing, with no email link', async () => {
    const rejected = { ...EMAIL, status: 'REJECTED', reviewer_name: 'Layla Rahman', review_note: 'Not now', outcome: 'Rejected: nothing was changed' } as Approval
    renderPage({
      'GET /api/approvals?pending': () => json(200, [EMAIL]),
      'POST /api/approvals/a2/resolve': () => json(200, rejected),
    })
    const user = userEvent.setup()
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    await user.type(within(card).getByLabelText(/Note/), 'Not now')
    await user.click(within(card).getByRole('button', { name: 'Reject' }))
    const region = (await screen.findByText(/Rejected: nothing was changed\./)).closest('[role="status"]') as HTMLElement
    expect(within(region).queryByRole('link')).not.toBeInTheDocument()
  })

  it('shows what the reviewer changed on an edited card, and nothing on one approved as drafted', async () => {
    const edited: Approval = {
      ...SENT, id: 'a3', status: 'EDITED_AND_APPROVED',
      edited_payload: { ...EMAIL.proposed_payload, subject: 'Quick catch-up' },
      edits: [
        { path: 'subject', before: 'Catch-up?', after: 'Quick catch-up' },
        { path: 'owners[2]', before: null, after: { full_name: 'C', ownership_pct: '10.00' } },
      ],
    }
    renderPage({
      'GET /api/approvals?pending': () => json(200, []),
      'GET /api/approvals?resolved': () => json(200, [edited, { ...SENT, edits: [] }]),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('tab', { name: 'Decided' }))
    const cards = await screen.findAllByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    const changes = within(cards[0]!).getByRole('region', { name: 'What the reviewer changed' })
    const subject = within(changes).getByRole('listitem', { name: 'Changed subject' })
    expect(subject).toHaveTextContent('Proposed: Catch-up?')
    expect(subject).toHaveTextContent('Approved: Quick catch-up')
    const added = within(changes).getByRole('listitem', { name: 'Changed owners[2]' })
    expect(added).toHaveTextContent('Proposed: (empty)')
    expect(added).toHaveTextContent('Approved: {"full_name":"C","ownership_pct":"10.00"}')
    expect(within(cards[1]!).queryByRole('region', { name: 'What the reviewer changed' })).not.toBeInTheDocument()
  })

  it('shows the model fingerprint line on a card', async () => {
    renderPage({
      'GET /api/approvals?pending': () => json(200, [{
        ...EMAIL,
        model_fingerprint: { provider: 'mock', model: 'mock', prompt_id: 'ews_review.draft', prompt_version: '3', prompt_hash: 'a1b2c3d4e5f6' },
      }, {
        ...EMAIL, id: 'a9', company_name: 'Oasis Foods',
        model_fingerprint: { provider: 'anthropic', model: 'claude-test', prompt_id: null, prompt_version: null, prompt_hash: null },
      }]),
    })
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    expect(card).toHaveTextContent('Drafted by mock · ews_review.draft v3 · a1b2c3d')
    const old = screen.getByRole('article', { name: 'Send an email (simulated): Oasis Foods' })
    expect(old).toHaveTextContent('Drafted by anthropic (claude-test)')
    expect(old).not.toHaveTextContent('v3')
  })

  it('needs the guard warnings acknowledged before approving, and says so to the server', async () => {
    const resolve = vi.fn((body: unknown) => { void body; return json(200, SENT) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [{
        ...EMAIL,
        guard_warnings: [
          { guard: 'number_grounding', field: 'body', reason: 'The number 42 is not in the facts' },
          { guard: 'number_grounding', field: 'subject', reason: 'The number 7 is not in the facts' },
        ],
      }]),
      'POST /api/approvals/a2/resolve': async (req) => resolve(await req.json()),
    })
    const user = userEvent.setup()
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    const list = within(card).getByRole('region', { name: 'Guard warnings (2)' })
    expect(within(list).getAllByRole('listitem')).toHaveLength(2)
    expect(list).toHaveTextContent('body: The number 42 is not in the facts (number_grounding)')

    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(/read the 2 guard warnings above first/)
    // Editing doesn't get round it.
    await user.type(within(card).getByLabelText('Subject'), '!')
    expect(within(card).getByRole('button', { name: 'Approve with my edits' })).toBeDisabled()
    await user.click(within(card).getByRole('button', { name: 'Undo edits' }))

    await user.click(within(card).getByRole('checkbox', { name: 'I have reviewed these warnings' }))
    expect(approve).toBeEnabled()
    await user.click(approve)
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ decision: 'APPROVE', acknowledge_warnings: true })
  })

  it('shows no warnings or checkbox when the guards found nothing, and sends no acknowledgement', async () => {
    const resolve = vi.fn((body: unknown) => { void body; return json(200, SENT) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [{ ...EMAIL, guard_warnings: [] }]),
      'POST /api/approvals/a2/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    expect(within(card).queryByRole('region', { name: /Guard warnings/ })).not.toBeInTheDocument()
    expect(within(card).queryByRole('checkbox')).not.toBeInTheDocument()
    await userEvent.setup().click(within(card).getByRole('button', { name: 'Approve' }))
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ acknowledge_warnings: false })
  })

  it('keeps the warnings on a decided card, without the checkbox', async () => {
    renderPage({
      'GET /api/approvals?pending': () => json(200, []),
      'GET /api/approvals?resolved': () => json(200, [{ ...SENT, guard_warnings: [{ guard: 'extraction_grounding', field: 'owners[0]', reason: 'Not found in the document' }] }]),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('tab', { name: 'Decided' }))
    const card = await screen.findByRole('article', { name: 'Send an email (simulated): Falcon Steel' })
    expect(within(card).getByRole('region', { name: 'Guard warnings (1)' })).toHaveTextContent('owners[0]: Not found in the document')
    expect(within(card).queryByRole('checkbox')).not.toBeInTheDocument()
  })
})
