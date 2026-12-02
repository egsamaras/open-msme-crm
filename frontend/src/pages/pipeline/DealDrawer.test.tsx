import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DealDrawer } from './DealDrawer'

const DEAL = {
  id: 'd1', company_id: 'c1', company_name: 'Falcon Steel', currency: 'AED', title: 'Falcon — LC',
  product: 'TRADE_FINANCE_LC', stage: 'DOC_COLLECTION', requested_amount: '5141500.00', probability_pct: 40,
  expected_close: '2026-12-02', owner_name: 'Layla Rahman', has_draft_cam: false,
  checklist: [
    { doc_type: 'TRADE_LICENSE', state: 'VERIFIED', document_id: 'x', expiry_date: '2028-04-08', newer_upload: null },
    { doc_type: 'FINANCIAL_STATEMENT', state: 'MISSING', document_id: null, expiry_date: null, newer_upload: null },
  ],
  checklist_complete: false,
  allowed_stages: ['LEAD', 'QUALIFICATION', 'CREDIT_UNDERWRITING', 'LOST'],
}

function renderDrawer(deal: unknown) {
  vi.stubGlobal('fetch', vi.fn(async () => json(200, deal)))
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <DealDrawer dealId="d1" onClose={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => vi.unstubAllGlobals())

describe('DealDrawer', () => {
  it('shows the checklist and the server refusal for a stage move', async () => {
    vi.stubGlobal('fetch', vi.fn(async (req: Request) =>
      req.method === 'PATCH'
        ? json(409, { detail: "Can't move a deal from DOC_COLLECTION to LOST by hand" })
        : json(200, DEAL),
    ))
    const onClose = vi.fn()
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <DealDrawer dealId="d1" onClose={onClose} />
        </MemoryRouter>
      </QueryClientProvider>,
    )

    expect(await screen.findByRole('dialog', { name: 'Falcon Steel' })).toBeInTheDocument()
    expect(screen.getByText('Incomplete')).toBeInTheDocument()
    expect(screen.getByText('Financial statements')).toBeInTheDocument()
    // Approval is not offered: it's reached through the four-eyes credit memo flow.
    expect(screen.queryByRole('option', { name: 'Approval' })).not.toBeInTheDocument()

    const user = userEvent.setup()
    await user.selectOptions(screen.getByLabelText('Move to stage'), 'LOST')
    await user.click(screen.getByRole('button', { name: 'Move' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("Can't move a deal")

    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalled()
  })

  it('shows the owner screening gate', async () => {
    renderDrawer({ ...DEAL, stage: 'CREDIT_UNDERWRITING', blockers: ['Owner screening open (1 owner)'] })
    const gate = await screen.findByRole('region', { name: 'Owner screening' })
    expect(gate).toHaveTextContent('Blocks approval')
    expect(gate).toHaveTextContent('Owner screening open (1 owner)')
    expect(gate).toHaveTextContent('can be drafted, but not approved')
  })

  it('says the screening gate blocks booking once the deal is in Approval', async () => {
    renderDrawer({
      ...DEAL, stage: 'APPROVAL', allowed_stages: [], decision: null, decision_blockers: [],
      blockers: ['Owner screening open (1 owner)'],
    })
    const gate = await screen.findByRole('region', { name: 'Owner screening' })
    expect(gate).toHaveTextContent('Blocks booking')
    expect(gate).toHaveTextContent("The facility can't be booked until compliance resolves it.")
    expect(gate).not.toHaveTextContent('Blocks approval')
    expect(gate).not.toHaveTextContent('not approved')
  })

  it('says screening is clear when nothing blocks', async () => {
    renderDrawer({ ...DEAL, blockers: [] })
    const gate = await screen.findByRole('region', { name: 'Owner screening' })
    expect(gate).toHaveTextContent('Clear')
  })

  it('shows the credit decision section in Approval', async () => {
    renderDrawer({ ...DEAL, stage: 'APPROVAL', allowed_stages: [], decision: null, decision_blockers: ['Only a credit officer or an admin records the credit decision'] })
    const panel = await screen.findByRole('region', { name: 'Credit decision' })
    expect(panel).toHaveTextContent('Waiting for a credit officer')
    expect(screen.getByText(/Disbursed is reached only by booking the facility/)).toBeInTheDocument()
  })

  it('notes a newer upload under the document in force', async () => {
    renderDrawer({
      ...DEAL,
      checklist: [
        { doc_type: 'TRADE_LICENSE', state: 'VERIFIED', document_id: 'x', expiry_date: '2028-04-08', newer_upload: { document_id: 'y', state: 'PENDING' } },
        { doc_type: 'CR_CERTIFICATE', state: 'EXPIRED', document_id: 'z', expiry_date: '2026-01-31', newer_upload: { document_id: 'w', state: 'REJECTED' } },
        { doc_type: 'FINANCIAL_STATEMENT', state: 'MISSING', document_id: null, expiry_date: null, newer_upload: null },
      ],
    })
    const licence = (await screen.findByText('Trade licence')).closest('li')
    expect(licence).toHaveTextContent('Verified')
    expect(licence).toHaveTextContent('Renewal uploaded, waiting for its check')
    const certificate = screen.getByText('CR certificate').closest('li')
    expect(certificate).toHaveTextContent('Expired')
    expect(certificate).toHaveTextContent('A newer upload was rejected')
    expect(screen.getByText('Financial statements').closest('li')).not.toHaveTextContent('upload')
  })
})
