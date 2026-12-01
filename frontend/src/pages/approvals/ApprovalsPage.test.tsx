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

function renderPage(routes: Record<string, () => Response>) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const url = new URL(req.url)
    const key = `${req.method} ${url.pathname}${url.pathname === '/api/approvals' ? `?${url.searchParams.get('state')}` : ''}`
    return routes[key]?.() ?? json(404, { detail: 'not mocked' })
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
})
