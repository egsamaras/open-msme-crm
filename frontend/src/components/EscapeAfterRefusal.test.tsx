import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent, { type UserEvent } from '@testing-library/user-event'
import type { ReactElement } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ReviewDue } from '@/api/renewals'
import { meKey } from '@/auth'
import { AgentRegisterPage } from '@/pages/AgentRegisterPage'
import { AddTaskButton } from './AddTaskForm'
import { NewDealButton } from './NewDealDialog'
import { ResetDemoButton } from './ResetDemoButton'
import { ReviewsDueCard } from './ReviewsDueCard'

/** Long enough for jsdom, like a browser, to drop focus from a button disabled while it waits. */
const SLOW_MS = 100

const REVIEW: ReviewDue = {
  kind: 'ANNUAL_REVIEW', company_id: 'c1', company_name: 'Pearl Bay Foods', currency: 'BHD', facility_id: null,
  product: null, sanctioned_limit: null, due_date: '2026-11-22', days_left: -10,
  subject_key: 'review:c1:2026-11-22', proposal_state: 'NOT_PROPOSED', proposed_on: null, approval_id: null,
  open_renewal_deal_id: null, can_propose_task: true, can_start_renewal_deal: false, can_record_review: true,
}

type Case = {
  name: string
  page: ReactElement
  open: string
  /** The dialog, or the form for "Add task", which opens in place. */
  role: 'dialog' | 'form'
  submit: string
  fill?: (user: UserEvent, box: HTMLElement) => Promise<void>
}

const CASES: Case[] = [
  {
    name: 'new deal',
    page: <NewDealButton account={{ id: 'c1', name: 'Falcon Steel', currency: 'AED' }} onCreated={() => {}} />,
    open: 'New deal', role: 'dialog', submit: 'Create deal',
    fill: async (user, box) => {
      await user.type(within(box).getByLabelText('Title'), 'LC line')
      await user.selectOptions(within(box).getByLabelText('Product'), 'Trade finance (LC)')
      await user.type(within(box).getByLabelText('Requested amount (AED)'), '500000')
    },
  },
  {
    name: 'add task',
    page: <AddTaskButton companyId="c1" />,
    open: 'Add task', role: 'form', submit: 'Add task',
    fill: (user, box) => user.type(within(box).getByLabelText('Task'), 'Call the CFO'),
  },
  {
    name: 'annual review',
    page: <ReviewsDueCard items={[REVIEW]} showCompany />,
    open: 'Record annual review', role: 'dialog', submit: 'Record review',
    fill: (user, box) => user.type(within(box).getByLabelText('What the review covered'), 'Accounts and covenants reviewed.'),
  },
  {
    name: 'pause agents',
    page: <AgentRegisterPage />,
    open: 'Pause all agents', role: 'dialog', submit: 'Pause',
    fill: (user, box) => user.type(within(box).getByRole('textbox', { name: 'Reason' }), 'Incident 42'),
  },
  { name: 'reset demo data', page: <ResetDemoButton />, open: 'Reset demo data', role: 'dialog', submit: 'Wipe and re-seed' },
]

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

afterEach(() => vi.unstubAllGlobals())

describe('a slow request the server refuses', () => {
  it.each(CASES)('keeps focus on the button and Escape working: $name', async ({ page, open, role, submit, fill }) => {
    const admin = { id: 'u1', email: 'admin@demo.local', full_name: 'Demo Admin', role: 'ADMIN', branch: null }
    let posts = 0
    vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
      const path = new URL(req.url).pathname
      if (req.method === 'POST') {
        posts += 1
        await new Promise((done) => setTimeout(done, SLOW_MS))
        return json(409, { detail: 'Refused by the server' })
      }
      if (path === '/api/auth/session') return json(200, { user: admin })
      if (path === '/api/agents/controls') return json(200, [])
      if (path === '/api/agents/register') return json(200, { agents: [] })
      return json(404, { detail: 'not mocked' })
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    qc.setQueryData(meKey, admin)
    render(<QueryClientProvider client={qc}><MemoryRouter>{page}</MemoryRouter></QueryClientProvider>)

    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: open }))
    const box = screen.getByRole(role)
    await fill?.(user, box)
    const button = within(box).getByRole('button', { name: submit })
    await user.click(button)
    await vi.waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'true'))
    // It still takes a press while it waits, but sends nothing more.
    await user.click(button)

    expect(await within(box).findByRole('alert')).toHaveTextContent('Refused by the server')
    expect(posts).toBe(1)
    expect(button).toHaveFocus()
    expect(button).not.toHaveAttribute('aria-disabled', 'true')
    await user.keyboard('{Escape}')
    expect(screen.queryByRole(role)).not.toBeInTheDocument()
  })
})
