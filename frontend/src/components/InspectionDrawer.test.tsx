import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { TraceEvent } from '@/api/agents'
import { InspectionDrawer, TraceTimeline } from './InspectionDrawer'

const AT = '2026-12-01T09:00:00Z'
const HASH = 'a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8e9f0a1b2'

const LLM: TraceEvent = {
  type: 'llm', at: AT, task: 'ews_review.draft', provider: 'anthropic', model: 'claude-test',
  prompt_id: 'ews_review.draft', prompt_version: '3', prompt_hash: HASH, schema_hash: 'f'.repeat(64),
  params: { temperature: 0, max_tokens: 4096 },
  manifest: { fields_sent: ['company.name', 'signals[].kind'], fields_withheld: 4, pseudonymised: true, people: 2 },
  system: 'You draft follow-ups.', system_chars: 21,
  prompt: 'Dear [PERSON_1]', prompt_chars: 9000,
  response: '{"subject":"Catch-up"}', response_chars: 22, stop_reason: 'end_turn',
  input_tokens: 120, output_tokens: 40, ms: 812, cited: ['r1'], rejected_citations: [],
}

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function renderTimeline(trace: TraceEvent[]) {
  render(<TraceTimeline trace={trace} />)
}

afterEach(() => vi.unstubAllGlobals())

describe('TraceTimeline model calls', () => {
  it('labels a repaired attempt as retried and the repair call as attempt 2 of 2', () => {
    renderTimeline([
      {
        ...LLM, attempt: 1, attempts_allowed: 2, outcome: 'repaired', cited: ['r1', 'x'], rejected_citations: ['x'],
        error: { type: 'CitationError', message: 'Output cited 1 record it was not given' },
      },
      { ...LLM, attempt: 2, attempts_allowed: 2, outcome: 'ok' },
    ])
    const first = screen.getByRole('listitem', { name: 'Model call: ews_review.draft, attempt 1 of 2, retried' })
    expect(first).toHaveTextContent('(retried)')
    expect(first).toHaveTextContent('Attempt1 of 2 · answer rejected, asked again')
    expect(first).toHaveTextContent('The answer was rejected: CitationError')
    expect(first).toHaveTextContent('The model was asked again')
    expect(first).not.toHaveTextContent('The call failed')
    const second = screen.getByRole('listitem', { name: 'Model call: ews_review.draft, attempt 2 of 2 (repair)' })
    expect(second).toHaveTextContent('Attempt2 of 2 (repair) · answer used')
  })

  it('marks a last attempt that failed as failed', () => {
    renderTimeline([{ ...LLM, attempt: 2, attempts_allowed: 2, outcome: 'failed', error: { type: 'ModelOutputError', message: 'title: Field required' } }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft, attempt 2 of 2 (repair), failed' })
    expect(step).toHaveTextContent('Attempt2 of 2 (repair) · failed')
    expect(step).toHaveTextContent('The call failed: ModelOutputError')
  })

  it('says nothing about attempts when the first answer was used', () => {
    renderTimeline([{ ...LLM, attempt: 1, attempts_allowed: 2, outcome: 'ok' }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    expect(step).not.toHaveTextContent('Attempt')
  })

  it('shows the prompt fingerprint, model and parameters, and the manifest', () => {
    renderTimeline([LLM])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    expect(step).toHaveTextContent('ews_review.draft v3 · a1b2c3d')
    expect(step).toHaveTextContent('anthropic · claude-test · temperature 0, max_tokens 4096')
    expect(step).toHaveTextContent('120 in / 40 out tokens · 812 ms · 1 record cited')
    const sent = within(step).getByRole('region', { name: 'Sent to the model' })
    expect(sent).toHaveTextContent('2 fields, 4 fields withheld · names pseudonymised (2 people)')
    expect(within(sent).queryByText('signals[].kind')).not.toBeInTheDocument()
  })

  it('opens the field paths, the prompt sent and the raw response on demand', async () => {
    renderTimeline([LLM])
    const user = userEvent.setup()
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })

    await user.click(within(step).getByRole('button', { name: 'Field paths sent' }))
    expect(within(step).getByText('signals[].kind')).toBeVisible()

    const prompt = within(step).getByRole('button', { name: 'Prompt sent' })
    expect(prompt).toHaveAttribute('aria-expanded', 'false')
    expect(within(step).queryByText('You draft follow-ups.')).not.toBeInTheDocument()
    await user.click(prompt)
    expect(prompt).toHaveAttribute('aria-expanded', 'true')
    expect(step).toHaveTextContent('You draft follow-ups.')
    expect(step).toHaveTextContent('Person names were replaced by tokens such as [PERSON_1]')
    // The user prompt was capped in the trace: say so, with the full length.
    expect(step).toHaveTextContent('Truncated: showing the first 15 of 9,000 characters.')

    // Each captured text scrolls inside a focusable group named by its visible label, so keyboard
    // users can reach the hidden part of a long prompt or answer.
    const userPrompt = within(step).getByRole('group', { name: 'User prompt' })
    expect(userPrompt).toHaveAttribute('tabindex', '0')
    expect(userPrompt).toHaveClass('max-h-64', 'overflow-auto')

    await user.click(within(step).getByRole('button', { name: 'Raw response' }))
    const answer = within(step).getByRole('group', { name: 'Answer (stop reason: end_turn)' })
    expect(answer).toHaveTextContent('{"subject":"Catch-up"}')
    expect(answer).toHaveAttribute('tabindex', '0')
  })

  it('shows the input and output of a tool step in a focusable, named scroll group', async () => {
    render(<TraceTimeline trace={[{ type: 'tool', at: AT, name: 'load_financials', input: { company_id: 'c1' }, output: { months: 12 } }]} />)
    await userEvent.setup().click(screen.getByText('Input and output'))
    const json = screen.getByRole('group', { name: 'Input and output of load_financials' })
    expect(json).toHaveAttribute('tabindex', '0')
    expect(json).toHaveTextContent('"months": 12')
  })

  it('says when a task was not pseudonymised, and shows provider defaults for mock', async () => {
    renderTimeline([{ ...LLM, provider: 'mock', model: 'mock', params: {}, prompt_chars: 15, manifest: { fields_sent: [], fields_withheld: 0, pseudonymised: false, people: 0 } }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    expect(step).toHaveTextContent('mock · provider defaults')
    expect(step).toHaveTextContent('0 fields, 0 fields withheld · not pseudonymised')
    expect(within(step).queryByRole('button', { name: 'Field paths sent' })).not.toBeInTheDocument()
    await userEvent.setup().click(within(step).getByRole('button', { name: 'Prompt sent' }))
    expect(step).not.toHaveTextContent('Truncated')
    expect(step).not.toHaveTextContent('Person names were replaced')
  })

  it('shows a failed call with its error and no answer', async () => {
    const failed: TraceEvent = {
      type: 'llm', at: AT, task: 'briefing.synthesize', provider: 'openai_compatible',
      prompt_id: 'briefing.synthesize', prompt_version: '2', prompt_hash: HASH, params: { temperature: 0 },
      system: 'S', system_chars: 1, prompt: 'P', prompt_chars: 1,
      error: { type: 'TimeoutError', message: 'The model did not answer in time' },
    }
    renderTimeline([failed])
    const step = screen.getByRole('listitem', { name: 'Model call: briefing.synthesize, failed' })
    expect(step).toHaveTextContent('(failed)')
    expect(step).toHaveTextContent('The call failed: TimeoutError')
    expect(step).toHaveTextContent('The model did not answer in time')
    expect(step).not.toHaveTextContent('cited')
    await userEvent.setup().click(within(step).getByRole('button', { name: 'Raw response' }))
    expect(step).toHaveTextContent('Not recorded.')
  })

  it('still renders a call traced before prompts were versioned', () => {
    renderTimeline([{ type: 'llm', at: AT, provider: 'mock', model: 'mock', input_tokens: 1, output_tokens: 1, ms: 0, cited: [], rejected_citations: ['x'] }])
    const step = screen.getByRole('listitem', { name: 'Model call' })
    expect(step).not.toHaveTextContent(/Prompt\b/)
    // no params key: never claim provider defaults for parameters that were not captured
    expect(step).toHaveTextContent('mock · parameters not recorded')
    expect(step).not.toHaveTextContent('provider defaults')
    expect(within(step).queryByRole('button')).not.toBeInTheDocument()
    expect(step).toHaveTextContent('Rejected 1 citation')
  })

  it('counts every rejected citation, not just the 20 ids the trace keeps', () => {
    const shown = Array.from({ length: 20 }, (_, i) => `made-up-${String(i)}`)
    renderTimeline([{ ...LLM, rejected_citations: shown, rejected_citations_count: 45 }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    expect(step).toHaveTextContent("Rejected 45 citations to records it wasn't given")
    expect(step).not.toHaveTextContent('Rejected 20')
  })
})

describe('TraceTimeline system prompt as sent', () => {
  it('shows what json_mode appended to the system prompt after the prompt file text', async () => {
    const schema = '\n\nAnswer with JSON matching this schema: {"type":"object"}'
    renderTimeline([{ ...LLM, system_suffix: schema.slice(0, 20), system_suffix_chars: schema.length }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    await userEvent.setup().click(within(step).getByRole('button', { name: 'Prompt sent' }))
    expect(step).toHaveTextContent('You draft follow-ups.')
    expect(step).toHaveTextContent('Added to the system prompt by the provider (json_mode: the JSON schema)')
    expect(step).toHaveTextContent('Answer with JSON')
    // the suffix was capped in the trace: say so
    expect(step).toHaveTextContent(`Truncated: showing the first 20 of ${String(schema.length)} characters.`)
  })

  it('shows a rewritten system prompt as the one sent, with the prompt file text on demand', async () => {
    renderTimeline([{ ...LLM, system_sent: 'Rewritten: you draft follow-ups in JSON.', system_sent_chars: 40 }])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    const user = userEvent.setup()
    await user.click(within(step).getByRole('button', { name: 'Prompt sent' }))
    expect(step).toHaveTextContent('System prompt (as sent, rewritten by the provider)')
    expect(step).toHaveTextContent('Rewritten: you draft follow-ups in JSON.')
    expect(within(step).queryByText('You draft follow-ups.')).not.toBeInTheDocument()
    await user.click(within(step).getByRole('button', { name: 'Prompt file text (before the provider rewrote it)' }))
    expect(within(step).getByText('You draft follow-ups.')).toBeVisible()
  })

  it('adds nothing when the provider sent the prompt as written', async () => {
    renderTimeline([LLM])
    const step = screen.getByRole('listitem', { name: 'Model call: ews_review.draft' })
    await userEvent.setup().click(within(step).getByRole('button', { name: 'Prompt sent' }))
    expect(step).not.toHaveTextContent('Added to the system prompt')
    expect(step).not.toHaveTextContent('as sent')
  })
})

describe('TraceTimeline guard steps', () => {
  it('shows passed, warning and failed guards, and the pseudonymisation check, with findings', () => {
    renderTimeline([
      { type: 'guard', at: AT, guard: 'pseudonymisation', task: 't', passed: true, blocking: true, findings: [] },
      { type: 'guard', at: AT, guard: 'client_language', task: 't', passed: true, blocking: true, findings: [] },
      {
        type: 'guard', at: AT, guard: 'number_grounding', task: 't', passed: false, blocking: false,
        findings: [{ field: 'summary', span: '42%', reason: 'Number not in the facts' }],
      },
      {
        type: 'guard', at: AT, guard: 'pseudonymisation', task: 't', passed: false, blocking: true,
        findings: [{ field: 'body', span: '[PERSON_9]', reason: 'Unknown token' }],
      },
    ])
    expect(screen.getByRole('listitem', { name: 'Pseudonymisation: passed' })).toHaveTextContent('Every name token in the answer was restored.')
    expect(screen.getByRole('listitem', { name: 'Guard client_language: passed' })).toHaveTextContent('Passed')
    const warn = screen.getByRole('listitem', { name: 'Guard number_grounding: warning' })
    expect(warn).toHaveTextContent('Warning')
    expect(warn).toHaveTextContent('summary: Number not in the facts (“42%”)')
    const failed = screen.getByRole('listitem', { name: 'Pseudonymisation: failed' })
    expect(failed).toHaveTextContent('Blocking: the run stopped before a person saw the output.')
    expect(failed).toHaveTextContent('body: Unknown token (“[PERSON_9]”)')
  })
})

describe('InspectionDrawer', () => {
  function renderDrawer(respond: () => Response) {
    vi.stubGlobal('fetch', vi.fn(async () => respond()))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={qc}>
        <MemoryRouter>
          <InspectionDrawer runId="r1" onClose={() => {}} />
        </MemoryRouter>
      </QueryClientProvider>,
    )
  }

  it('loads a run and shows its model call and guard steps', async () => {
    renderDrawer(() => json(200, {
      id: 'r1', thread_id: 'ews_review:abcdef1234', agent_name: 'ews_review', status: 'AWAITING_APPROVAL',
      company_id: 'c1', company_name: 'Falcon Steel', deal_id: null, parent_run_id: null, triggered_by_name: 'Layla Rahman',
      created_at: AT, finished_at: null, result: null, cited_records: [], approval_ids: [],
      trace: [LLM, { type: 'guard', at: AT, guard: 'number_grounding', task: 'ews_review.draft', passed: true, blocking: false, findings: [] }],
    }))
    const dialog = screen.getByRole('dialog', { name: 'Agent run' })
    expect(within(dialog).getByRole('status')).toHaveTextContent('Loading')
    expect(await within(dialog).findByRole('listitem', { name: 'Model call: ews_review.draft' })).toBeInTheDocument()
    expect(within(dialog).getByRole('listitem', { name: 'Guard number_grounding: passed' })).toBeInTheDocument()
  })

  it('shows an error when the run cannot be loaded', async () => {
    renderDrawer(() => json(404, { detail: 'Agent run not found' }))
    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't load this.")
  })
})
