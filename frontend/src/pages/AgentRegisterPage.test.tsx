import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { AgentCard } from '@/api/agents'
import { AgentRegisterPage } from './AgentRegisterPage'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const HASH = 'a'.repeat(64)

const CAM: AgentCard = {
  name: 'cam_draft',
  title: 'Credit memo drafter',
  purpose: 'Drafts the six sections of a credit memo.',
  owner_role: 'CREDIT_OFFICER',
  development_only: false,
  development_only_reason: null,
  llm_tasks: [
    {
      task: 'cam_draft.sections',
      purpose: 'Draft the credit appraisal memo sections.',
      prompt_id: 'cam_draft.sections',
      prompt_version: '2',
      prompt_hash: HASH,
      data_categories: [
        { name: 'deal', fields: ['id', 'title'] },
        { name: 'calculated', fields: [] },
      ],
      pseudonymised: true,
      people_masked: ['owners[].name'],
      not_pseudonymised_reason: null,
      guards: [
        { name: 'citation_check', blocking: true, description: 'Cited ids must be ones it was given.' },
        { name: 'number_grounding', blocking: false, description: 'Figures must be ones it was given.' },
      ],
      mock_handler: true,
    },
  ],
  data_categories: ['deal', 'calculated'],
  pseudonymised: true,
  proposes: [{ action: 'SUBMIT_CAM', approval_roles: ['CREDIT_OFFICER', 'ADMIN'], four_eyes: true }],
  writes_without_approval: [],
  guards: ['citation_check', 'number_grounding'],
  limitations: ['The scorecard grade is indicative.'],
  providers: ['mock', 'anthropic', 'openai_compatible'],
}

const SCAN: AgentCard = {
  ...CAM,
  name: 'ews_scan',
  title: 'Portfolio scan',
  purpose: 'Checks accounts against fixed rules.',
  llm_tasks: [],
  data_categories: [],
  pseudonymised: null,
  proposes: [],
  writes_without_approval: ['Creates early-warning signals.'],
  guards: [],
  limitations: ['Thresholds are fixed.'],
  providers: [],
}

const DEMO: AgentCard = {
  ...CAM,
  name: 'demo_followup',
  title: 'Follow-up suggester (demo)',
  development_only: true,
  development_only_reason: 'Started only from a development route.',
  owner_role: 'RM',
  pseudonymised: false,
  proposes: [{ action: 'CREATE_TASK', approval_roles: ['RM', 'ADMIN'], four_eyes: false }],
  llm_tasks: [
    {
      ...CAM.llm_tasks[0]!,
      task: 'demo_followup.draft',
      pseudonymised: false,
      people_masked: [],
      not_pseudonymised_reason: 'the facts hold no person names',
    },
  ],
}

type Routes = Record<string, (req: Request) => Response | Promise<Response>>

const ADMIN = { id: 'u9', email: 'admin@demo.local', full_name: 'Demo Admin', role: 'ADMIN', branch: null }
const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }

/** `respond` answers the register; `routes` ("METHOD /path") override the defaults: a signed-in RM, nothing paused. */
function renderPage(respond: () => Response | Promise<Response>, routes: Routes = {}) {
  const all: Routes = {
    'GET /api/agents/register': respond,
    'GET /api/auth/session': () => json(200, { user: RM }),
    'GET /api/agents/controls': () => json(200, []),
    ...routes,
  }
  const fetch = vi.fn(async (req: Request) => {
    const handler = all[`${req.method} ${new URL(req.url).pathname}`]
    return handler ? handler(req) : json(404, { detail: 'not mocked' })
  })
  vi.stubGlobal('fetch', fetch)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <AgentRegisterPage />
    </QueryClientProvider>,
  )
  return Object.assign(fetch, { qc })
}

afterEach(() => vi.unstubAllGlobals())

describe('AgentRegisterPage', () => {
  it('shows a loading state, then one card per agent', async () => {
    renderPage(() => json(200, { agents: [CAM, SCAN, DEMO] }))
    expect(screen.getByRole('status')).toHaveTextContent('Loading the agent register…')
    expect(await screen.findByRole('article', { name: 'Credit memo drafter' })).toBeInTheDocument()
    expect(screen.getAllByRole('article').map((a) => within(a).getByRole('heading', { level: 2 }).textContent)).toEqual([
      'Credit memo drafter',
      'Portfolio scan',
      'Follow-up suggester (demo)',
    ])
  })

  it('renders the actions, approval roles, four-eyes and LLM task details of a card', async () => {
    renderPage(() => json(200, { agents: [CAM] }))
    const card = await screen.findByRole('article', { name: 'Credit memo drafter' })
    const actions = within(card).getByRole('table', { name: 'Actions Credit memo drafter may propose' })
    // It scrolls sideways inside a focusable group with its own shorter name (not the table's again).
    const scroller = within(card).getByRole('group', { name: 'Action table' })
    expect(scroller).toHaveAttribute('tabindex', '0')
    expect(within(scroller).getByRole('table')).toBe(actions)
    const row = within(actions).getByRole('row', { name: /Submit a credit memo/ })
    expect(row).toHaveTextContent('Credit officer or Admin')
    expect(row).toHaveTextContent('Yes, not the initiator')
    expect(within(card).getByText('Owner: Credit officer')).toBeInTheDocument()
    expect(within(card).getByText('Names pseudonymised')).toBeInTheDocument()

    const task = within(card).getByRole('region', { name: 'cam_draft.sections' })
    expect(task).toHaveTextContent('cam_draft.sections version 2')
    expect(within(task).getByText(HASH)).toBeInTheDocument()
    const data = within(task).getByRole('list', { name: 'Data sent for cam_draft.sections' })
    expect(within(data).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['deal (id, title)', 'calculated'])
    expect(task).toHaveTextContent('Yes: names at owners[].name go to the model as tokens')
    const guards = within(task).getByRole('list', { name: 'Guards for cam_draft.sections' })
    expect(within(guards).getByText('citation_check').parentElement).toHaveTextContent('blocks')
    expect(within(guards).getByText('number_grounding').parentElement).toHaveTextContent('warns')
    expect(task).toHaveTextContent('Yes, runs with no API key')
    expect(within(card).getByRole('list', { name: 'Known limitations of Credit memo drafter' })).toHaveTextContent(
      'The scorecard grade is indicative.',
    )
    expect(within(card).getByText('openai_compatible')).toBeInTheDocument()
  })

  it('says when an agent proposes nothing, calls no model and writes on its own', async () => {
    renderPage(() => json(200, { agents: [SCAN] }))
    const card = await screen.findByRole('article', { name: 'Portfolio scan' })
    expect(within(card).getByText('None: nothing it produces needs an approval.')).toBeInTheDocument()
    expect(within(card).getByText('None: this agent calls no model.')).toBeInTheDocument()
    expect(within(card).getByText('No model calls')).toBeInTheDocument()
    expect(within(card).getByRole('list', { name: 'Writes Portfolio scan makes without approval' })).toHaveTextContent(
      'Creates early-warning signals.',
    )
    expect(within(card).queryByRole('table')).not.toBeInTheDocument()
  })

  it('marks a development-only agent and gives the reason a task is not pseudonymised', async () => {
    renderPage(() => json(200, { agents: [DEMO] }))
    const card = await screen.findByRole('article', { name: 'Follow-up suggester (demo)' })
    expect(within(card).getByText('Development only')).toBeInTheDocument()
    expect(within(card).getByText('Started only from a development route.')).toBeInTheDocument()
    expect(within(card).getByText('Not pseudonymised')).toBeInTheDocument()
    expect(within(card).getByRole('region', { name: 'demo_followup.draft' })).toHaveTextContent(
      'No. The facts hold no person names',
    )
    expect(within(card).getByRole('row', { name: /Create a task/ })).toHaveTextContent('Relationship manager or Admin')
  })

  it('shows an empty state when no agents are registered', async () => {
    renderPage(() => json(200, { agents: [] }))
    expect(await screen.findByText('No agents registered')).toBeInTheDocument()
  })

  it('shows an error with a retry that loads the register', async () => {
    let calls = 0
    const fetch = renderPage(() => (++calls === 1 ? json(500, { detail: 'Register unavailable' }) : json(200, { agents: [CAM] })))
    expect(await screen.findByRole('alert')).toHaveTextContent('Register unavailable')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('article', { name: 'Credit memo drafter' })).toBeInTheDocument()
    expect(fetch.mock.calls.filter(([r]) => new URL((r as Request).url).pathname === '/api/agents/register')).toHaveLength(2)
  })

  it('shows no pause controls to anyone but an admin', async () => {
    renderPage(() => json(200, { agents: [CAM] }))
    const card = await screen.findByRole('article', { name: 'Credit memo drafter' })
    expect(within(card).queryByRole('button', { name: /Pause/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Pause all agents' })).not.toBeInTheDocument()
    expect(screen.queryByRole('region', { name: 'Kill switch' })).not.toBeInTheDocument()
  })

  it('lets an admin pause one agent with a reason, then shows it paused', async () => {
    let controls: unknown[] = []
    const bodies: unknown[] = []
    renderPage(() => json(200, { agents: [CAM, SCAN] }), {
      'GET /api/auth/session': () => json(200, { user: ADMIN }),
      'GET /api/agents/controls': () => json(200, controls),
      'POST /api/agents/controls/pause': async (req) => {
        const body = (await req.json()) as { agent_name: string; reason: string }
        bodies.push(body)
        const row = { agent_name: body.agent_name, title: 'Credit memo drafter', paused: true, reason: body.reason, changed_by_name: 'Demo Admin', changed_at: '2026-12-01T09:30:00Z' }
        controls = [row]
        return json(200, row)
      },
    })
    const user = userEvent.setup()
    const card = await screen.findByRole('article', { name: 'Credit memo drafter' })
    await user.click(await within(card).findByRole('button', { name: 'Pause Credit memo drafter' }))

    const dialog = screen.getByRole('dialog', { name: 'Pause Credit memo drafter?' })
    const reason = within(dialog).getByRole('textbox', { name: 'Reason' })
    expect(reason).toHaveFocus()
    const submit = within(dialog).getByRole('button', { name: 'Pause' })
    expect(submit).toBeDisabled()
    await user.type(reason, '  Scorecard under validation  ')
    await user.click(submit)

    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(bodies).toEqual([{ agent_name: 'cam_draft', reason: 'Scorecard under validation' }])
    expect(await within(card).findByText('Paused')).toBeInTheDocument()
    expect(card).toHaveTextContent('Paused by Demo Admin on')
    expect(card).toHaveTextContent('Scorecard under validation')
    expect(within(card).getByRole('button', { name: 'Resume Credit memo drafter' })).toBeInTheDocument()
    // Other agents keep running.
    const scan = screen.getByRole('article', { name: 'Portfolio scan' })
    expect(within(scan).getByRole('button', { name: 'Pause Portfolio scan' })).toBeInTheDocument()
  })

  it('lets an admin resume every agent, and shows why it failed', async () => {
    const global = { agent_name: null, title: 'All agents', paused: true, reason: 'Incident 42', changed_by_name: 'Demo Admin', changed_at: '2026-12-01T09:30:00Z' }
    let fail = true
    renderPage(() => json(200, { agents: [CAM] }), {
      'GET /api/auth/session': () => json(200, { user: ADMIN }),
      'GET /api/agents/controls': () => json(200, fail ? [global] : [{ ...global, paused: false, reason: 'Fixed' }]),
      'POST /api/agents/controls/resume': () => {
        if (fail) { fail = false; return json(409, { detail: 'The global pause is not on' }) }
        return json(200, { ...global, paused: false, reason: 'Fixed' })
      },
    })
    const user = userEvent.setup()
    const panel = await screen.findByRole('region', { name: 'Kill switch' })
    expect(panel).toHaveTextContent('Every agent is paused.')
    expect(panel).toHaveTextContent('Paused by Demo Admin on')
    await user.click(within(panel).getByRole('button', { name: 'Resume all agents' }))
    const dialog = screen.getByRole('dialog', { name: 'Resume all agents?' })
    await user.type(within(dialog).getByRole('textbox', { name: 'Reason' }), 'Fixed')
    await user.click(within(dialog).getByRole('button', { name: 'Resume' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The global pause is not on')

    await user.click(within(dialog).getByRole('button', { name: 'Resume' }))
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await within(panel).findByRole('button', { name: 'Pause all agents' })).toBeInTheDocument()
  })

  it('reloads the real pause state after a conflict, so a stale toggle does not keep failing', async () => {
    // Another admin resumed every agent after this page loaded: the server now says not paused.
    const global = { agent_name: null, title: 'All agents', paused: true, reason: 'Incident 42', changed_by_name: 'Demo Admin', changed_at: '2026-12-01T09:30:00Z' }
    let resumedElsewhere = false
    const { qc } = renderPage(() => json(200, { agents: [CAM] }), {
      'GET /api/auth/session': () => json(200, { user: ADMIN }),
      'GET /api/agents/controls': () => json(200, [resumedElsewhere ? { ...global, paused: false, reason: 'Fixed' } : global]),
      'POST /api/agents/controls/resume': () => json(409, { detail: 'The global pause is not on' }),
    })
    // The banner's /api/info (read by the layout, not this page) must be marked stale too.
    qc.setQueryData(['info'], { agents: { paused: [global], blocked: {} } })
    const user = userEvent.setup()
    const panel = await screen.findByRole('region', { name: 'Kill switch' })
    await user.click(within(panel).getByRole('button', { name: 'Resume all agents' }))
    const dialog = screen.getByRole('dialog', { name: 'Resume all agents?' })
    await user.type(within(dialog).getByRole('textbox', { name: 'Reason' }), 'Fixed')
    resumedElsewhere = true
    await user.click(within(dialog).getByRole('button', { name: 'Resume' }))
    expect(await within(dialog).findByRole('alert')).toHaveTextContent('The global pause is not on')
    await user.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(await within(panel).findByRole('button', { name: 'Pause all agents' })).toBeInTheDocument()
    expect(qc.getQueryState(['info'])?.isInvalidated).toBe(true)
  })

  it('closes the reason dialog on Cancel and Escape without changing anything', async () => {
    const post = vi.fn(() => json(200, {}))
    renderPage(() => json(200, { agents: [CAM] }), {
      'GET /api/auth/session': () => json(200, { user: ADMIN }),
      'POST /api/agents/controls/pause': post,
    })
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Pause all agents' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Pause all agents' }))
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(post).not.toHaveBeenCalled()
  })

  it('shows a paused agent to everyone, and an error if the pause state cannot load', async () => {
    let calls = 0
    renderPage(() => json(200, { agents: [CAM] }), {
      'GET /api/agents/controls': () =>
        ++calls === 1
          ? json(500, { detail: 'Controls unavailable' })
          : json(200, [{ agent_name: 'cam_draft', title: 'Credit memo drafter', paused: true, reason: 'Scorecard under validation', changed_by_name: 'Demo Admin', changed_at: '2026-12-01T09:30:00Z' }]),
    })
    expect(await screen.findByRole('alert')).toHaveTextContent('Controls unavailable')
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    const card = await screen.findByRole('article', { name: 'Credit memo drafter' })
    expect(await within(card).findByText('Paused')).toBeInTheDocument()
    expect(card).toHaveTextContent('Scorecard under validation')
    expect(within(card).queryByRole('button', { name: /Resume/ })).not.toBeInTheDocument()
  })
})
