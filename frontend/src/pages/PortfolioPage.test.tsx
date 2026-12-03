import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Portfolio } from '@/api/portfolio'
import { PortfolioPage } from './PortfolioPage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const segment = (key: string, label: string, sanctioned: string, share: string, over = false) => ({
  key,
  label,
  accounts: 1,
  facilities: 1,
  sanctioned,
  utilised: '0.00',
  headroom: sanctioned,
  utilisation_pct: '0.00',
  share_pct: share,
  over_limit: over,
})

const PORTFOLIO: Portfolio = {
  currency: 'BHD',
  fx_illustrative: true,
  fx_note: 'Amounts in other currencies are converted to BHD with an illustrative static table. It is not market data.',
  fx_source: 'Illustrative static table (pegged rates, rounded; not market data)',
  segment_limit_pct: '25',
  obligor_limit_pct: '10',
  totals: {
    accounts: 2,
    facilities: 3,
    sanctioned: '1000.00',
    utilised: '600.00',
    headroom: '400.00',
    utilisation_pct: '60.00',
    currencies: ['BHD', 'SAR'],
  },
  breakdowns: [
    {
      dimension: 'industry',
      title: 'Industry',
      threshold_applies: true,
      segments: [segment('Construction', 'Construction', '700.00', '70.00', true), segment('Retail', 'Retail', '300.00', '30.00', true)],
    },
    {
      dimension: 'structure',
      title: 'Islamic or conventional',
      threshold_applies: false,
      segments: [segment('CONVENTIONAL', 'Conventional', '1000.00', '100.00')],
    },
  ],
  top_obligors: [
    {
      company_id: 'c1',
      name: 'Sadaf Build',
      country: 'OM',
      industry: 'Construction',
      risk_rating: 5,
      watch_status: 'WATCH',
      rm_name: null,
      facilities: 2,
      sanctioned: '700.00',
      utilised: '500.00',
      headroom: '200.00',
      share_pct: '70.00',
      over_limit: true,
    },
  ],
  top10_share_pct: '100.00',
  flags: [
    {
      kind: 'SEGMENT',
      dimension: 'industry',
      key: 'Construction',
      label: 'Construction',
      share_pct: '70.00',
      threshold_pct: '25',
      text: 'Construction (industry): 70.00% of sanctioned limits, above the 25% concentration threshold.',
    },
  ],
  unconverted_facilities: 0,
}

function renderPage(response: () => Response) {
  vi.stubGlobal('fetch', vi.fn(async (req: Request) =>
    new URL(req.url).pathname === '/api/portfolio' ? response() : json(404, { detail: 'not mocked' }),
  ))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <PortfolioPage />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => vi.unstubAllGlobals())

describe('PortfolioPage', () => {
  it('shows totals, the illustrative FX note, flags, the top accounts and each breakdown', async () => {
    renderPage(() => json(200, PORTFOLIO))
    expect(await screen.findByText('Illustrative FX')).toBeInTheDocument()
    expect(screen.getByRole('note')).toHaveTextContent('only page that adds amounts across currencies')
    expect(screen.getByText('2 accounts, 3 facilities')).toBeInTheDocument()
    expect(screen.getByText('60% of limits')).toBeInTheDocument()

    const flags = screen.getByRole('region', { name: 'Concentration flags' })
    expect(within(flags).getByText(/Construction \(industry\): 70.00%/)).toBeInTheDocument()
    expect(within(flags).getByText(/For attention only; nothing is blocked/)).toBeInTheDocument()

    const top = screen.getByRole('region', { name: 'Ten largest accounts' })
    expect(within(top).getByRole('link', { name: 'Sadaf Build' })).toHaveAttribute('href', '/accounts/c1')
    expect(within(top).getByText('Watch')).toBeInTheDocument()
    expect(within(top).getByText('Above 10%')).toBeInTheDocument()

    const industry = screen.getByRole('region', { name: 'Industry' })
    expect(within(industry).getByText('Flagged above 25%')).toBeInTheDocument()
    expect(within(industry).getAllByText('Above 25%')).toHaveLength(2)
    expect(within(industry).getByLabelText('Construction: 70% of sanctioned limits')).toBeInTheDocument()

    const structure = screen.getByRole('region', { name: 'Islamic or conventional' })
    expect(within(structure).queryByText(/Flagged above/)).not.toBeInTheDocument()
    expect(within(structure).queryByText(/Above/)).not.toBeInTheDocument()
  })

  it('lets keyboard users scroll each wide breakdown table', async () => {
    renderPage(() => json(200, PORTFOLIO))
    const scroller = await screen.findByRole('group', { name: 'Industry table' })
    expect(scroller).toHaveAttribute('tabindex', '0')
    expect(within(scroller).getByRole('table')).toBeInTheDocument()
    expect(screen.getByRole('group', { name: 'Islamic or conventional table' })).toHaveAttribute('tabindex', '0')
  })

  it('says when no share is above the thresholds', async () => {
    renderPage(() => json(200, { ...PORTFOLIO, flags: [] }))
    expect(await screen.findByText('No share is above the thresholds.')).toBeInTheDocument()
  })

  it('shows an empty state with no facilities', async () => {
    renderPage(() =>
      json(200, {
        ...PORTFOLIO,
        totals: { ...PORTFOLIO.totals, accounts: 0, facilities: 0, sanctioned: '0', utilised: '0', headroom: '0', utilisation_pct: null, currencies: [] },
        breakdowns: [],
        top_obligors: [],
        flags: [],
        top10_share_pct: null,
      }),
    )
    expect(await screen.findByText('No facilities on your accounts')).toBeInTheDocument()
    expect(screen.getByText('Illustrative FX')).toBeInTheDocument()
  })

  it('shows an error with a retry', async () => {
    renderPage(() => json(503, { detail: 'DEFAULT_CURRENCY EUR is not in the illustrative FX table' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('EUR is not in the illustrative FX table')
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })
})
