import { OctagonPause } from 'lucide-react'
import { useId } from 'react'
import { Link } from 'react-router'
import { useAppInfo } from '@/auth'
import { formatDateTime } from '@/lib/format'

/** Site-wide notice while the agent kill switch is on: which agents, since when and why. */
export function AgentPauseBanner() {
  const paused = useAppInfo().data?.agents?.paused ?? []
  const titleId = useId()
  if (paused.length === 0) return null
  const all = paused.some((p) => p.agent_name === null)
  return (
    <section aria-labelledby={titleId} className="border-b border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-900 md:px-8">
      <h2 id={titleId} className="flex items-center gap-2 font-semibold">
        <OctagonPause className="size-4" aria-hidden />
        {all ? 'All agents are paused' : 'Agents paused'}
      </h2>
      <ul className="mt-1 space-y-0.5">
        {paused.map((p) => (
          <li key={p.agent_name ?? '*'}>
            <span className="font-medium">{p.title}</span> since {formatDateTime(p.paused_at)}
            {p.reason ? `: ${p.reason}` : ''}
          </li>
        ))}
      </ul>
      <p className="mt-1 text-xs text-rose-800">
        Paused agents start nothing and their proposals can be rejected but not approved. Runs already under way finish
        at their next approval. <Link to="/agents" className="underline">Agent register</Link>
      </p>
    </section>
  )
}
