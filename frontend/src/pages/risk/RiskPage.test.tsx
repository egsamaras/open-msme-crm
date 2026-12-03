import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { meKey } from '@/auth'
import { RiskPage } from './RiskPage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderPage(role: string) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) =>
    new URL(req.url).pathname === '/api/ews' ? json(200, []) : json(404, { detail: 'not mocked' }),
  ))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, { id: 'u1', email: 'u1@demo.local', full_name: 'Test User', role, branch: null })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <RiskPage />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => vi.unstubAllGlobals())

describe('RiskPage', () => {
  it('asks only roles that can scan to run a scan', async () => {
    renderPage('COMPLIANCE')
    expect(await screen.findByText('No open alerts')).toBeInTheDocument()
    expect(screen.queryByText(/Run a portfolio scan/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Run portfolio scan' })).not.toBeInTheDocument()
  })

  it('asks an RM to scan, and says each review waits for approval (not "your" approval)', async () => {
    renderPage('RM')
    expect(await screen.findByText('Run a portfolio scan to check accounts against the rules.')).toBeInTheDocument()
    expect(screen.getByText(/gets its own agent review, which waits for approval\./)).toBeInTheDocument()
  })

  it('lets an RM resolve a medium alert but leaves a high one to a credit officer', async () => {
    const signal = (id: string, company: string, severity: string) => ({
      id, company_id: `c-${id}`, company_name: company, company_watch_status: 'STANDARD',
      detected_at: '2026-01-01T00:00:00Z', metrics: { count: 3 }, resolution_note: null, resolved_at: null,
      resolved_by_name: null, root_cause_summary: null, severity, status: 'OPEN', trigger: 'BOUNCED_CHEQUES',
    })
    const signals = [signal('s1', 'High Co', 'HIGH'), signal('s2', 'Medium Co', 'MEDIUM')]
    for (const role of ['RM', 'CREDIT_OFFICER']) {
      vi.stubGlobal('fetch', vi.fn(async (req: Request) =>
        new URL(req.url).pathname === '/api/ews' ? json(200, signals) : json(404, { detail: 'not mocked' }),
      ))
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      qc.setQueryData(meKey, { id: 'u1', email: 'u1@demo.local', full_name: 'Test User', role, branch: null })
      const { unmount } = render(<QueryClientProvider client={qc}><MemoryRouter><RiskPage /></MemoryRouter></QueryClientProvider>)
      const high = (await screen.findByText('High Co')).closest('tr')!
      const medium = screen.getByText('Medium Co').closest('tr')!
      expect(within(medium).getByRole('button', { name: 'Resolve…' })).toBeInTheDocument()
      if (role === 'RM') {
        expect(within(high).queryByRole('button', { name: 'Resolve…' })).not.toBeInTheDocument()
        expect(within(high).getByText('A credit officer resolves a high alert.')).toBeInTheDocument()
        expect(within(high).getByRole('button', { name: 'Investigate' })).toBeInTheDocument()
      } else {
        expect(within(high).getByRole('button', { name: 'Resolve…' })).toBeInTheDocument()
      }
      unmount()
    }
  })

  it('keeps only watchlist accounts when asked, on the server', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
      const url = new URL(req.url)
      if (url.pathname === '/api/ews') urls.push(url.search)
      return url.pathname === '/api/ews' ? json(200, []) : json(404, { detail: 'not mocked' })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    qc.setQueryData(meKey, { id: 'u1', email: 'u1@demo.local', full_name: 'Test User', role: 'COMPLIANCE', branch: null })
    render(<QueryClientProvider client={qc}><MemoryRouter initialEntries={['/risk?watch_only=true']}><RiskPage /></MemoryRouter></QueryClientProvider>)
    expect(await screen.findByText('No alerts on watchlist accounts')).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Watchlist accounts only' })).toBeChecked()
    expect(urls).toContain('?state=open&watch_only=true')
  })
})
