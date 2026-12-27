import { Info, OctagonPause, Play, ShieldCheck } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import {
  useAgentControls,
  useAgentRegister,
  useSetAgentPaused,
  type AgentCard,
  type AgentControl,
  type LlmTask,
} from '@/api/agents'
import { useMe } from '@/auth'
import { Badge, Card, EmptyState, ErrorState, Loading, PageHeader, ScrollArea } from '@/components/ui'
import { ACTION_LABEL } from '@/lib/agents'
import { formatDateTime, ROLE_LABEL, titleCase } from '@/lib/format'

const capitalise = (text: string) => text.charAt(0).toUpperCase() + text.slice(1)

const roleList = (roles: string[]) => roles.map((r) => ROLE_LABEL[r] ?? r).join(' or ')

function Section({ title, children }: { title: string; children: ReactNode }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="mt-4">
      <h3 id={id} className="text-xs font-semibold uppercase tracking-wide text-slate-500">{title}</h3>
      <div className="mt-1.5 text-sm">{children}</div>
    </section>
  )
}

function Bullets({ label, items, none }: { label: string; items: string[]; none: string }) {
  if (items.length === 0) return <p className="text-slate-500">{none}</p>
  return (
    <ul aria-label={label} className="list-disc space-y-1 pl-5">
      {items.map((x) => <li key={x}>{x}</li>)}
    </ul>
  )
}

function Task({ task }: { task: LlmTask }) {
  const id = useId()
  return (
    <section aria-labelledby={id} className="rounded-lg border border-slate-200 p-3">
      <h4 id={id}><code className="text-sm font-semibold">{task.task}</code></h4>
      <p className="mt-0.5 text-slate-600">{task.purpose}</p>
      <dl className="mt-2 grid gap-x-4 gap-y-1.5 sm:grid-cols-[10rem_1fr]">
        <dt className="text-slate-500">Prompt</dt>
        <dd><code className="text-xs">{task.prompt_id}</code> version {task.prompt_version}</dd>
        <dt className="text-slate-500">Prompt SHA-256</dt>
        <dd><code className="break-all text-xs">{task.prompt_hash}</code></dd>
        <dt className="text-slate-500">Data sent to the model</dt>
        <dd>
          <ul aria-label={`Data sent for ${task.task}`} className="flex flex-wrap gap-1">
            {task.data_categories.map((c) => (
              <li key={c.name}>
                <code className="rounded bg-slate-100 px-1.5 py-0.5 text-xs">
                  {c.name}{c.fields.length > 0 && ` (${c.fields.join(', ')})`}
                </code>
              </li>
            ))}
          </ul>
        </dd>
        <dt className="text-slate-500">Pseudonymised</dt>
        <dd>
          {task.pseudonymised
            ? <>Yes: names at {task.people_masked.map((p, i) => <span key={p}>{i > 0 && ', '}<code className="text-xs">{p}</code></span>)} go to the model as tokens</>
            : <>No. {capitalise(task.not_pseudonymised_reason ?? '')}</>}
        </dd>
        <dt className="text-slate-500">Guards</dt>
        <dd>
          <ul aria-label={`Guards for ${task.task}`} className="space-y-1">
            {task.guards.map((g) => (
              <li key={g.name}>
                <code className="text-xs">{g.name}</code>{' '}
                <Badge tone={g.blocking ? 'bad' : 'warn'}>{g.blocking ? 'blocks' : 'warns'}</Badge>{' '}
                <span className="text-slate-600">{g.description}</span>
              </li>
            ))}
          </ul>
        </dd>
        <dt className="text-slate-500">Mock answer</dt>
        <dd>{task.mock_handler ? 'Yes, runs with no API key' : 'No'}</dd>
      </dl>
    </section>
  )
}

/** What the kill-switch dialog acts on: one agent, or every agent (agentName null). */
type Target = { agentName: string | null; title: string; action: 'pause' | 'resume' }

/** Asks for the reason (required, for the audit trail), then pauses or resumes. */
function PauseDialog({ target, onClose }: { target: Target; onClose: () => void }) {
  const titleId = useId()
  const reasonId = useId()
  const reasonRef = useRef<HTMLTextAreaElement>(null)
  const [reason, setReason] = useState('')
  const mutation = useSetAgentPaused(target.action)
  const verb = target.action === 'pause' ? 'Pause' : 'Resume'
  const tooShort = reason.trim().length < 3

  useEffect(() => {
    reasonRef.current?.focus()
  }, [])

  function close() {
    if (!mutation.isPending) onClose()
  }

  function submit(e: FormEvent) {
    e.preventDefault()
    // The button stays focusable while sending: disabling it would drop focus out of the dialog and
    // Escape would stop working. So a second press is ignored here instead.
    if (tooShort || mutation.isPending) return
    mutation.mutate({ agent_name: target.agentName, reason: reason.trim() }, { onSuccess: onClose })
  }

  return (
    <div className="fixed inset-0 z-50 grid place-items-center px-4">
      <div className="absolute inset-0 bg-slate-900/30" onClick={close} aria-hidden />
      <form
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onSubmit={submit}
        onKeyDown={(e) => e.key === 'Escape' && close()}
        className="relative w-full max-w-md rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id={titleId} className="text-lg font-semibold">{verb} {target.agentName === null ? 'all agents' : target.title}?</h2>
        <p className="mt-2 text-sm text-slate-600">
          {target.action === 'pause'
            ? 'A paused agent starts no new runs, and its pending proposals can be rejected but not approved. Runs already under way stop at their next approval.'
            : target.agentName === null
              ? 'Agents start again, except any paused one by one.'
              : 'The agent can start again, unless all agents are paused.'}
        </p>
        <label htmlFor={reasonId} className="mt-4 block text-sm font-medium">Reason</label>
        <textarea
          id={reasonId}
          ref={reasonRef}
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          required
          minLength={3}
          maxLength={500}
          rows={3}
          className="mt-1 w-full rounded-lg border border-slate-300 px-3 py-2 text-sm"
        />
        <p className="mt-1 text-xs text-slate-500">Recorded in the audit trail with your name.</p>
        {mutation.isError && <p role="alert" className="mt-3 text-sm text-rose-700">{mutation.error.message}</p>}
        <div className="mt-5 flex justify-end gap-2">
          <button
            type="button"
            onClick={close}
            disabled={mutation.isPending}
            className="rounded-lg border border-slate-300 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={tooShort}
            aria-disabled={mutation.isPending || undefined}
            className={`rounded-lg px-4 py-2 text-sm font-medium text-white disabled:opacity-60 aria-disabled:opacity-60 ${target.action === 'pause' ? 'bg-rose-600 hover:bg-rose-700' : 'bg-emerald-600 hover:bg-emerald-700'}`}
          >
            {mutation.isPending ? `${verb === 'Pause' ? 'Pausing' : 'Resuming'}…` : verb}
          </button>
        </div>
      </form>
    </div>
  )
}

/** Admin-only button that opens the pause or resume dialog. */
function PauseButton({ target, onClick, disabled }: { target: Target; onClick: (t: Target) => void; disabled?: boolean }) {
  const pause = target.action === 'pause'
  const Icon = pause ? OctagonPause : Play
  const label = `${pause ? 'Pause' : 'Resume'} ${target.agentName === null ? 'all agents' : target.title}`
  return (
    <button
      type="button"
      onClick={() => onClick(target)}
      disabled={disabled}
      aria-label={target.agentName === null ? undefined : label}
      className={`inline-flex items-center gap-1 rounded-lg border px-2.5 py-1 text-xs font-medium disabled:opacity-60 ${pause ? 'border-rose-300 text-rose-700 hover:bg-rose-50' : 'border-emerald-300 text-emerald-700 hover:bg-emerald-50'}`}
    >
      <Icon className="size-3.5" aria-hidden /> {target.agentName === null ? label : pause ? 'Pause' : 'Resume'}
    </button>
  )
}

function PausedLine({ control }: { control: AgentControl }) {
  return (
    <p className="mt-2 rounded-lg bg-rose-50 p-2 text-sm text-rose-900">
      Paused{control.changed_by_name ? ` by ${control.changed_by_name}` : ''} on {formatDateTime(control.changed_at)}: {control.reason}
    </p>
  )
}

function AgentCardView({ card, control, admin, onPause }: {
  card: AgentCard
  control: AgentControl | undefined
  admin: boolean
  onPause: (t: Target) => void
}) {
  const id = useId()
  const paused = control?.paused ?? false
  return (
    <article aria-labelledby={id}>
      <Card className="p-5">
        <div className="flex flex-wrap items-start justify-between gap-2">
          <div>
            <h2 id={id} className="text-lg font-semibold">{card.title}</h2>
            <code className="text-xs text-slate-500">{card.name}</code>
          </div>
          <div className="flex flex-wrap items-center gap-1.5">
            {paused && <Badge tone="bad">Paused</Badge>}
            {card.development_only && <Badge tone="warn">Development only</Badge>}
            <Badge>Owner: {ROLE_LABEL[card.owner_role] ?? card.owner_role}</Badge>
            {card.pseudonymised === null
              ? <Badge>No model calls</Badge>
              : <Badge tone={card.pseudonymised ? 'good' : 'warn'}>{card.pseudonymised ? 'Names pseudonymised' : 'Not pseudonymised'}</Badge>}
            {admin && (
              <PauseButton
                target={{ agentName: card.name, title: card.title, action: paused ? 'resume' : 'pause' }}
                onClick={onPause}
              />
            )}
          </div>
        </div>
        {paused && control && <PausedLine control={control} />}
        {card.development_only_reason && <p className="mt-2 rounded-lg bg-amber-50 p-2 text-sm text-amber-900">{card.development_only_reason}</p>}
        <p className="mt-3 text-sm text-slate-700">{card.purpose}</p>

        <Section title="Actions it may propose">
          {card.proposes.length === 0 ? (
            <p className="text-slate-500">None: nothing it produces needs an approval.</p>
          ) : (
            <ScrollArea label="Action table">
              <table className="w-full text-left" aria-label={`Actions ${card.title} may propose`}>
                <thead className="text-xs text-slate-500">
                  <tr>
                    <th className="py-1 pr-3 font-medium">Action</th>
                    <th className="py-1 pr-3 font-medium">Approved by</th>
                    <th className="py-1 font-medium">Four-eyes</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {card.proposes.map((p) => (
                    <tr key={p.action}>
                      <td className="py-1.5 pr-3">{ACTION_LABEL[p.action] ?? titleCase(p.action)} <code className="text-xs text-slate-500">{p.action}</code></td>
                      <td className="py-1.5 pr-3">
                        {roleList(p.approval_roles)}
                        {p.proposer_roles && p.proposer_roles.length > 0 && (
                          <span className="block text-xs text-slate-500">Asked for by {roleList(p.proposer_roles)}</span>
                        )}
                      </td>
                      <td className="py-1.5">
                        {p.four_eyes
                          ? <span className="inline-flex items-center gap-1 text-emerald-700"><ShieldCheck className="size-4" aria-hidden />Yes, not the initiator</span>
                          : 'No'}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </ScrollArea>
          )}
        </Section>

        <Section title="Writes without approval">
          <Bullets label={`Writes ${card.title} makes without approval`} items={card.writes_without_approval} none="None." />
        </Section>

        <Section title="Known limitations">
          <Bullets label={`Known limitations of ${card.title}`} items={card.limitations} none="None recorded." />
        </Section>

        <Section title="LLM tasks">
          {card.llm_tasks.length === 0 ? (
            <p className="text-slate-500">None: this agent calls no model.</p>
          ) : (
            <div className="space-y-2">
              {card.llm_tasks.map((t) => <Task key={t.task} task={t} />)}
              <p className="text-slate-600">
                Providers: {card.providers.map((p, i) => <span key={p}>{i > 0 && ', '}<code className="text-xs">{p}</code></span>)}
              </p>
            </div>
          )}
        </Section>
      </Card>
    </article>
  )
}

/** The kill switch's state for the page: loading, failed, or the latest change per scope. */
function KillSwitch({ controls, admin, onPause }: {
  controls: ReturnType<typeof useAgentControls>
  admin: boolean
  onPause: (t: Target) => void
}) {
  if (controls.isPending) return admin ? <Loading label="Loading the pause controls…" /> : null
  if (controls.isError) {
    return <Card className="mb-4"><ErrorState error={controls.error} onRetry={() => void controls.refetch()} /></Card>
  }
  const global = controls.data.find((c) => c.agent_name === null)
  if (!admin && !global?.paused) return null
  return (
    <section aria-label="Kill switch" className="mb-4 rounded-xl border border-slate-200 bg-white p-4 text-sm shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h2 className="font-semibold">Kill switch</h2>
          <p className="text-slate-500">
            {global?.paused ? 'Every agent is paused.' : 'Agents are running, except any marked Paused below.'}
            {admin && ' Pausing needs a reason and is recorded in the audit trail.'}
          </p>
        </div>
        {admin && (
          <PauseButton
            target={{ agentName: null, title: 'All agents', action: global?.paused ? 'resume' : 'pause' }}
            onClick={onPause}
          />
        )}
      </div>
      {global?.paused && <PausedLine control={global} />}
    </section>
  )
}

export function AgentRegisterPage() {
  const register = useAgentRegister()
  const controls = useAgentControls()
  // Showing the controls is cosmetic: the server lets only an admin pause or resume.
  const admin = useMe().data?.role === 'ADMIN'
  const [target, setTarget] = useState<Target | null>(null)
  const byAgent = new Map((controls.data ?? []).map((c) => [c.agent_name, c]))
  return (
    <>
      <PageHeader
        title="Agent register"
        description="A model card for every agent: what it does, what it may send to a model, the guards on its output and who approves what it proposes. Generated from the code; only an admin can pause an agent."
      />
      <KillSwitch controls={controls} admin={admin} onPause={setTarget} />
      {target && <PauseDialog target={target} onClose={() => setTarget(null)} />}
      {register.isPending ? (
        <Loading label="Loading the agent register…" />
      ) : register.isError ? (
        <Card><ErrorState error={register.error} onRetry={() => void register.refetch()} /></Card>
      ) : register.data.agents.length === 0 ? (
        <Card><EmptyState title="No agents registered" /></Card>
      ) : (
        <>
          <p className="mb-4 flex items-start gap-2 rounded-xl bg-brand-50 p-3 text-sm text-brand-900">
            <Info className="mt-0.5 size-4 shrink-0" aria-hidden />
            AI drafts, people decide: every action an agent proposes waits for a person (an admin may approve any of them).
            The few changes made without one are listed on each card.
          </p>
          <div className="grid gap-4 xl:grid-cols-2">
            {register.data.agents.map((c) => (
              <AgentCardView
                key={c.name}
                card={c}
                control={byAgent.get(c.name)}
                admin={admin && controls.isSuccess}
                onPause={setTarget}
              />
            ))}
          </div>
        </>
      )}
    </>
  )
}
