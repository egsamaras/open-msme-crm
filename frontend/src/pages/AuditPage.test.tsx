import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { AuditPage } from './AuditPage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function event(seq: number, action: string, actor_name: string | null) {
  return {
    seq, occurred_at: '2026-12-01T10:00:00Z', actor_name, actor_agent: null, action,
    entity_type: 'user', entity_id: null, payload: {}, hash: 'h'.repeat(64),
  }
}

afterEach(() => vi.unstubAllGlobals())

it('shows a failed sign-in as not signed in, and other events with no actor as system', async () => {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const url = new URL(req.url)
    if (url.pathname === '/api/audit/verify') return json(200, { ok: true, events_checked: 3, first_bad_seq: null })
    return json(200, [
      event(3, 'auth.login_failed', null),
      event(2, 'approval.resolved', null),
      event(1, 'auth.login', 'Layla Rahman'),
    ])
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><AuditPage /></QueryClientProvider>)
  const rows = await screen.findAllByRole('row')
  const who = (action: string) => within(rows.find((r) => within(r).queryByText(action))!).getAllByRole('cell')[2]
  expect(who('auth.login_failed')).toHaveTextContent('not signed in')
  expect(who('approval.resolved')).toHaveTextContent('system')
  expect(who('auth.login')).toHaveTextContent('Layla Rahman')
  // A wide payload scrolls sideways inside a focusable, named group, so the keyboard can scroll it.
  const payload = screen.getByRole('group', { name: 'Payload of auth.login', hidden: true })
  expect(payload).toHaveAttribute('tabindex', '0')
  expect(payload).toHaveTextContent('{}')
})
