import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DemoTour } from './DemoTour'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null } as const
const CREDIT = { id: 'u3', email: 'credit@demo.local', full_name: 'Omar Faris', role: 'CREDIT_OFFICER', branch: null }
const COMPLIANCE = { id: 'u4', email: 'compliance@demo.local', full_name: 'Noura Saleh', role: 'COMPLIANCE', branch: null }
const STATUS = { scan_run: true, escalations_resolved: true, cam_approved: false, kyb_approved: false, briefing_run: false }
const GULF = { id: 'c-gulf', legal_name: 'Gulf Spice Trading Company', trading_name: 'Gulf Spice' }

function Where() {
  const { pathname, search } = useLocation()
  return <p data-testid="where">{pathname + search}</p>
}

let tourCalls = 0

const info = (dev: boolean) => () =>
  json(200, { environment: dev ? 'development' : 'production', llm_provider: 'mock', dev_persona_switch: dev, default_currency: 'BHD' })

function renderTour(given: Record<string, () => Response>) {
  tourCalls = 0
  const routes: Record<string, () => Response> = { 'GET /api/info': info(true), ...given }
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (path === '/api/dev/tour') tourCalls += 1
    return routes[`${req.method} ${path}`]?.() ?? json(404, { detail: 'Not Found' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/']}>
        <Routes>
          <Route path="*" element={<><DemoTour user={RM} /><Where /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const DEV = {
  'GET /api/dev/tour': () => json(200, STATUS),
  'GET /api/auth/personas': () => json(200, [RM, CREDIT, COMPLIANCE]),
}

beforeEach(() => localStorage.clear())
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('DemoTour', () => {
  it('never asks for the tour outside development', async () => {
    renderTour({ ...DEV, 'GET /api/info': info(false) })
    await new Promise((r) => setTimeout(r, 50))
    expect(tourCalls).toBe(0)
    expect(screen.queryByRole('region', { name: 'Demo tour' })).not.toBeInTheDocument()
  })

  it('shows nothing when the tour route is 404', async () => {
    renderTour({})
    await vi.waitFor(() => expect(tourCalls).toBe(1))
    expect(screen.queryByRole('region', { name: 'Demo tour' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Show demo tour' })).not.toBeInTheDocument()
  })

  it('offers a retry when the tour status fails for another reason', async () => {
    let ok = false
    renderTour({ ...DEV, 'GET /api/dev/tour': () => (ok ? json(200, STATUS) : json(500, { detail: 'Database unavailable' })) })
    expect(await screen.findByRole('alert')).toHaveTextContent('Database unavailable')
    ok = true
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('region', { name: 'Demo tour' })).toBeInTheDocument()
  })

  it("lists the README's five steps in order, with progress and who does each", async () => {
    renderTour(DEV)
    const card = await screen.findByRole('region', { name: 'Demo tour' })
    expect(card).toHaveTextContent('2 of 5 steps done')
    const steps = within(within(card).getByRole('list', { name: 'Tour steps' })).getAllByRole('listitem')
    expect(steps.map((s) => s.querySelector('p')!.textContent)).toEqual([
      '1. Run the portfolio scan (done)Done',
      '2. Approve the escalations (done)Done',
      '3. Draft a credit memo (not done yet)',
      '4. Run a KYB check (not done yet)',
      '5. Prepare a briefing, then check the audit trail (not done yet)',
    ])
    expect(await within(steps[2]!).findByText('As Layla Rahman, then Omar Faris.')).toBeInTheDocument()
    expect(within(steps[4]!).getByRole('button', { name: 'Then: Audit trail as Noura Saleh' })).toBeInTheDocument()
    expect(within(steps[0]!).getByRole('button', { name: 'Take me there: Run the portfolio scan, as Layla Rahman' })).toBeInTheDocument()
    // Step 1 matches the seeded scan: six alerts on four companies, one email (Falcon Steel), a watchlist proposal.
    expect(steps[0]).toHaveTextContent('Six alerts fire on four companies')
    expect(steps[0]).toHaveTextContent('watchlist proposal for the credit officer')
    expect(steps[0]).toHaveTextContent('the simulated email to Falcon Steel')
    expect(steps[0]).not.toHaveTextContent(/anomalies|emails/)
  })

  it("takes the current persona straight to the right company's page", async () => {
    renderTour({
      ...DEV,
      'GET /api/accounts': () => json(200, [GULF]),
      'GET /api/deals': () => json(200, [{ id: 'd-lead', stage: 'LEAD' }, { id: 'd-gulf', stage: 'CREDIT_UNDERWRITING' }]),
    })
    const user = userEvent.setup()
    // Wait for the personas so the button knows Layla is already signed in.
    await screen.findByText('As Layla Rahman, then Omar Faris.')
    await user.click(screen.getByRole('button', { name: 'Take me there: Run a KYB check, as Layla Rahman' }))
    await vi.waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/accounts/c-gulf?tab=documents'))
    await user.click(screen.getByRole('button', { name: 'Take me there: Draft a credit memo, as Layla Rahman' }))
    await vi.waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent('/deals?deal=d-gulf'))
    // Nobody was switched.
    expect(vi.mocked(fetch).mock.calls.some(([r]) => new URL((r as Request).url).pathname === '/api/auth/dev-switch')).toBe(false)
  })

  it('falls back to the list page when the company cannot be found', async () => {
    renderTour({ ...DEV, 'GET /api/accounts': () => json(200, []) })
    await screen.findByText('As Layla Rahman, then Omar Faris.')
    await userEvent.setup().click(screen.getByRole('button', { name: 'Take me there: Prepare a briefing, then check the audit trail, as Layla Rahman' }))
    await vi.waitFor(() => expect(screen.getByTestId('where')).toHaveTextContent(/^\/accounts$/))
  })

  it('says why a persona switch failed', async () => {
    renderTour({ ...DEV, 'POST /api/auth/dev-switch': () => json(403, { detail: 'Persona switching is off' }) })
    await screen.findByText('As Omar Faris.')
    await userEvent.setup().click(screen.getByRole('button', { name: 'Take me there: Approve the escalations, as Omar Faris' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't switch to Omar Faris: Persona switching is off")
    expect(screen.getByTestId('where')).toHaveTextContent(/^\/$/)
  })

  it('hides, remembers that, and shows again', async () => {
    renderTour(DEV)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Hide tour' }))
    expect(screen.queryByRole('region', { name: 'Demo tour' })).not.toBeInTheDocument()
    expect(localStorage.getItem('open-msme-crm:demo-tour-hidden')).toBe('1')
    await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Show demo tour' })).toHaveFocus())

    await user.click(screen.getByRole('button', { name: 'Show demo tour' }))
    expect(screen.getByRole('region', { name: 'Demo tour' })).toBeInTheDocument()
    expect(localStorage.getItem('open-msme-crm:demo-tour-hidden')).toBeNull()
  })

  it('starts collapsed when hidden before', async () => {
    localStorage.setItem('open-msme-crm:demo-tour-hidden', '1')
    renderTour(DEV)
    expect(await screen.findByRole('button', { name: 'Show demo tour' })).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Demo tour' })).not.toBeInTheDocument()
  })

  it('still hides when storage is blocked', async () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('blocked') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('blocked') })
    renderTour(DEV)
    await userEvent.setup().click(await screen.findByRole('button', { name: 'Hide tour' }))
    expect(screen.getByRole('button', { name: 'Show demo tour' })).toBeInTheDocument()
  })

  it('refetches the progress when the window regains focus', async () => {
    renderTour(DEV)
    await screen.findByRole('region', { name: 'Demo tour' })
    expect(tourCalls).toBe(1)
    await act(async () => {
      window.dispatchEvent(new Event('visibilitychange'))
    })
    await vi.waitFor(() => expect(tourCalls).toBe(2))
  })
})
