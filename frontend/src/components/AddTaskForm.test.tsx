import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { inDays } from '@/test/dates'
import { AddTaskButton } from './AddTaskForm'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const ACCOUNTS = [{ id: 'c1', legal_name: 'Falcon Light Steel Fabrication LLC', trading_name: 'Falcon Steel', currency: 'AED' }]

function setup(respond: (req: Request) => Response, companyId?: string) {
  const fetch = vi.fn(async (req: Request) => respond(req))
  vi.stubGlobal('fetch', fetch)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const invalidate = vi.spyOn(qc, 'invalidateQueries')
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <AddTaskButton companyId={companyId} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { fetch, invalidate }
}

const task = { id: 't1', company_id: 'c1', company_name: 'Falcon Steel', deal_id: null, assignee_id: 'u1', assignee_name: 'Layla Rahman', title: 'Call the CFO', due_date: null, status: 'OPEN', source: 'MANUAL' }

afterEach(() => vi.unstubAllGlobals())

describe('AddTaskButton', () => {
  it('adds a task to the account it sits on, leaving the assignee to the server', async () => {
    const { fetch, invalidate } = setup((req) => (req.method === 'POST' ? json(201, task) : json(404, {})), 'c1')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Add task' }))
    const form = screen.getByRole('form', { name: 'New task' })
    expect(within(form).queryByLabelText('Account')).not.toBeInTheDocument()

    await user.click(within(form).getByRole('button', { name: 'Add task' }))
    expect(within(form).getByRole('alert')).toHaveTextContent('at least 3 characters')

    await user.type(within(form).getByLabelText('Task'), 'Call the CFO')
    await user.type(within(form).getByLabelText('Due (optional)'), inDays(2))
    await user.click(within(form).getByRole('button', { name: 'Add task' }))

    expect(await screen.findByRole('status')).toHaveTextContent('Task "Call the CFO" added')
    expect(screen.queryByRole('form', { name: 'New task' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add task' })).toHaveFocus()
    const post = fetch.mock.calls.find(([r]) => r.method === 'POST')![0]
    expect(new URL(post.url).pathname).toBe('/api/tasks')
    expect(await post.json()).toEqual({ company_id: 'c1', title: 'Call the CFO', due_date: inDays(2) })
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['tasks'] })
  })

  it('asks for an account on the Command centre and shows the server refusal', async () => {
    setup((req) =>
      new URL(req.url).pathname === '/api/accounts'
        ? json(200, ACCOUNTS)
        : req.method === 'POST' ? json(422, { detail: 'No such assignee' }) : json(404, {}),
    )
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Add task' }))
    const form = screen.getByRole('form', { name: 'New task' })
    await user.type(within(form).getByLabelText('Task'), 'Chase the audited accounts')
    await user.click(within(form).getByRole('button', { name: 'Add task' }))
    expect(within(form).getByRole('alert')).toHaveTextContent('Choose an account.')

    await user.selectOptions(await within(form).findByLabelText('Account'), 'Falcon Steel')
    await user.click(within(form).getByRole('button', { name: 'Add task' }))
    expect(await within(form).findByText('No such assignee')).toBeInTheDocument()

    await user.click(within(form).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('form')).not.toBeInTheDocument()
  })

  it('refuses a due date in the past', async () => {
    const { fetch } = setup(() => json(404, {}), 'c1')
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Add task' }))
    const form = screen.getByRole('form', { name: 'New task' })
    await user.type(within(form).getByLabelText('Task'), 'Call the CFO')
    await user.type(within(form).getByLabelText('Due (optional)'), inDays(-3))
    await user.click(within(form).getByRole('button', { name: 'Add task' }))
    expect(within(form).getByRole('alert')).toHaveTextContent("can't be in the past")
    expect(fetch).not.toHaveBeenCalled()
  })
})
