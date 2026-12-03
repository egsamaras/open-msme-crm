import { Search } from 'lucide-react'
import { useDeferredValue, useState } from 'react'
import { Link, useSearchParams } from 'react-router'
import type { AccountListItem, Role } from '@/api/client'
import { useMe } from '@/auth'
import { Badge, Card, EmptyState, ErrorState, Loading, PageHeader } from '@/components/ui'
import { daysUntil, expiryLabel, formatDate, formatMoney, formatPct, percentOf, titleCase } from '@/lib/format'
import { WatchBadge } from '@/components/WatchlistPanel'
import { useAccounts, type WatchFilter } from './accounts'

const KYB_TONE = { VERIFIED: 'good', PENDING_RENEWAL: 'warn', FLAGGED: 'bad' } as const

const DESCRIPTION: Record<Role, string> = {
  RM: 'The accounts assigned to you.',
  CREDIT_OFFICER: 'Every account in the bank, most alerts and highest risk first.',
  COMPLIANCE: 'Every account in the bank, KYB issues first, then the soonest trade licence or CR certificate expiry.',
  ADMIN: 'Every account in the bank.',
}

function Expiry({ date }: { date: string | null | undefined }) {
  if (!date) return <span className="text-slate-400">—</span>
  const days = daysUntil(date)
  if (days > 30) return <span className="whitespace-nowrap">{formatDate(date)}</span>
  // The state is in words as well as colour, the same words as on the account's Documents tab.
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="whitespace-nowrap">{formatDate(date)}</span>
      <Badge tone={days < 0 ? 'bad' : 'warn'}>{expiryLabel(days)}</Badge>
    </div>
  )
}

function UtilisationBar({ row }: { row: AccountListItem }) {
  const pct = percentOf(row.total_utilized, row.total_limit)
  const tone = pct === null ? 'bg-slate-300' : pct >= 90 ? 'bg-rose-500' : pct >= 75 ? 'bg-amber-500' : 'bg-brand-500'
  return (
    <div className="flex items-center gap-2">
      <div className="h-1.5 w-20 overflow-hidden rounded-full bg-slate-100" aria-hidden>
        <div className={`h-full ${tone}`} style={{ width: `${Math.min(pct ?? 0, 100)}%` }} />
      </div>
      <span className="tabular-nums text-slate-600">{formatPct(pct)}</span>
    </div>
  )
}

const WATCH_FILTERS: { value: WatchFilter | ''; label: string }[] = [
  { value: '', label: 'All accounts' },
  { value: 'LISTED', label: 'On the watchlist' },
  { value: 'WATCH', label: 'Watch' },
  { value: 'REMEDIAL', label: 'Remedial' },
]
const isWatchFilter = (v: string | null): v is WatchFilter => v === 'LISTED' || v === 'WATCH' || v === 'REMEDIAL'

export function AccountsPage() {
  const [q, setQ] = useState('')
  const deferred = useDeferredValue(q.trim())
  // The watchlist filter lives in the address (?watch=LISTED), so other pages can link to it.
  const [params, setParams] = useSearchParams()
  const requested = params.get('watch')
  const watch = isWatchFilter(requested) ? requested : null
  const accounts = useAccounts(deferred, watch)
  const role = useMe().data?.role ?? 'RM'
  const wholeBank = role !== 'RM'
  const compliance = role === 'COMPLIANCE'
  const n = accounts.data?.length ?? 0
  const count = accounts.data && !deferred && !watch ? ` ${n} ${n === 1 ? 'account' : 'accounts'}.` : ''

  return (
    <>
      <PageHeader
        title="Accounts"
        description={`${DESCRIPTION[role]}${count} Amounts are in each client's own currency.`}
        actions={
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="Watchlist filter"
              value={watch ?? ''}
              onChange={(e) => setParams(e.target.value ? { watch: e.target.value } : {}, { replace: true })}
              className="rounded-lg border border-slate-300 bg-white px-2 py-2 text-sm"
            >
              {WATCH_FILTERS.map((f) => <option key={f.value} value={f.value}>{f.label}</option>)}
            </select>
            <div className="relative">
              <Search className="pointer-events-none absolute left-3 top-2.5 size-4 text-slate-400" aria-hidden />
              <input
                type="search"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Search name or CR number"
                aria-label="Search accounts"
                className="w-72 rounded-lg border border-slate-300 bg-white py-2 pl-9 pr-3 text-sm"
              />
            </div>
          </div>
        }
      />
      <Card className="overflow-hidden">
        {accounts.isPending ? (
          <Loading label="Loading accounts…" />
        ) : accounts.isError ? (
          <ErrorState error={accounts.error} onRetry={() => void accounts.refetch()} />
        ) : accounts.data.length === 0 ? (
          deferred ? (
            <EmptyState title="No accounts match">Try a different name or CR number.</EmptyState>
          ) : watch ? (
            <EmptyState title="No accounts on the watchlist at this level" />
          ) : (
            <EmptyState title={wholeBank ? 'No accounts yet' : 'No accounts are assigned to you yet'} />
          )
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs uppercase tracking-wide text-slate-500">
                <tr>
                  <th className="px-3 py-3 font-medium">Company</th>
                  <th className="hidden px-3 py-3 font-medium lg:table-cell">Segment</th>
                  <th className="px-3 py-3 text-right font-medium">Total limits</th>
                  {compliance ? <th className="px-3 py-3 font-medium">Next expiry</th> : <th className="px-3 py-3 font-medium">Utilisation</th>}
                  <th className="px-3 py-3 font-medium">Risk</th>
                  <th className="px-3 py-3 font-medium">KYB</th>
                  <th className="px-3 py-3 font-medium">Watch</th>
                  <th className="px-3 py-3 font-medium">Alerts</th>
                  {wholeBank && <th className="px-3 py-3 font-medium">RM</th>}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {accounts.data.map((a) => (
                  <tr key={a.id} className="hover:bg-slate-50">
                    <td className="min-w-44 px-3 py-3">
                      <Link to={`/accounts/${a.id}`} className="font-medium text-brand-700 hover:underline">
                        {a.trading_name ?? a.legal_name}
                      </Link>
                      <div className="whitespace-nowrap text-xs text-slate-500">
                        {a.cr_number} · {a.country}
                      </div>
                    </td>
                    <td className="hidden px-3 py-3 lg:table-cell">
                      <div>{titleCase(a.tier)}</div>
                      <div className="text-xs text-slate-500">{a.industry}</div>
                    </td>
                    <td className="whitespace-nowrap px-3 py-3 text-right tabular-nums">
                      {formatMoney(a.total_limit, a.currency)}
                    </td>
                    <td className="px-3 py-3">
                      {compliance ? <Expiry date={a.next_doc_expiry} /> : <UtilisationBar row={a} />}
                    </td>
                    <td className="px-3 py-3 tabular-nums">{a.risk_rating}/10</td>
                    <td className="px-3 py-3">
                      <Badge tone={KYB_TONE[a.kyb_status]}>{titleCase(a.kyb_status)}</Badge>
                    </td>
                    <td className="px-3 py-3">
                      {a.watch_status && a.watch_status !== 'STANDARD' ? (
                        <WatchBadge status={a.watch_status} />
                      ) : (
                        <span className="text-slate-400">—</span>
                      )}
                    </td>
                    <td className="px-3 py-3">
                      {a.open_ews > 0 ? <Badge tone="bad">{a.open_ews} open</Badge> : <span className="text-slate-400">—</span>}
                    </td>
                    {wholeBank && <td className="whitespace-nowrap px-3 py-3">{a.rm_name ?? '—'}</td>}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  )
}
