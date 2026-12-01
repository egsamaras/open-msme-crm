import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Role } from '@/api/client'
import { meKey } from '@/auth'
import { inDays } from '@/test/dates'
import { validateDeal } from '@/lib/deals'
import { NewDealButton } from './NewDealDialog'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const ACCOUNTS = [
  { id: 'c1', legal_name: 'Falcon Light Steel Fabrication LLC', trading_name: 'Falcon Steel', currency: 'AED' },
  { id: 'c2', legal_name: 'Dune Logistics WLL', trading_name: null, currency: 'BHD' },
]

const CREATED = {
  id: 'd9', company_id: 'c2', company_name: 'Dune Logistics WLL', currency: 'BHD', title: 'Fleet term loan',
  product: 'TERM_LOAN', stage: 'LEAD', requested_amount: '1250000.50', probability_pct: 10, expected_close: null,
  owner_name: 'Layla Rahman', has_draft_cam: false, checklist: [], checklist_complete: false, allowed_stages: [],
}

function setup(role: Role, respond: (req: Request) => Response | Promise<Response>, props: Partial<Parameters<typeof NewDealButton>[0]> = {}) {
  const fetch = vi.fn(async (req: Request) => respond(req))
  vi.stubGlobal('fetch', fetch)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  qc.setQueryData(meKey, { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role, branch: null })
  const onCreated = vi.fn()
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <NewDealButton onCreated={onCreated} {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { fetch, onCreated, qc }
}

const accountsOr = (req: Request, other: () => Response | Promise<Response>) =>
  new URL(req.url).pathname === '/api/accounts' ? json(200, ACCOUNTS) : other()

afterEach(() => vi.unstubAllGlobals())

describe('validateDeal', () => {
  const ok = { company: 'c1', title: 'Fleet loan', product: 'TERM_LOAN' as const, amount: '1,250,000.50', close: '' }
  it('accepts a full deal and a grouped amount', () => {
    expect(validateDeal(ok)).toEqual({})
  })
  it('rejects zero, three decimals, words and a past close date', () => {
    expect(validateDeal({ ...ok, amount: '0.00' }).amount).toBeDefined()
    expect(validateDeal({ ...ok, amount: '10.123' }).amount).toBeDefined()
    expect(validateDeal({ ...ok, amount: 'ten' }).amount).toBeDefined()
    expect(validateDeal({ ...ok, close: inDays(-1) }).close).toBeDefined()
    expect(validateDeal({ ...ok, close: inDays(0) }).close).toBeUndefined()
  })
})

describe('NewDealButton', () => {
  it('is hidden from roles the server would refuse', () => {
    for (const role of ['CREDIT_OFFICER', 'COMPLIANCE'] as const) {
      setup(role, () => json(404, {}))
      expect(screen.queryByRole('button', { name: 'New deal' })).not.toBeInTheDocument()
    }
  })
  it('is offered to admins, whom the server allows', () => {
    setup('ADMIN', () => json(404, {}))
    expect(screen.getByRole('button', { name: 'New deal' })).toBeInTheDocument()
  })


  it('checks the form, posts the amount as a decimal string and hands back the new deal', async () => {
    const { fetch, onCreated } = setup('RM', (req) =>
      accountsOr(req, () => (req.method === 'POST' ? json(201, CREATED) : json(404, {}))),
    )
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New deal' }))
    const dialog = screen.getByRole('dialog', { name: 'New deal' })

    await user.click(within(dialog).getByRole('button', { name: 'Create deal' }))
    expect(within(dialog).getByText('Choose an account.')).toBeInTheDocument()
    expect(within(dialog).getByText(/at least 3 characters/)).toBeInTheDocument()
    expect(within(dialog).getByText('Choose a product.')).toBeInTheDocument()
    expect(within(dialog).getByText(/amount above zero/)).toBeInTheDocument()
    expect(fetch.mock.calls.some(([r]) => r.method === 'POST')).toBe(false)

    await user.selectOptions(await within(dialog).findByLabelText('Account'), 'Dune Logistics WLL')
    expect(within(dialog).getByLabelText('Requested amount (BHD)')).toBeInTheDocument()
    await user.type(within(dialog).getByLabelText('Title'), 'Fleet term loan')
    await user.selectOptions(within(dialog).getByLabelText('Product'), 'Term loan')
    await user.type(within(dialog).getByLabelText('Requested amount (BHD)'), '1,250,000.50')
    await user.click(within(dialog).getByRole('button', { name: 'Create deal' }))

    await vi.waitFor(() => expect(onCreated).toHaveBeenCalledWith(expect.objectContaining({ id: 'd9' })))
    const post = fetch.mock.calls.find(([r]) => r.method === 'POST')![0]
    expect(new URL(post.url).pathname).toBe('/api/deals')
    expect(await post.json()).toEqual({
      company_id: 'c2', title: 'Fleet term loan', product: 'TERM_LOAN', requested_amount: '1250000.50', expected_close: null,
    })
    expect(screen.queryByRole('dialog', { name: 'New deal' })).not.toBeInTheDocument()
  })

  it('preselects the account on its page and shows the server refusal', async () => {
    const { fetch } = setup(
      'RM',
      (req) => (req.method === 'POST' ? json(404, { detail: 'No such account' }) : json(404, {})),
      { account: { id: 'c1', name: 'Falcon Steel', currency: 'AED' } },
    )
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New deal' }))
    const dialog = screen.getByRole('dialog', { name: 'New deal' })
    expect(within(dialog).queryByLabelText('Account')).not.toBeInTheDocument()
    expect(dialog).toHaveTextContent('For Falcon Steel.')

    await user.type(within(dialog).getByLabelText('Title'), 'LC line')
    await user.selectOptions(within(dialog).getByLabelText('Product'), 'Trade finance (LC)')
    await user.type(within(dialog).getByLabelText('Requested amount (AED)'), '500000')
    await user.click(within(dialog).getByRole('button', { name: 'Create deal' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('No such account')
    const post = fetch.mock.calls.find(([r]) => r.method === 'POST')![0]
    expect((await post.json()).company_id).toBe('c1')

    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'New deal' })).toHaveFocus()
  })

  it('shows validation messages the server sends as a list', async () => {
    setup(
      'RM',
      (req) => (req.method === 'POST' ? json(422, { detail: [{ loc: ['body', 'title'], msg: 'String should have at most 255 characters' }] }) : json(404, {})),
      { account: { id: 'c1', name: 'Falcon Steel', currency: 'AED' } },
    )
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New deal' }))
    const dialog = screen.getByRole('dialog', { name: 'New deal' })
    await user.type(within(dialog).getByLabelText('Title'), 'LC line')
    await user.selectOptions(within(dialog).getByLabelText('Product'), 'Murabaha')
    await user.type(within(dialog).getByLabelText('Requested amount (AED)'), '10')
    await user.click(within(dialog).getByRole('button', { name: 'Create deal' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('String should have at most 255 characters')
  })

  it('says so when the accounts fail to load', async () => {
    setup('RM', () => json(500, { detail: 'Database unavailable' }))
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'New deal' }))
    const dialog = screen.getByRole('dialog', { name: 'New deal' })
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('Database unavailable')
    expect(within(dialog).getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })
})
