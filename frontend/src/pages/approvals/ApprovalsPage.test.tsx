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
  reviewer_role: 'RM', suggested_reviewer: null, outcome: null, outbox_message_id: null, origin: 'AGENT',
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
  it('shows who asked for a KYB flag clearance, the locked request, and blocks a stale approval', async () => {
    const clear: Approval = {
      ...EMAIL, id: 'a7', action_type: 'CLEAR_KYB_FLAG', company_name: 'Marina Cafe', origin: 'PERSON',
      required_roles: ['COMPLIANCE', 'ADMIN'], four_eyes: true, reviewer_role: 'COMPLIANCE',
      proposed_payload: {
        company_id: 'c1', target_status: 'VERIFIED', flag_approval_id: null,
        note: 'The original licence was sent again.',
        evidence: [{ id: 'd1', kind: 'document', label: 'Trade licence in force', value: 'expires 2027-12-02', date: '2027-12-02' }],
        rationale: 'Request to clear the KYB flag for Marina Cafe.',
      },
      approve_blocker: 'The account is not flagged any more, so there is nothing to clear. You can reject this.',
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [clear]) })
    const card = await screen.findByRole('article', { name: 'Clear a KYB flag: Marina Cafe' })
    expect(card).toHaveTextContent('asked for by Layla Rahman on')
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Note from Layla Rahman: “The original licence was sent again.”')
    expect(request).toHaveTextContent('Status after approval: Verified')
    expect(within(request).getByRole('list', { name: 'Evidence' })).toHaveTextContent('Trade licence in force: expires 2027-12-02')
    expect(within(card).getByLabelText('Rationale (drafted by the agent)')).toHaveValue('Request to clear the KYB flag for Marina Cafe.')
    expect(card).not.toHaveTextContent("Agent's reasoning")
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(clear.approve_blocker!)
    expect(within(card).getByRole('button', { name: 'Reject' })).toBeEnabled()
  })

  it('shows a screening decision request with the decision locked and the rationale editable', async () => {
    const resolve: Approval = {
      ...EMAIL, id: 'a8', action_type: 'RESOLVE_SCREENING_HIT', company_name: 'Oasis Clinics', origin: 'PERSON',
      initiator_name: 'Noura Saleh', required_roles: ['COMPLIANCE', 'ADMIN'], four_eyes: true, reviewer_role: 'COMPLIANCE',
      proposed_payload: {
        company_id: 'c2', owner_id: 'o1', result_id: 's1', list_type: 'SANCTIONS', entry_id: 'FTL-S-001',
        entry_name: 'Yousef Darweesh', score: '92.31', matched_fields: {}, decision: 'FALSE_POSITIVE',
        note: 'Date of birth does not match the entry.',
        evidence: [{ id: 's1', kind: 'screening_result', label: 'Sanctions list match', value: 'Yousef Darweesh (entry FTL-S-001), score 92.31 of 100', date: '2026-12-01' }],
        rationale: 'Request to record a screening decision for Oasis Clinics.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [resolve]) })
    const card = await screen.findByRole('article', { name: 'Resolve a screening match: Oasis Clinics' })
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Decision asked for: False positive: clears the match')
    expect(request).toHaveTextContent('Note from Noura Saleh')
    expect(within(request).getByRole('list', { name: 'Evidence' })).toHaveTextContent('score 92.31 of 100')
    expect(within(card).getByLabelText('Rationale (drafted by the agent)')).toHaveValue('Request to record a screening decision for Oasis Clinics.')
  })

  it('shows a covenant waiver request; the reviewer may bring the end date forward', async () => {
    const waiver: Approval = {
      ...EMAIL, id: 'a10', action_type: 'REQUEST_COVENANT_WAIVER', company_name: 'Pearl Bay Foods', origin: 'PERSON',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: {
        company_id: 'c3', facility_id: 'f1', covenant_test_id: 't2', covenant_key: 'DSCR>=1.25',
        test: { test_date: '2026-09-30', metric: 'DSCR', operator: '>=', threshold: '1.25', value: '0.9800' },
        valid_until: '2027-03-31', note: 'A late contract payment cut the quarter.',
        evidence: [{ id: 't2', kind: 'covenant_test', label: 'Covenant test on 2026-09-30', value: 'DSCR 0.9800 against >= 1.25 (breached)', date: '2026-09-30' }],
        rationale: 'Request for a covenant waiver for Pearl Bay Foods.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    const resolve = vi.fn((body: unknown) => { void body; return json(200, { ...waiver, status: 'EDITED_AND_APPROVED' }) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [waiver]),
      'POST /api/approvals/a10/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: 'Waive a covenant test: Pearl Bay Foods' })
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent(/Covenant: DSCR >= 1\.25, test of 30 Sept? 2026: actual 0\.98× \(breached\)\./)
    expect(request).toHaveTextContent('Waiver asked until 31 Mar 2027')
    const until = within(card).getByLabelText(/Waived until/)
    expect(until).toHaveValue('2027-03-31')
    const user = userEvent.setup()
    await user.clear(until)
    await user.type(until, '2027-01-31')
    await user.click(within(card).getByRole('button', { name: 'Approve with my edits' }))
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ payload: { valid_until: '2027-01-31', covenant_key: 'DSCR>=1.25' } })
  })

  it('disables approving a credit memo while owner screening is open', async () => {
    const memo: Approval = {
      ...EMAIL, id: 'a9', action_type: 'SUBMIT_CAM', company_name: 'Oasis Clinics', four_eyes: true,
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: { company_id: 'c2', deal_id: 'd2', sections: [], risk_grade: 5, ratios: {}, assumptions: {} },
      approve_blocker: "Owner screening open (1 owner). A credit memo can't be approved while an owner with 25% or more is pending or a hit on sanctions or PEP screening.",
      run: { ...EMAIL.run, agent_name: 'cam_draft' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [memo]) })
    const card = await screen.findByRole('article', { name: 'Submit a credit memo: Oasis Clinics' })
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(memo.approve_blocker!)
    expect(within(card).getByRole('button', { name: 'Reject' })).toBeEnabled()
  })

  it('shows the KYB register update read-only: owner percentages cannot be edited, only approved or rejected', async () => {
    const kyb: Approval = {
      ...EMAIL, id: 'a12', action_type: 'UPDATE_KYB_RECORD', company_name: 'Gulf Spice Traders', four_eyes: true,
      required_roles: ['COMPLIANCE', 'ADMIN'], reviewer_role: 'COMPLIANCE',
      proposed_payload: {
        company_id: 'c4',
        owners: [{ full_name: 'Omar Haddad', ownership_pct: '70.00' }, { full_name: 'Sara Haddad', ownership_pct: '30.00' }],
        rationale: 'The declaration lists a new owner.',
      },
      run: { ...EMAIL.run, agent_name: 'kyb_check' },
    }
    const resolve = vi.fn((body: unknown) => { void body; return json(200, { ...kyb, status: 'APPROVED' }) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [kyb]),
      'POST /api/approvals/a12/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: /Gulf Spice Traders/ })
    const register = within(card).getByRole('table', { name: /Register after approval/ })
    expect(register).toHaveTextContent(/declared percentages/)
    expect(within(register).queryAllByRole('textbox')).toHaveLength(0)
    expect(within(register).queryAllByRole('spinbutton')).toHaveLength(0)
    expect(within(register).getByRole('row', { name: /Sara Haddad/ })).toHaveTextContent('30.00%')
    expect(within(register).getByRole('row', { name: /Total/ })).toHaveTextContent('100.00%')
    expect(within(card).queryByRole('button', { name: 'Approve with my edits' })).not.toBeInTheDocument()
    await userEvent.setup().click(within(card).getByRole('button', { name: 'Approve' }))
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    const body = resolve.mock.calls[0]![0] as { decision: string; payload?: unknown }
    expect(body.decision).toBe('APPROVE')
    expect(body.payload ?? null).toBeNull()
  })

  it('lets the reviewer fix a passed watchlist review date and approve with the edit', async () => {
    const watch: Approval = {
      ...EMAIL, id: 'a11', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Pearl Bay Foods', four_eyes: true,
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: { company_id: 'c3', level: 'WATCH', from_level: 'STANDARD', action_plan: 'Monthly calls.', review_date: '2026-11-30', rationale: 'Repeated alerts.' },
      approve_blocker: 'The proposed review date (2026-11-30) has passed. Change it to a later date, or reject this.',
      run: { ...EMAIL.run, agent_name: 'ews_review' },
    }
    const resolve = vi.fn((body: unknown) => { void body; return json(200, { ...watch, status: 'EDITED_AND_APPROVED' }) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [watch]),
      'POST /api/approvals/a11/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(watch.approve_blocker!)
    const when = within(card).getByLabelText(/Next review/)
    const user = userEvent.setup()
    await user.clear(when)
    await user.type(when, '2027-01-15')
    const edited = within(card).getByRole('button', { name: 'Approve with my edits' })
    expect(edited).toBeEnabled()
    await user.click(edited)
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ decision: 'APPROVE', payload: { review_date: '2027-01-15' } })
  })

  it('lets the reviewer pick their own level when the scan rule now picks another one', async () => {
    const scan: Approval = {
      ...EMAIL, id: 'a13', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Coral Reef Logistics', four_eyes: true,
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: { company_id: 'c5', scan: true, level: 'REMEDIAL', from_level: 'STANDARD', action_plan: 'Weekly calls.', review_date: '2027-01-15', rationale: 'A critical alert.' },
      approve_blocker: "The scan's rule now picks Watch, not Remedial. You can reject this.",
      run: { ...EMAIL.run, agent_name: 'ews_review' },
    }
    const resolve = vi.fn((body: unknown) => { void body; return json(200, { ...scan, status: 'EDITED_AND_APPROVED' }) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [scan]),
      'POST /api/approvals/a13/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: /Coral Reef Logistics/ })
    const approve = within(card).getByRole('button', { name: 'Approve' })
    expect(approve).toBeDisabled()
    expect(approve).toHaveAccessibleDescription(/The scan's rule now picks Watch.*pick another Watch level above/)
    const user = userEvent.setup()
    // Another edit leaves the scan's level in place, so the blocker still holds.
    await user.type(within(card).getByLabelText('Action plan'), ' Site visit.')
    expect(within(card).getByRole('button', { name: 'Approve with my edits' })).toBeDisabled()
    await user.selectOptions(within(card).getByLabelText('Watch level'), 'WATCH')
    const edited = within(card).getByRole('button', { name: 'Approve with my edits' })
    expect(edited).toBeEnabled()
    await user.click(edited)
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ decision: 'APPROVE', payload: { level: 'WATCH' } })
  })

  it('keeps a scan-rule blocker when the level cannot be changed on the card', async () => {
    const scan: Approval = {
      ...EMAIL, id: 'a14', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Dune Textiles', four_eyes: true,
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: { company_id: 'c6', scan: true, level: 'REMEDIAL', from_level: 'WATCH', action_plan: 'Weekly calls.', review_date: '2027-01-15', rationale: 'Still breached.' },
      approve_blocker: "The scan's rule now picks Standard, not Remedial. You can reject this.",
      run: { ...EMAIL.run, agent_name: 'ews_review' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [scan]) })
    const card = await screen.findByRole('article', { name: /Dune Textiles/ })
    expect(within(card).getByRole('button', { name: 'Approve' })).toBeDisabled()
    expect(card).not.toHaveTextContent(/pick another Watch level/)
  })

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
    // Each side is a named, focusable group, so a long value can be scrolled from the keyboard.
    expect(within(subject).getByRole('group', { name: 'Proposed' })).toHaveTextContent('Catch-up?')
    expect(within(subject).getByRole('group', { name: 'Approved' })).toHaveTextContent('Quick catch-up')
    expect(within(subject).getByRole('group', { name: 'Proposed' })).toHaveAttribute('tabindex', '0')
    const added = within(changes).getByRole('listitem', { name: 'Changed owners[2]' })
    expect(within(added).getByRole('group', { name: 'Proposed' })).toHaveTextContent('(empty)')
    expect(within(added).getByRole('group', { name: 'Approved' })).toHaveTextContent('{"full_name":"C","ownership_pct":"10.00"}')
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

  it('shows the scan watchlist entry; the reviewer may change the level and review date', async () => {
    const entry: Approval = {
      ...EMAIL, id: 'a12', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Pearl Bay Foods', origin: 'SYSTEM',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: {
        company_id: 'c3', from_level: 'STANDARD', level: 'WATCH', reason_ids: ['t2'],
        action_plan: 'Monthly call; obtain management accounts; review covenant position', review_date: '2027-01-01',
        note: 'Raised by the portfolio scan.',
        evidence: [{ id: 't2', kind: 'covenant_test', label: 'Covenant test on 2026-09-30', value: 'DSCR 0.9800 against >= 1.25 (breached)', date: '2026-09-30' }],
        rationale: 'Request to place the account on the watchlist for Pearl Bay Foods.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    const resolve = vi.fn((body: unknown) => { void body; return json(200, { ...entry, status: 'EDITED_AND_APPROVED' }) })
    renderPage({
      'GET /api/approvals?pending': () => json(200, [entry]),
      'POST /api/approvals/a12/resolve': async (req) => resolve(await req.json()),
    })
    const card = await screen.findByRole('article', { name: 'Place on the watchlist: Pearl Bay Foods' })
    expect(card).toHaveTextContent('asked for by an automatic check on 26 Nov 2026, run by Layla Rahman')
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Note from the automatic check: “Raised by the portfolio scan.”')
    expect(request).toHaveTextContent('Proposed: from Standard to Watch. You may change the level, plan and review date below.')
    expect(request).not.toHaveTextContent('Level now')
    expect(within(request).getByRole('list', { name: 'Evidence' })).toHaveTextContent('DSCR 0.9800 against >= 1.25 (breached)')
    const user = userEvent.setup()
    await user.selectOptions(within(card).getByLabelText('Watch level'), 'REMEDIAL')
    const review = within(card).getByLabelText(/Next review/)
    await user.clear(review)
    await user.type(review, '2026-12-20')
    await user.click(within(card).getByRole('button', { name: 'Approve with my edits' }))
    await vi.waitFor(() => expect(resolve).toHaveBeenCalledOnce())
    expect(resolve.mock.calls[0]![0]).toMatchObject({ payload: { level: 'REMEDIAL', review_date: '2026-12-20', reason_ids: ['t2'] } })
  })
  it("leaves the account's current level out of the choices on a move from Watch to Remedial", async () => {
    const move: Approval = {
      ...EMAIL, id: 'a17', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Pearl Bay Foods', origin: 'PERSON',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: {
        company_id: 'c3', from_level: 'WATCH', level: 'REMEDIAL', action_plan: 'Weekly calls.', review_date: '2027-01-15',
        note: 'Two more breaches.', rationale: 'Request to move Pearl Bay Foods to Remedial.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [move]) })
    const card = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Proposed: from Watch to Remedial. You may change the plan and review date below.')
    const level = within(card).getByLabelText('Watch level')
    expect(within(level).getAllByRole('option').map((o) => o.textContent)).toEqual(['Remedial'])
    expect(level).toHaveValue('REMEDIAL')
  })

  it('does not tell someone who cannot review the card that they may change its fields', async () => {
    const mine: Approval = {
      ...EMAIL, id: 'a18', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Pearl Bay Foods', origin: 'PERSON',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      can_review: false, review_blocker: 'You asked for this, so someone else must review it.',
      proposed_payload: {
        company_id: 'c3', from_level: 'STANDARD', level: 'WATCH', action_plan: 'Monthly calls.', review_date: '2027-01-15',
        note: 'DSCR breached.', rationale: 'Request to place Pearl Bay Foods on the watchlist.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [mine]) })
    const card = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Proposed: from Standard to Watch.')
    expect(request).not.toHaveTextContent('You may change')
    expect(within(card).getByLabelText('Watch level')).toBeDisabled()
  })

  it('does not claim a current level, or invite edits, on a pending watchlist card the account has moved past', async () => {
    const stale: Approval = {
      ...EMAIL, id: 'a19', action_type: 'PLACE_ON_WATCHLIST', company_name: 'Pearl Bay Foods', origin: 'PERSON',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      approve_blocker: 'The account moved to Watch while this waited (it was proposed from Standard). You can reject this.',
      proposed_payload: {
        company_id: 'c3', from_level: 'STANDARD', level: 'REMEDIAL', action_plan: 'Weekly calls.', review_date: '2027-01-15',
        note: 'Sales collapsed.', rationale: 'Request to place Pearl Bay Foods on Remedial.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [stale]) })
    const card = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent('Proposed: from Standard to Remedial.')
    expect(request).not.toHaveTextContent('Level now')
    expect(request).not.toHaveTextContent('You may change')
    expect(within(card).getByRole('button', { name: 'Approve' })).toHaveAccessibleDescription(stale.approve_blocker!)
  })

  it('shows a renewal task the renewals job asked for, with what it is for', async () => {
    const task: Approval = {
      ...EMAIL, id: 'a14', action_type: 'CREATE_TASK', company_name: 'Falcon Steel', origin: 'SYSTEM',
      initiator_id: null, initiator_name: null,
      proposed_payload: {
        company_id: 'c3', title: 'Prepare renewal pack: Ijara for Falcon Steel, matures 2027-01-16',
        due_date: '2027-01-02', assignee_id: 'u1', kind: 'MATURITY', facility_id: 'f2', due_on: '2027-01-16',
        note: 'Raised by the renewals job.',
        evidence: [{ id: 'f2', kind: 'facility', label: 'Matures', value: '2027-01-16, in 45 days', date: '2027-01-16' }],
        rationale: 'Request to open a preparation task for Falcon Steel.',
      },
      run: { ...EMAIL.run, agent_name: 'proposal', triggered_by_name: null },
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [task]) })
    const card = await screen.findByRole('article', { name: /Falcon Steel/ })
    expect(card).toHaveTextContent('asked for by an automatic check on 26 Nov 2026')
    const request = within(card).getByRole('region', { name: 'The request (locked)' })
    expect(request).toHaveTextContent("For: the facility's renewal (matures 16 Jan 2027). Approving opens a task; nothing renews by itself.")
    expect(request).toHaveTextContent('Note from the automatic check: “Raised by the renewals job.”')
    expect(within(card).getByLabelText('Task')).toHaveValue('Prepare renewal pack: Ijara for Falcon Steel, matures 2027-01-16')
    expect(within(card).getByRole('button', { name: 'Approve' })).toBeEnabled()
  })

  it('says no high alert is open on a watchlist removal only while no blocker says otherwise', async () => {
    const removal: Approval = {
      ...EMAIL, id: 'a15', action_type: 'REMOVE_FROM_WATCHLIST', company_name: 'Pearl Bay Foods', origin: 'PERSON',
      required_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true, reviewer_role: 'CREDIT_OFFICER',
      proposed_payload: {
        company_id: 'c3', from_level: 'WATCH', note: 'Covenants back in line for two quarters.',
        rationale: 'Request to take Pearl Bay Foods off the watchlist.',
      },
      approve_blocker: null,
      run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    const blocked: Approval = {
      ...removal, id: 'a16', company_id: 'c4', company_name: 'Falcon Steel',
      approve_blocker: '1 high or critical alert is still open; resolve it first. You can reject this.',
    }
    renderPage({ 'GET /api/approvals?pending': () => json(200, [removal, blocked]) })
    const clear = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const clearRequest = within(clear).getByRole('region', { name: 'The request (locked)' })
    expect(clearRequest).toHaveTextContent('Proposed: from Watch to Standard. No high alert or unwaived covenant breach is open now.')
    const stale = screen.getByRole('article', { name: /Falcon Steel/ })
    const staleRequest = within(stale).getByRole('region', { name: 'The request (locked)' })
    expect(staleRequest).toHaveTextContent('Proposed: from Watch to Standard.')
    expect(staleRequest).not.toHaveTextContent('after approval')
    expect(staleRequest).not.toHaveTextContent('No high alert')
    expect(within(stale).getByRole('button', { name: 'Approve' })).toHaveAccessibleDescription(blocked.approve_blocker!)
  })

  it('words decided watchlist cards in the past, with no claim about the level or alerts now', async () => {
    const base = {
      ...EMAIL, company_name: 'Pearl Bay Foods', origin: 'PERSON' as const, reviewer_name: 'Omar Haddad',
      resolved_at: '2026-11-27T09:00:00Z', approve_blocker: null, run: { ...EMAIL.run, agent_name: 'proposal' },
    }
    const rejectedRemoval: Approval = {
      ...base, id: 'a20', action_type: 'REMOVE_FROM_WATCHLIST', status: 'REJECTED', review_note: 'A high alert opened.',
      outcome: 'Rejected: nothing was changed',
      proposed_payload: { company_id: 'c3', from_level: 'WATCH', note: 'Covenants back in line.', rationale: 'Take it off.' },
    }
    const approvedPlace: Approval = {
      ...base, id: 'a21', action_type: 'PLACE_ON_WATCHLIST', status: 'APPROVED', company_id: 'c4', company_name: 'Falcon Steel',
      outcome: 'Placed on the watchlist',
      proposed_payload: { company_id: 'c4', from_level: 'STANDARD', level: 'WATCH', note: 'Sales down two quarters.', action_plan: 'Monthly calls', review_date: '2027-03-01', rationale: 'Watch it.' },
    }
    renderPage({
      'GET /api/approvals?pending': () => json(200, []),
      'GET /api/approvals?resolved': () => json(200, [rejectedRemoval, approvedPlace]),
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('tab', { name: 'Decided' }))
    const removal = await screen.findByRole('article', { name: /Pearl Bay Foods/ })
    const removalRequest = within(removal).getByRole('region', { name: 'The request (locked)' })
    expect(removalRequest).toHaveTextContent('Proposed: from Watch to Standard.')
    expect(removalRequest).not.toHaveTextContent('Level now')
    expect(removalRequest).not.toHaveTextContent('No high alert')
    const place = screen.getByRole('article', { name: /Falcon Steel/ })
    const placeRequest = within(place).getByRole('region', { name: 'The request (locked)' })
    expect(placeRequest).toHaveTextContent('Proposed: from Standard to Watch.')
    expect(placeRequest).not.toHaveTextContent('Level now')
    expect(placeRequest).not.toHaveTextContent('You may change')
  })
})
