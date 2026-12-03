import { CheckCircle2, Circle, Compass } from 'lucide-react'
import { useId, useRef, useState } from 'react'
import { useNavigate } from 'react-router'
import { ApiError, api, unwrap, type User } from '@/api/client'
import { useTourStatus, type TourStatus } from '@/api/agents'
import { useAppInfo, usePersonas, useSwitchPersona } from '@/auth'
import { Card, ErrorState } from '@/components/ui'
import { ROLE_LABEL } from '@/lib/format'

type PersonaKey = 'rm' | 'credit' | 'compliance'

/** Seeded personas, by their seed e-mail (names come from the personas list). */
const PERSONA_EMAIL: Record<PersonaKey, string> = {
  rm: 'rm@demo.local',
  credit: 'credit@demo.local',
  compliance: 'compliance@demo.local',
}
const PERSONA_FALLBACK: Record<PersonaKey, string> = { rm: 'the RM', credit: 'the credit officer', compliance: 'compliance' }

/** Where a leg lands: a fixed path, or one looked up (as the new persona) by seeded company name. */
type Target = { path: string } | { account: string; tab?: string } | { dealOf: string }

type Leg = { who: PersonaKey; label: string; target: Target }
type Step = { key: keyof TourStatus; title: string; detail: string; legs: [Leg, ...Leg[]] }

/** The README's five-minute tour, in its order. */
const TOUR: Step[] = [
  {
    key: 'scan_run',
    title: 'Run the portfolio scan',
    detail:
      "Press Run portfolio scan. Six alerts fire on four companies; each company's review streams in and waits in Approvals, with a watchlist proposal for the credit officer. Approve or edit the simulated email to Falcon Steel.",
    legs: [{ who: 'rm', label: 'Command centre', target: { path: '/' } }],
  },
  {
    key: 'escalations_resolved',
    title: 'Approve the escalations',
    detail: 'Approve the escalations for Dunes Freight, Oasis Clinics and Pearl Bay Foods. The alerts move to "investigating" and both of you get tasks.',
    legs: [{ who: 'credit', label: 'Approvals', target: { path: '/approvals' } }],
  },
  {
    key: 'cam_approved',
    title: 'Draft a credit memo',
    detail: 'Open Gulf Spice (credit underwriting) and press Draft credit memo. As the credit officer, edit a section in Approvals and approve; the deal moves to Approval.',
    legs: [
      { who: 'rm', label: 'Pipeline', target: { dealOf: 'Gulf Spice' } },
      { who: 'credit', label: 'Approvals', target: { path: '/approvals' } },
    ],
  },
  {
    key: 'kyb_approved',
    title: 'Run a KYB check',
    detail: 'On Gulf Spice → Owners & documents, press Run KYB check on the pending UBO declaration. As compliance, review the ownership changes and approve.',
    legs: [
      { who: 'rm', label: 'Gulf Spice', target: { account: 'Gulf Spice', tab: 'documents' } },
      { who: 'compliance', label: 'Approvals', target: { path: '/approvals' } },
    ],
  },
  {
    key: 'briefing_run',
    title: 'Prepare a briefing, then check the audit trail',
    detail: 'On any account, press Prepare briefing. Then open Audit trail as compliance and re-check the hash chain.',
    legs: [
      { who: 'rm', label: 'Dunes Freight', target: { account: 'Dunes Freight' } },
      { who: 'compliance', label: 'Audit trail', target: { path: '/audit' } },
    ],
  },
]

const HIDDEN_KEY = 'open-msme-crm:demo-tour-hidden'

function readHidden(): boolean {
  try {
    return globalThis.localStorage?.getItem(HIDDEN_KEY) === '1'
  } catch {
    return false
  }
}

function writeHidden(hidden: boolean) {
  try {
    if (hidden) globalThis.localStorage?.setItem(HIDDEN_KEY, '1')
    else globalThis.localStorage?.removeItem(HIDDEN_KEY)
  } catch {
    // Storage blocked (private window): the choice lasts until the page reloads.
  }
}

/** Resolve a target to a path. Runs with the new persona's cookie; falls back to the list page. */
async function resolve(target: Target): Promise<string> {
  if ('path' in target) return target.path
  const name = 'account' in target ? target.account : target.dealOf
  try {
    const rows = unwrap(await api.GET('/api/accounts', { params: { query: { q: name } } }))
    const company = rows.find((r) => r.trading_name === name || r.legal_name === name) ?? rows[0]
    if (!company) throw new Error('not found')
    if ('account' in target) return `/accounts/${company.id}${target.tab ? `?tab=${target.tab}` : ''}`
    const deals = unwrap(await api.GET('/api/deals', { params: { query: { company_id: company.id } } }))
    const deal = deals.find((d) => d.stage === 'CREDIT_UNDERWRITING') ?? deals[0]
    return deal ? `/deals?deal=${deal.id}` : '/deals'
  } catch {
    return 'account' in target ? '/accounts' : '/deals'
  }
}

/**
 * Development only: the README's five-minute tour as a checklist on the Command centre, with a
 * button per step that becomes the right persona and opens the right page. Shown only when
 * `GET /api/dev/tour` answers (it is 404 outside development).
 */
export function DemoTour({ user }: { user: User }) {
  // Ask only where the server says dev tools are on, so production never calls a 404 route.
  const info = useAppInfo()
  const tour = useTourStatus(info.data?.dev_persona_switch === true)
  const personas = usePersonas(tour.isSuccess)
  const navigate = useNavigate()
  const [hidden, setHidden] = useState(readHidden)
  const [going, setGoing] = useState<string | null>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const pending = useRef<Target | null>(null)
  const headingId = useId()
  const showRef = useRef<HTMLButtonElement>(null)
  const hideRef = useRef<HTMLButtonElement>(null)

  // The server has switched persona: move the address bar before the pages rebuild for them.
  const switchPersona = useSwitchPersona(async () => {
    if (pending.current) await navigate(await resolve(pending.current))
  })

  if (tour.isPending) return null
  if (tour.isError) {
    // 404 means not development: say nothing. Anything else is worth a retry.
    if (tour.error instanceof ApiError && tour.error.status === 404) return null
    return (
      <Card className="mb-6">
        <ErrorState error={tour.error} onRetry={() => void tour.refetch()} />
      </Card>
    )
  }

  function toggle(next: boolean) {
    writeHidden(next)
    setHidden(next)
    // Keep focus on the control that replaced the one just pressed.
    requestAnimationFrame(() => (next ? showRef : hideRef).current?.focus())
  }

  if (hidden) {
    return (
      <div className="mb-4 flex justify-end">
        <button ref={showRef} type="button" onClick={() => toggle(false)} className="inline-flex items-center gap-1 text-xs text-brand-700 hover:underline">
          <Compass className="size-3.5" aria-hidden /> Show demo tour
        </button>
      </div>
    )
  }

  const persona = (who: PersonaKey) => personas.data?.find((p) => p.email === PERSONA_EMAIL[who])
  const nameOf = (who: PersonaKey) => persona(who)?.full_name ?? PERSONA_FALLBACK[who]

  async function go(leg: Leg, id: string) {
    setFailed(null)
    const target = persona(leg.who)
    if (!target && personas.isError) {
      setFailed(`Couldn't load the demo personas: ${personas.error.message}`)
      return
    }
    setGoing(id)
    if (!target || target.id === user.id) {
      // Already the right persona (or the list is still loading): just go.
      await navigate(await resolve(leg.target))
      setGoing(null)
      return
    }
    pending.current = leg.target
    switchPersona.mutate(target.id, {
      onError: (e) => {
        setGoing(null)
        setFailed(`Couldn't switch to ${target.full_name}: ${e.message}`)
      },
    })
  }

  const status = tour.data
  const done = TOUR.filter((s) => status[s.key]).length
  return (
    <section aria-labelledby={headingId} className="mb-6 rounded-xl border border-brand-200 bg-brand-50/40 p-5 shadow-sm">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id={headingId} className="flex items-center gap-2 text-sm font-semibold">
            <Compass className="size-4 text-brand-600" aria-hidden /> Demo tour
          </h2>
          <p className="text-xs text-slate-500">
            Five minutes, three personas. {done} of {TOUR.length} steps done. Development only.
          </p>
        </div>
        <button ref={hideRef} type="button" onClick={() => toggle(true)} className="text-xs text-slate-600 underline hover:text-slate-900">
          Hide tour
        </button>
      </div>
      {failed && <p role="alert" className="mt-3 text-sm text-rose-700">{failed}</p>}
      {going && <p role="status" className="mt-3 text-xs text-slate-500">Taking you there…</p>}
      <ol aria-label="Tour steps" className="mt-4 space-y-3">
        {TOUR.map((step, i) => {
          const isDone = status[step.key]
          const who = step.legs.map((l) => nameOf(l.who)).filter((n, j, all) => all.indexOf(n) === j).join(', then ')
          return (
            <li key={step.key} className="flex gap-3 rounded-lg border border-slate-200 bg-white p-3">
              {isDone ? (
                <CheckCircle2 className="mt-0.5 size-5 shrink-0 text-emerald-600" aria-hidden />
              ) : (
                <Circle className="mt-0.5 size-5 shrink-0 text-slate-300" aria-hidden />
              )}
              <div className="min-w-0 flex-1">
                <p className="text-sm font-medium">
                  {i + 1}. {step.title} <span className="sr-only">({isDone ? 'done' : 'not done yet'})</span>
                  {isDone && <span aria-hidden className="ml-1 text-xs font-normal text-emerald-700">Done</span>}
                </p>
                <p className="mt-0.5 text-xs text-slate-500">As {who}.</p>
                <p className="mt-1 text-sm text-slate-600">{step.detail}</p>
                <div className="mt-2 flex flex-wrap gap-2">
                  {step.legs.map((leg, j) => {
                    const id = `${step.key}-${j}`
                    const name = nameOf(leg.who)
                    const role = persona(leg.who)?.role
                    const short = role ? name.split(' ')[0] : name
                    return (
                      <button
                        key={id}
                        type="button"
                        disabled={going !== null}
                        onClick={() => void go(leg, id)}
                        title={role ? `Opens ${leg.label} as ${name} (${ROLE_LABEL[role]})` : undefined}
                        aria-label={j === 0 ? `Take me there: ${step.title}, as ${name}` : `Then: ${leg.label} as ${name}`}
                        className={
                          j === 0
                            ? 'rounded-lg bg-brand-600 px-3 py-1.5 text-xs font-medium text-white hover:bg-brand-700 disabled:opacity-60'
                            : 'rounded-lg border border-slate-300 px-3 py-1.5 text-xs font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60'
                        }
                      >
                        {j === 0 ? 'Take me there' : `Then: ${leg.label} as ${short}`}
                      </button>
                    )
                  })}
                </div>
              </div>
            </li>
          )
        })}
      </ol>
    </section>
  )
}
