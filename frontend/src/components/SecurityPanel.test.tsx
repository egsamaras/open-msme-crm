import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SecurityPanel } from './SecurityPanel'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const PROPERTY = {
  id: 'k1', company_id: 'c1', facility_id: 'f2', facility_product: 'TERM_LOAN', collateral_type: 'REAL_ESTATE',
  description: 'Mortgage over the factory', market_value: '900000.00', currency: 'AED', valuation_date: '2025-04-02',
  valuer: 'Example Valuers', charge_registered: true, guarantor_name: null, status: 'ACTIVE', haircut_pct: '30',
  lendable_value: '630000.00', stale: 'MEDIUM',
}
const GUARANTEE = {
  ...PROPERTY, id: 'k2', facility_id: null, facility_product: null, collateral_type: 'PERSONAL_GUARANTEE',
  description: 'Guarantee of the largest owner', market_value: '500000.00', valuation_date: null, valuer: null,
  charge_registered: false, guarantor_name: 'Hamad Qasimi', haircut_pct: '100', lendable_value: '0.00', stale: null,
}
const OVERVIEW = {
  currency: 'AED', exposure: '500000.00', coverage_pct: '126.00', tangible_coverage_pct: '126.00', ltv_pct: '33.33',
  stale_ids: ['k1'], valuation_max_months: 12, haircut_source: 'Illustrative haircuts invented for the demo; not a policy or market data.',
  can_edit: true, items: [PROPERTY, GUARANTEE],
}
// Two term loans: the picker and the register must tell them apart by limit and maturity.
const FACILITIES = [
  { id: 'f1', product: 'TERM_LOAN', sanctioned_limit: '500000.00', maturity_date: '2027-06-30' },
  { id: 'f2', product: 'TERM_LOAN', sanctioned_limit: '1500000.00', maturity_date: '2028-03-14' },
]

function setup(overview: unknown = OVERVIEW, after: unknown = OVERVIEW) {
  const calls: { method: string; path: string; body?: unknown }[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method !== 'GET') {
      calls.push({ method: req.method, path, body: await req.json() })
      return json(req.method === 'POST' ? 201 : 200, after)
    }
    calls.push({ method: 'GET', path })
    if (path === '/api/accounts/c1/collateral') return json(200, overview)
    if (path === '/api/accounts/c1/facilities') return json(200, FACILITIES)
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><MemoryRouter><SecurityPanel companyId="c1" /></MemoryRouter></QueryClientProvider>)
  return calls
}

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('SecurityPanel', () => {
  it('shows the server figures as given, the items and the stale badge', async () => {
    setup()
    const figures = await screen.findByLabelText('Security figures')
    expect(within(figures).getByText('Coverage').nextSibling).toHaveTextContent('126.00%')
    expect(within(figures).getByText('Loan to value').nextSibling).toHaveTextContent('33.33%')
    expect(screen.getByText(/Illustrative haircuts/)).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('1 valuation out of date (older than 12 months, or undated)')
    const table = screen.getByRole('table', { name: 'Security items' })
    expect(within(table).getByText('Valuation stale')).toBeInTheDocument()
    expect(within(table).getByText(/guarantor Hamad Qasimi/)).toBeInTheDocument()
    expect(await within(table).findByText(/^Term loan · AED 1\.5M · matures /)).toBeInTheDocument()
  })

  it('names each facility by product, limit and maturity so two of the same product differ', async () => {
    const calls = setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add security' }))
    const form = screen.getByRole('form', { name: 'Add security' })
    const secures = within(form).getByLabelText('Secures')
    const small = await within(secures).findByRole('option', { name: /^Term loan · AED\s500K · matures / })
    const large = within(secures).getByRole('option', { name: /^Term loan · AED\s1\.5M · matures / })
    expect(small).toHaveValue('f1')
    expect(large).toHaveValue('f2')
    await user.selectOptions(secures, 'f1')
    await user.type(within(form).getByLabelText('Description'), 'Second mortgage')
    await user.type(within(form).getByLabelText('Market value'), '400000')
    await user.click(within(form).getByRole('button', { name: 'Add security' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    expect(calls.find((c) => c.method === 'POST')!.body).toMatchObject({ facility_id: 'f1' })
  })

  it('hides the edit controls from someone who may only read', async () => {
    setup({ ...OVERVIEW, can_edit: false })
    await screen.findByRole('table', { name: 'Security items' })
    expect(screen.queryByRole('button', { name: 'Add security' })).toBeNull()
    expect(screen.queryByRole('button', { name: /Revalue/ })).toBeNull()
  })

  it('lets a read-only viewer reach the wide table from the keyboard, since it has nothing else to focus', async () => {
    setup({ ...OVERVIEW, can_edit: false })
    const table = await screen.findByRole('table', { name: 'Security items' })
    expect(within(table).queryAllByRole('button')).toHaveLength(0)
    const group = screen.getByRole('group', { name: 'Security table' })
    expect(group).toContainElement(table)
    expect(group).toHaveAttribute('tabindex', '0')
    await userEvent.setup().tab()
    expect(group).toHaveFocus()
  })

  it('adds a guarantee with its guarantor and no valuation date', async () => {
    const calls = setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add security' }))
    const form = screen.getByRole('form', { name: 'Add security' })
    await user.selectOptions(within(form).getByLabelText('Type'), 'PERSONAL_GUARANTEE')
    expect(within(form).queryByLabelText('Valuation date')).toBeNull()
    await user.type(within(form).getByLabelText('Description'), 'Guarantee of the second owner')
    await user.type(within(form).getByLabelText('Market value'), '250000')
    await user.type(within(form).getByLabelText('Guarantor'), 'Salma Idris')
    await user.click(within(form).getByRole('button', { name: 'Add security' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    const post = calls.find((c) => c.method === 'POST')!
    expect(post.path).toBe('/api/accounts/c1/collateral')
    expect(post.body).toMatchObject({
      collateral_type: 'PERSONAL_GUARANTEE', market_value: '250000', guarantor_name: 'Salma Idris',
      valuation_date: null, facility_id: null,
    })
  })

  it('revalues with a date and releases after a confirmation', async () => {
    const calls = setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Revalue Mortgage over the factory' }))
    const form = screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })
    const value = within(form).getByLabelText('Market value')
    await user.clear(value)
    await user.type(value, '950000')
    await user.click(within(form).getByRole('button', { name: 'Save' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'PATCH')).toBe(true))
    const patch = calls.find((c) => c.method === 'PATCH')!
    expect(patch.path).toBe('/api/collateral/k1')
    expect(patch.body).toMatchObject({ market_value: '950000', charge_registered: true })
    expect((patch.body as { valuation_date: string }).valuation_date).toMatch(/^\d{4}-\d{2}-\d{2}$/)

    await user.click(screen.getByRole('button', { name: 'Release Guarantee of the largest owner' }))
    await user.click(screen.getByRole('button', { name: 'Confirm release' }))
    await vi.waitFor(() => expect(calls.filter((c) => c.method === 'PATCH')).toHaveLength(2))
    expect(calls.filter((c) => c.method === 'PATCH')[1]).toMatchObject({ path: '/api/collateral/k2', body: { status: 'RELEASED' } })
  })

  it('keeps a recorded valuation date from being cleared or moved back, and says why', async () => {
    setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Revalue Mortgage over the factory' }))
    const form = screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })
    const date = within(form).getByLabelText('Valuation date')
    expect(date).toBeRequired()
    expect(date).toHaveAttribute('min', '2025-04-02')
    expect(date).toHaveAccessibleDescription("Can't be cleared or set before 2025-04-02, the date on record.")
  })

  it('moves focus into the add and revalue forms when they open, since the button that opened them goes away', async () => {
    setup(OVERVIEW)
    const user = userEvent.setup()
    const add = await screen.findByRole('button', { name: 'Add security' })
    add.focus()
    await user.keyboard('{Enter}')
    expect(within(screen.getByRole('form', { name: 'Add security' })).getByLabelText('Type')).toHaveFocus()
    await user.click(within(screen.getByRole('form', { name: 'Add security' })).getByRole('button', { name: 'Cancel' }))

    screen.getByRole('button', { name: 'Revalue Mortgage over the factory' }).focus()
    await user.keyboard('{Enter}')
    const form = screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })
    expect(within(form).getByLabelText('Market value')).toHaveFocus()
  })

  it('returns focus to Add security when the add form closes', async () => {
    const added = { ...OVERVIEW, items: [PROPERTY, GUARANTEE, { ...GUARANTEE, id: 'k3', description: 'Guarantee of the second owner' }] }
    setup(OVERVIEW, added)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add security' }))
    let form = screen.getByRole('form', { name: 'Add security' })
    await user.click(within(form).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('form', { name: 'Add security' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Add security' })).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Add security' }))
    form = screen.getByRole('form', { name: 'Add security' })
    await user.selectOptions(within(form).getByLabelText('Type'), 'PERSONAL_GUARANTEE')
    await user.type(within(form).getByLabelText('Description'), 'Guarantee of the second owner')
    await user.type(within(form).getByLabelText('Market value'), '250000')
    await user.type(within(form).getByLabelText('Guarantor'), 'Salma Idris')
    await user.click(within(form).getByRole('button', { name: 'Add security' }))
    await vi.waitFor(() => expect(screen.queryByRole('form', { name: 'Add security' })).toBeNull())
    expect(screen.getByRole('button', { name: 'Add security' })).toHaveFocus()
  })

  it('returns focus to the heading after a release, and to Revalue when the revalue form closes', async () => {
    // Every write replies with the guarantee released; the property stays active.
    const released = { ...OVERVIEW, items: [PROPERTY, { ...GUARANTEE, status: 'RELEASED' }] }
    setup(OVERVIEW, released)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Release Guarantee of the largest owner' }))
    expect(screen.getByRole('button', { name: 'Confirm release' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Keep' }))
    expect(screen.getByRole('button', { name: 'Release Guarantee of the largest owner' })).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Release Guarantee of the largest owner' }))
    await user.click(screen.getByRole('button', { name: 'Confirm release' }))
    await vi.waitFor(() => expect(screen.queryByRole('button', { name: 'Confirm release' })).toBeNull())
    expect(screen.queryByRole('button', { name: 'Release Guarantee of the largest owner' })).toBeNull()
    expect(screen.getByRole('heading', { name: 'Security' })).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Revalue Mortgage over the factory' }))
    await user.click(within(screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })).getByRole('button', { name: 'Cancel' }))
    expect(screen.getByRole('button', { name: 'Revalue Mortgage over the factory' })).toHaveFocus()

    await user.click(screen.getByRole('button', { name: 'Revalue Mortgage over the factory' }))
    await user.click(within(screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })).getByRole('button', { name: 'Save' }))
    await vi.waitFor(() => expect(screen.queryByRole('form', { name: 'Revalue Mortgage over the factory' })).toBeNull())
    expect(screen.getByRole('button', { name: 'Revalue Mortgage over the factory' })).toHaveFocus()
  })

  it('shows a charge status and the charge box only for types the bank registers', async () => {
    const cash = {
      ...PROPERTY, id: 'k3', collateral_type: 'CASH_MARGIN', description: 'Cash margin held', valuation_date: null,
      valuer: null, charge_registered: false, haircut_pct: '0', lendable_value: '100000.00', stale: null,
    }
    const calls = setup({ ...OVERVIEW, items: [PROPERTY, cash] })
    const table = await screen.findByRole('table', { name: 'Security items' })
    expect(within(table).getByText('Registered')).toBeInTheDocument()
    expect(within(table).queryByText('Not registered')).toBeNull()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Revalue Cash margin held' }))
    const revalue = screen.getByRole('form', { name: 'Revalue Cash margin held' })
    expect(within(revalue).queryByLabelText('Charge registered')).toBeNull()
    const value = within(revalue).getByLabelText('Market value')
    await user.clear(value)
    await user.type(value, '120000')
    await user.click(within(revalue).getByRole('button', { name: 'Save' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'PATCH')).toBe(true))
    expect(calls.find((c) => c.method === 'PATCH')!.body).toEqual({ market_value: '120000' })
  })

  it('does not send a charge ticked on real estate after the type changes to cash margin', async () => {
    const calls = setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add security' }))
    const form = screen.getByRole('form', { name: 'Add security' })
    await user.click(within(form).getByLabelText('Charge registered'))
    await user.selectOptions(within(form).getByLabelText('Type'), 'CASH_MARGIN')
    expect(within(form).queryByLabelText('Charge registered')).toBeNull()
    await user.type(within(form).getByLabelText('Description'), 'Cash margin held')
    await user.type(within(form).getByLabelText('Market value'), '100000')
    await user.click(within(form).getByRole('button', { name: 'Add security' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'POST')).toBe(true))
    expect(calls.find((c) => c.method === 'POST')!.body).toMatchObject({ collateral_type: 'CASH_MARGIN', charge_registered: false })
  })

  it('records only the charge when only the charge is ticked, so a stale valuation stays stale', async () => {
    const calls = setup({ ...OVERVIEW, items: [{ ...PROPERTY, charge_registered: false }, GUARANTEE] })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Revalue Mortgage over the factory' }))
    const form = screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })
    expect(within(form).getByLabelText('Valuation date')).toHaveValue('2025-04-02')
    await user.click(within(form).getByLabelText('Charge registered'))
    await user.click(within(form).getByRole('button', { name: 'Save' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'PATCH')).toBe(true))
    expect(calls.find((c) => c.method === 'PATCH')!.body).toEqual({ charge_registered: true })
  })

  it("dates a new valuation with the server's UTC today, not the browser's local date", async () => {
    // 22:30 UTC: already the next day east of UTC (say UTC+3), still 2 December on the server.
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-02T22:30:00Z'))
    const calls = setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Revalue Mortgage over the factory' }))
    const form = screen.getByRole('form', { name: 'Revalue Mortgage over the factory' })
    const value = within(form).getByLabelText('Market value')
    await user.clear(value)
    await user.type(value, '950000')
    const date = within(form).getByLabelText('Valuation date')
    expect(date).toHaveValue('2026-12-02')
    expect(date).toHaveAttribute('max', '2026-12-02')
    await user.click(within(form).getByRole('button', { name: 'Save' }))
    await vi.waitFor(() => expect(calls.some((c) => c.method === 'PATCH')).toBe(true))
    expect(calls.find((c) => c.method === 'PATCH')!.body).toEqual({
      market_value: '950000', charge_registered: true, valuation_date: '2026-12-02',
    })
  })

  it("defaults a new item's valuation date to the UTC today", async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-02T22:30:00Z'))
    setup()
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Add security' }))
    const form = screen.getByRole('form', { name: 'Add security' })
    expect(within(form).getByLabelText('Valuation date')).toHaveValue('2026-12-02')
    expect(within(form).getByLabelText('Valuation date')).toHaveAttribute('max', '2026-12-02')
  })

  it('says when nothing is recorded', async () => {
    setup({ ...OVERVIEW, items: [], stale_ids: [], coverage_pct: '0.00', tangible_coverage_pct: '0.00', ltv_pct: null })
    expect(await screen.findByText('No security recorded')).toBeInTheDocument()
    expect(screen.getByLabelText('Security figures')).toHaveTextContent('n/a')
  })
})
