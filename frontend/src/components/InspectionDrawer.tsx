import { AlertTriangle, Bot, ChevronRight, CirclePause, CirclePlay, Database, ShieldAlert, ShieldCheck, ShieldX, Wrench, X } from 'lucide-react'
import { useEffect, useId, useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router'
import { useAgentRun, type TraceEvent } from '@/api/agents'
import { CamView, type Cam } from '@/components/CamView'
import { Badge, ErrorState, Loading, ScrollArea } from '@/components/ui'
import { AGENT_LABEL, RUN_TONE, shortHash } from '@/lib/agents'
import { countOf, titleCase } from '@/lib/format'

function time(iso: string): string {
  return new Date(iso).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

/** Long JSON scrolls inside a focusable group, so keyboard users can reach all of it. */
function Json({ value, label }: { value: unknown; label: string }) {
  return (
    <ScrollArea label={label} className="mt-1 max-h-48 overflow-auto rounded-md bg-slate-50 p-2">
      <pre className="text-xs leading-relaxed text-slate-700">{JSON.stringify(value, null, 2)}</pre>
    </ScrollArea>
  )
}

function Step({ icon, title, at, label, children }: { icon: ReactNode; title: ReactNode; at: string; label?: string; children?: ReactNode }) {
  return (
    <li aria-label={label} className="relative pb-4 pl-8">
      <span className="absolute left-0 top-0.5 grid size-6 place-items-center rounded-full bg-white ring-1 ring-slate-200">{icon}</span>
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium">{title}</span>
        <span className="text-xs tabular-nums text-slate-500">{time(at)}</span>
      </div>
      {children}
    </li>
  )
}

/** A collapsible section, closed at first: a real button, so it has a role and a name. */
function Disclosure({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  const id = useId()
  return (
    <div className="mt-1 text-xs">
      <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)} className="inline-flex items-center gap-1 text-slate-600 hover:text-slate-900">
        <ChevronRight className={`size-3.5 transition-transform ${open ? 'rotate-90' : ''}`} aria-hidden />
        {label}
      </button>
      <div id={id} hidden={!open} className="mt-1 space-y-2 pl-4">
        {open && children}
      </div>
    </div>
  )
}

const str = (v: unknown): string | null => (typeof v === 'string' && v !== '' ? v : null)
const num = (v: unknown): number | null => (typeof v === 'number' ? v : null)

/** One captured text (a prompt or the answer), with a note when the trace kept only part of it. */
function TracedText({ label, text, chars }: { label: string; text: unknown; chars: unknown }) {
  const value = typeof text === 'string' ? text : null
  const full = num(chars)
  const id = useId()
  return (
    <div>
      <p id={id} className="font-medium text-slate-700">{label}</p>
      {value === null ? (
        <p className="text-slate-500">Not recorded.</p>
      ) : (
        <>
          {full !== null && full > value.length && (
            <p className="text-amber-800">Truncated: showing the first {value.length.toLocaleString('en-GB')} of {full.toLocaleString('en-GB')} characters.</p>
          )}
          {/* A long answer scrolls inside a focusable group named by the label above, so keyboard users can reach all of it. */}
          <ScrollArea labelledBy={id} className="mt-1 max-h-64 overflow-auto rounded-md bg-slate-50 p-2">
            <pre className="whitespace-pre-wrap leading-relaxed text-slate-700">{value || '(empty)'}</pre>
          </ScrollArea>
        </>
      )}
    </div>
  )
}

/** The system prompt as the model received it. The trace keeps the prompt file's text (`system`,
 * which matches the prompt hash); a provider that appends to it (json_mode adds the JSON schema)
 * traces the addition as `system_suffix`, and one that rewrote it traces the whole sent text as
 * `system_sent`. Without these the drawer would show a prompt that is not the one sent. */
function SystemPrompt({ e }: { e: TraceEvent }) {
  if (typeof e.system_sent === 'string') {
    return (
      <>
        <TracedText label="System prompt (as sent, rewritten by the provider)" text={e.system_sent} chars={e.system_sent_chars} />
        <Disclosure label="Prompt file text (before the provider rewrote it)">
          <TracedText label="System prompt (prompt file)" text={e.system} chars={e.system_chars} />
        </Disclosure>
      </>
    )
  }
  return (
    <>
      <TracedText label="System prompt" text={e.system} chars={e.system_chars} />
      {typeof e.system_suffix === 'string' && (
        <TracedText label="Added to the system prompt by the provider (json_mode: the JSON schema)" text={e.system_suffix} chars={e.system_suffix_chars} />
      )}
    </>
  )
}

type Manifest = { fields_sent?: string[]; fields_withheld?: number; pseudonymised?: boolean; people?: number }

/** The model parameters: "not recorded" for a trace from before they were captured (no `params`
 * key), "provider defaults" only when the trace recorded that none were set. */
function params(e: TraceEvent): string {
  if (!('params' in e)) return 'parameters not recorded'
  const value = e.params
  const entries = value && typeof value === 'object' ? Object.entries(value as Record<string, unknown>) : []
  return entries.length === 0 ? 'provider defaults' : entries.map(([k, v]) => `${k} ${String(v)}`).join(', ')
}

const OUTCOME: Record<string, string> = {
  ok: 'answer used',
  repaired: 'answer rejected, asked again',
  failed: 'failed',
}

/** "Attempt 2 of 2 (repair)" for a repair call, "Attempt 1 of 2" for a first answer that was
 * rejected and asked again; null for a first answer that settled it (nothing to say). */
function attemptLabel(e: TraceEvent): string | null {
  const attempt = num(e.attempt)
  if (attempt === null || (attempt === 1 && e.outcome !== 'repaired')) return null
  const allowed = num(e.attempts_allowed)
  return `Attempt ${String(attempt)}${allowed !== null ? ` of ${String(allowed)}` : ''}${attempt > 1 ? ' (repair)' : ''}`
}

/** A model call: which prompt and model, what was sent, what came back, and any error. A call
 * whose answer was rejected and asked again (`outcome: repaired`) is marked as retried, not
 * failed: the run went on to the next attempt. */
function LlmStep({ e }: { e: TraceEvent }) {
  const task = str(e.task)
  const provider = str(e.provider) ?? 'unknown provider'
  const model = str(e.model)
  const error = e.error as { type?: string; message?: string } | undefined
  const manifest = e.manifest as Manifest | undefined
  const cited = Array.isArray(e.cited) ? (e.cited as string[]) : []
  const captured = 'system' in e || 'prompt' in e
  // the backend caps the rejected ids at 20 and puts the full number in rejected_citations_count
  // (older traces have only the list)
  const rejectedList = Array.isArray(e.rejected_citations) ? (e.rejected_citations as string[]) : []
  const rejected = num(e.rejected_citations_count) ?? rejectedList.length
  const retried = e.outcome === 'repaired'
  const attempt = attemptLabel(e)
  const outcome = str(e.outcome)
  const state = error ? (retried ? 'retried' : 'failed') : null
  const usage = [
    num(e.input_tokens) !== null && `${String(e.input_tokens)} in / ${String(e.output_tokens ?? 0)} out tokens`,
    num(e.ms) !== null && `${String(e.ms)} ms`,
    !error && `${countOf(cited.length, 'record')} cited`,
  ].filter(Boolean)
  return (
    <Step
      at={e.at}
      label={`Model call${task ? `: ${task}` : ''}${attempt ? `, ${attempt.toLowerCase()}` : ''}${state ? `, ${state}` : ''}`}
      icon={
        !error ? <Bot className="size-3.5 text-violet-600" />
        : retried ? <AlertTriangle className="size-3.5 text-amber-600" />
        : <AlertTriangle className="size-3.5 text-rose-600" />
      }
      title={
        <>
          Model call{task && <>: <code className="text-xs">{task}</code></>}
          {state && <span className={retried ? 'text-amber-800' : 'text-rose-700'}> ({state})</span>}
        </>
      }
    >
      <dl className="mt-0.5 grid grid-cols-[auto_1fr] gap-x-2 text-xs text-slate-600">
        {attempt && (
          <>
            <dt className="text-slate-500">Attempt</dt>
            <dd>{attempt.replace(/^Attempt /, '')}{outcome && OUTCOME[outcome] ? ` · ${OUTCOME[outcome]}` : ''}</dd>
          </>
        )}
        {str(e.prompt_id) && (
          <>
            <dt className="text-slate-500">Prompt</dt>
            <dd>{String(e.prompt_id)} v{String(e.prompt_version)} · <code title={str(e.prompt_hash) ?? undefined}>{shortHash(str(e.prompt_hash))}</code></dd>
          </>
        )}
        <dt className="text-slate-500">Model</dt>
        <dd>{provider}{model && model !== provider ? ` · ${model}` : ''} · {params(e)}</dd>
        {usage.length > 0 && (
          <>
            <dt className="text-slate-500">Usage</dt>
            <dd>{usage.join(' · ')}</dd>
          </>
        )}
      </dl>
      {error && (
        <div className={`mt-1 rounded-md px-2 py-1 text-xs ${retried ? 'bg-amber-50 text-amber-900' : 'bg-rose-50 text-rose-900'}`}>
          <p className="font-medium">{retried ? 'The answer was rejected' : 'The call failed'}: {error.type ?? 'Error'}</p>
          {error.message && <p className="whitespace-pre-wrap break-words">{error.message}</p>}
          {retried && <p className="mt-0.5">The model was asked again, with a note saying what was wrong.</p>}
        </div>
      )}
      {rejected > 0 && (
        <p className="mt-1 text-xs text-rose-700">Rejected {countOf(rejected, 'citation')} to records it wasn't given.</p>
      )}
      {manifest && (
        <section aria-label="Sent to the model" className="mt-1 text-xs text-slate-600">
          <p>
            <span className="font-medium text-slate-700">Sent to the model:</span>{' '}
            {countOf(manifest.fields_sent?.length ?? 0, 'field')}, {countOf(manifest.fields_withheld ?? 0, 'field')} withheld
            {manifest.pseudonymised
              ? ` · names pseudonymised (${countOf(manifest.people ?? 0, 'person', 'people')})`
              : ' · not pseudonymised'}
          </p>
          {(manifest.fields_sent?.length ?? 0) > 0 && (
            <Disclosure label="Field paths sent">
              <ul className="font-mono text-[11px] leading-relaxed text-slate-700">
                {manifest.fields_sent!.map((f) => <li key={f}>{f}</li>)}
              </ul>
            </Disclosure>
          )}
        </section>
      )}
      {/* Calls traced before the prompts were kept have neither section. */}
      {captured && (
        <>
          <Disclosure label="Prompt sent">
            {manifest?.pseudonymised && (
              <p className="text-slate-500">Person names were replaced by tokens such as [PERSON_1] before sending: this is exactly what the model saw.</p>
            )}
            <SystemPrompt e={e} />
            <TracedText label="User prompt" text={e.prompt} chars={e.prompt_chars} />
          </Disclosure>
          <Disclosure label="Raw response">
            <TracedText label={str(e.stop_reason) ? `Answer (stop reason: ${String(e.stop_reason)})` : 'Answer'} text={e.response} chars={e.response_chars} />
          </Disclosure>
        </>
      )}
    </Step>
  )
}

type Finding = { field: string; span?: string; reason: string }

/** An output guard (or the pseudonymisation check) on the call before it. */
function GuardStep({ e }: { e: TraceEvent }) {
  const name = str(e.guard) ?? 'guard'
  const findings = Array.isArray(e.findings) ? (e.findings as Finding[]) : []
  const outcome = e.passed !== false ? 'Passed' : e.blocking ? 'Failed' : 'Warning'
  const tone = outcome === 'Passed' ? 'good' : outcome === 'Failed' ? 'bad' : 'warn'
  const icon =
    outcome === 'Passed' ? <ShieldCheck className="size-3.5 text-emerald-600" />
    : outcome === 'Failed' ? <ShieldX className="size-3.5 text-rose-600" />
    : <ShieldAlert className="size-3.5 text-amber-600" />
  const title = name === 'pseudonymisation' ? 'Pseudonymisation' : <>Guard: <code className="text-xs">{name}</code></>
  return (
    <Step at={e.at} icon={icon} label={`${name === 'pseudonymisation' ? 'Pseudonymisation' : `Guard ${name}`}: ${outcome.toLowerCase()}`}
      title={<span className="inline-flex flex-wrap items-center gap-2">{title} <Badge tone={tone}>{outcome}</Badge></span>}
    >
      {name === 'pseudonymisation' && outcome === 'Passed' && <p className="text-xs text-slate-500">Every name token in the answer was restored.</p>}
      {outcome === 'Failed' && <p className="text-xs text-rose-700">Blocking: the run stopped before a person saw the output.</p>}
      {findings.length > 0 && (
        <ul className="mt-1 list-disc space-y-0.5 pl-5 text-xs text-slate-700">
          {findings.map((f, i) => (
            <li key={`${f.field}-${i}`}>
              <code>{f.field}</code>: {f.reason}
              {f.span && <> (“{f.span}”)</>}
            </li>
          ))}
        </ul>
      )}
    </Step>
  )
}

export function TraceTimeline({ trace }: { trace: TraceEvent[] }) {
  if (trace.length === 0) return <p className="text-sm text-slate-500">No steps recorded yet.</p>
  return (
    <ol className="relative border-l border-slate-200 pl-0 text-sm [&>li]:-ml-3">
      {trace.map((e, i) => {
        const key = `${i}-${e.at}`
        switch (e.type) {
          case 'node':
            return (
              <Step key={key} at={e.at} icon={<CirclePlay className="size-3.5 text-brand-600" />} title={<>Step: <code className="text-xs">{String(e.node)}</code></>}>
                <p className="text-xs text-slate-500">{String(e.ms)} ms</p>
              </Step>
            )
          case 'tool':
            return (
              <Step key={key} at={e.at} icon={<Wrench className="size-3.5 text-slate-600" />} title={<>Tool: <code className="text-xs">{String(e.name)}</code></>}>
                <details className="text-xs">
                  <summary className="cursor-pointer text-slate-500">Input and output</summary>
                  <Json label={`Input and output of ${String(e.name)}`} value={{ input: e.input, output: e.output }} />
                </details>
              </Step>
            )
          case 'llm':
            return <LlmStep key={key} e={e} />
          case 'guard':
            return <GuardStep key={key} e={e} />
          case 'interrupt':
            return (
              <Step key={key} at={e.at} icon={<CirclePause className="size-3.5 text-amber-600" />} title="Paused for human approval">
                <p className="text-xs text-slate-500">{titleCase(String(e.action))}</p>
              </Step>
            )
          case 'resume':
            return (
              <Step key={key} at={e.at} icon={<CirclePlay className="size-3.5 text-emerald-600" />} title={`Resumed: ${titleCase(String(e.decision))}`} />
            )
          case 'error':
            return (
              <Step key={key} at={e.at} icon={<AlertTriangle className="size-3.5 text-rose-600" />} title={`Stopped: ${String(e.error)}`}>
                <p className="text-xs text-rose-700">{String(e.message)}</p>
              </Step>
            )
          default:
            return <Step key={key} at={e.at} icon={<Database className="size-3.5" />} title={e.type} />
        }
      })}
    </ol>
  )
}

export function InspectionDrawer({ runId, onClose }: { runId: string; onClose: () => void }) {
  const run = useAgentRun(runId)
  const titleId = useId()
  const closeRef = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    closeRef.current?.focus()
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && onClose()
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])

  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div className="absolute inset-0 bg-slate-900/30" onClick={onClose} aria-hidden />
      <aside role="dialog" aria-modal="true" aria-labelledby={titleId} className="relative flex h-full w-full max-w-lg flex-col overflow-y-auto bg-white shadow-xl">
        <div className="flex items-start justify-between gap-3 border-b border-slate-200 p-5">
          <div>
            <h2 id={titleId} className="text-lg font-semibold">Agent run</h2>
            {run.data && (
              <p className="text-sm text-slate-500">
                {AGENT_LABEL[run.data.agent_name] ?? run.data.agent_name}
                {run.data.company_name && ` · ${run.data.company_name}`}
              </p>
            )}
          </div>
          <button ref={closeRef} type="button" onClick={onClose} aria-label="Close" className="rounded-lg p-1.5 text-slate-500 hover:bg-slate-100">
            <X className="size-5" aria-hidden />
          </button>
        </div>
        {run.isPending ? (
          <Loading />
        ) : run.isError ? (
          <ErrorState error={run.error} onRetry={() => void run.refetch()} />
        ) : (
          <div className="space-y-6 p-5 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={RUN_TONE[run.data.status]}>{titleCase(run.data.status)}</Badge>
              <span className="text-xs text-slate-500">Started by {run.data.triggered_by_name ?? 'system'} · thread <code>{run.data.thread_id.split(':')[1]?.slice(0, 8)}</code></span>
            </div>
            {run.data.agent_name === 'kyb_intake' && Array.isArray(run.data.result?.discrepancies) && (
              <section>
                <h3 className="mb-2 font-semibold">KYB check outcome</h3>
                {(run.data.result.discrepancies as { detail: string }[]).length === 0 ? (
                  <p className="text-emerald-800">No discrepancies.</p>
                ) : (
                  <ul className="list-disc pl-5">
                    {(run.data.result.discrepancies as { detail: string }[]).map((d) => <li key={d.detail}>{d.detail}</li>)}
                  </ul>
                )}
              </section>
            )}
            {run.data.agent_name === 'cam_draft' && run.data.result && (
              <section>
                <h3 className="mb-2 font-semibold">Draft memo</h3>
                <CamView cam={run.data.result as unknown as Cam} />
              </section>
            )}
            <section>
              <h3 className="mb-2 font-semibold">Records the model used</h3>
              {run.data.cited_records.length === 0 ? (
                <p className="text-slate-500">None cited.</p>
              ) : (
                <ul className="space-y-1">
                  {run.data.cited_records.map((r) => (
                    <li key={r.id} className="flex items-center gap-2">
                      <Badge>{r.kind}</Badge>
                      {r.href ? <Link to={r.href} className="text-brand-700 hover:underline" onClick={onClose}>{r.label}</Link> : <span>{r.label}</span>}
                    </li>
                  ))}
                </ul>
              )}
            </section>
            <section>
              <h3 className="mb-3 font-semibold">Steps</h3>
              <TraceTimeline trace={run.data.trace as TraceEvent[]} />
            </section>
          </div>
        )}
      </aside>
    </div>
  )
}
