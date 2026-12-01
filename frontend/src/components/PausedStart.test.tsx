import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { DealDetail } from '@/api/queries'
import { BriefingButton } from './BriefingPanel'
import { CamPanel } from './CamPanel'
import { DemoAgentPanel } from './DemoAgentPanel'
import { CheckButton, UploadForm } from './KybPanel'
import { ScanPanel } from './ScanPanel'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

const RM = { id: 'u1', email: 'rm@demo.local', full_name: 'Layla Rahman', role: 'RM', branch: null }
const INFO = { environment: 'development', llm_provider: 'mock', dev_persona_switch: true, default_currency: 'BHD' }

/** Renders `ui` with /api/info reporting `blocked` (agent name to reason); any POST is recorded. */
function setup(ui: ReactNode, blocked: Record<string, string>) {
  const posts: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (req: Request) => {
    const path = new URL(req.url).pathname
    if (req.method === 'POST') {
      posts.push(path)
      return json(503, { detail: 'paused' })
    }
    if (path === '/api/info') return json(200, { ...INFO, agents: { paused: [], blocked } })
    if (path === '/api/auth/session') return json(200, { user: RM })
    return json(404, { detail: 'not mocked' })
  }))
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>)
  return posts
}

afterEach(() => vi.unstubAllGlobals())

describe('start buttons while an agent is paused', () => {
  it('disables the portfolio scan with the reason, including a paused review', async () => {
    const why = 'Early-warning review is paused, and Portfolio scan starts it: Outreach wording under review'
    const posts = setup(<ScanPanel />, { ews_scan: why })
    const button = screen.getByRole('button', { name: 'Run portfolio scan' })
    await vi.waitFor(() => expect(button).toBeDisabled())
    expect(button).toHaveAccessibleDescription(why)
    await userEvent.click(button)
    expect(posts).toEqual([])
  })

  it('disables the briefing, the demo agent, both KYB starts and the credit memo with their reasons', async () => {
    setup(
      <>
        <BriefingButton companyId="c1" companyName="Falcon Steel" />
        <DemoAgentPanel companyId="c1" />
        <CheckButton companyId="c1" documentId="d1" />
        <UploadForm companyId="c1" />
        <CamPanel deal={{ id: 'd1', stage: 'CREDIT_UNDERWRITING', draft_cam: null, cam_run_status: null, cam_run_id: null } as unknown as DealDetail} />
      </>,
      {
        briefing: 'All agents are paused: Incident 42',
        demo_followup: 'All agents are paused: Incident 42',
        kyb_intake: 'All agents are paused: Incident 42',
        cam_draft: 'All agents are paused: Incident 42',
      },
    )
    for (const name of ['Prepare briefing', 'Run agent', 'Run KYB check', 'Upload and check', 'Draft credit memo']) {
      const button = screen.getByRole('button', { name })
      await vi.waitFor(() => expect(button).toBeDisabled())
      expect(button).toHaveAccessibleDescription('All agents are paused: Incident 42')
    }
  })

  it('leaves a start button enabled when only another agent is paused', async () => {
    setup(<ScanPanel />, { briefing: 'Pre-meeting briefing is paused: Prompt change' })
    await screen.findByText(/your accounts/)
    expect(screen.getByRole('button', { name: 'Run portfolio scan' })).toBeEnabled()
    expect(screen.queryByText(/Prompt change/)).not.toBeInTheDocument()
  })
})
