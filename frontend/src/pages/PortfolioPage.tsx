import { Link } from 'react-router'
import { usePortfolio, type Portfolio, type PortfolioBreakdown } from '@/api/portfolio'
import { WatchBadge } from '@/components/WatchlistPanel'
import { Badge, Card, EmptyState, ErrorState, Loading, PageHeader, ScrollArea } from '@/components/ui'
import { countOf, formatMoney, toNumber } from '@/lib/format'

const PCT = new Intl.NumberFormat('en-US', { maximumFractionDigits: 1 })

/** A percentage from the API (a decimal string), or a dash when there is none. */
function pct(value: string | null | undefined): string {
  return value == null ? '—' : `${PCT.format(toNumber(value))}%`
}

function ShareBar({ share, over, label }: { share: string | null; over: boolean; label: string }) {
  const width = share == null ? 0 : Math.min(100, Math.max(0, toNumber(share)))
  return (
    <div className="flex items-center gap-2">
      <div className="h-2 w-24 shrink-0 overflow-hidden rounded-full bg-slate-100" aria-hidden>
        <div className={over ? 'h-full bg-amber-500' : 'h-full bg-brand-500'} style={{ width: `${width}%` }} />
      </div>
      <span className="tabular-nums" aria-label={`${label}: ${pct(share)} of sanctioned limits`}>{pct(share)}</span>
    </div>
  )
}

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <Card className="p-5">
      <div className="text-xs font-medium uppercase tracking-wide text-slate-500">{label}</div>
      <div className="mt-2 text-2xl font-semibold tabular-nums">{value}</div>
      {hint && <div className="mt-1 text-xs text-slate-500">{hint}</div>}
    </Card>
  )
}

function BreakdownTable({ breakdown, currency, threshold }: { breakdown: PortfolioBreakdown; currency: string; threshold: string }) {
  const id = `portfolio-${breakdown.dimension}`
  return (
    <Card className="overflow-hidden">
      <section aria-labelledby={id}>
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-slate-100 px-4 py-3">
          <h2 id={id} className="text-sm font-semibold">{breakdown.title}</h2>
          {breakdown.threshold_applies && <span className="text-xs text-slate-500">Flagged above {pct(threshold)}</span>}
        </div>
        <ScrollArea label={`${breakdown.title} table`}>
          <table className="w-full text-sm">
            <thead className="bg-slate-50 text-left text-xs text-slate-500">
              <tr>
                <th scope="col" className="px-4 py-2 font-medium">Segment</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Accounts</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Sanctioned</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Drawn</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Headroom</th>
                <th scope="col" className="px-4 py-2 font-medium">Share</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {breakdown.segments.map((s) => (
                <tr key={s.key}>
                  <th scope="row" className="px-4 py-2 text-left font-medium text-slate-800">
                    <span className="mr-2">{s.label}</span>
                    {s.over_limit && <Badge tone="warn">Above {pct(threshold)}</Badge>}
                  </th>
                  <td className="px-4 py-2 text-right tabular-nums">{s.accounts}</td>
                  <td className="px-4 py-2 text-right tabular-nums">{formatMoney(s.sanctioned, currency)}</td>
                  <td className="px-4 py-2 text-right tabular-nums">
                    {formatMoney(s.utilised, currency)}
                    <div className="text-xs text-slate-500">{pct(s.utilisation_pct)} used</div>
                  </td>
                  <td className="px-4 py-2 text-right tabular-nums">{formatMoney(s.headroom, currency)}</td>
                  <td className="px-4 py-2"><ShareBar share={s.share_pct} over={s.over_limit} label={s.label} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </ScrollArea>
      </section>
    </Card>
  )
}

function TopObligors({ data }: { data: Portfolio }) {
  return (
    <Card className="overflow-hidden">
      <section aria-labelledby="portfolio-top">
        <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-slate-100 px-4 py-3">
          <h2 id="portfolio-top" className="text-sm font-semibold">Ten largest accounts</h2>
          <span className="text-xs text-slate-500">
            Together {pct(data.top10_share_pct)} of sanctioned limits. Flagged above {pct(data.obligor_limit_pct)} each.
          </span>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-slate-50 text-left text-xs text-slate-500">
              <tr>
                <th scope="col" className="px-4 py-2 font-medium">Account</th>
                <th scope="col" className="px-4 py-2 font-medium">Industry</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Rating</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Sanctioned</th>
                <th scope="col" className="px-4 py-2 text-right font-medium">Drawn</th>
                <th scope="col" className="px-4 py-2 font-medium">Share</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {data.top_obligors.map((o) => (
                <tr key={o.company_id}>
                  <th scope="row" className="px-4 py-2 text-left font-medium">
                    <Link to={`/accounts/${o.company_id}`} className="mr-2 text-brand-700 hover:underline">{o.name}</Link>
                    <WatchBadge status={o.watch_status} />
                    {o.over_limit && <Badge tone="warn" className="ml-1">Above {pct(data.obligor_limit_pct)}</Badge>}
                    <div className="text-xs font-normal text-slate-500">
                      {o.country}
                      {o.rm_name ? ` · ${o.rm_name}` : ''}
                    </div>
                  </th>
                  <td className="px-4 py-2 text-slate-600">{o.industry}</td>
                  <td className="px-4 py-2 text-right tabular-nums">{o.risk_rating}</td>
                  <td className="px-4 py-2 text-right tabular-nums">{formatMoney(o.sanctioned, data.currency)}</td>
                  <td className="px-4 py-2 text-right tabular-nums">{formatMoney(o.utilised, data.currency)}</td>
                  <td className="px-4 py-2"><ShareBar share={o.share_pct} over={o.over_limit} label={o.name} /></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </Card>
  )
}

function Flags({ data }: { data: Portfolio }) {
  return (
    <Card className="p-4">
      <section aria-labelledby="portfolio-flags">
        <h2 id="portfolio-flags" className="text-sm font-semibold">Concentration flags</h2>
        <p className="mt-1 text-xs text-slate-500">
          An industry, country or product above {pct(data.segment_limit_pct)} of sanctioned limits, or one account above{' '}
          {pct(data.obligor_limit_pct)}. For attention only; nothing is blocked.
        </p>
        {data.flags.length === 0 ? (
          <p className="mt-3 text-sm text-slate-600">No share is above the thresholds.</p>
        ) : (
          <ul className="mt-3 space-y-1.5 text-sm">
            {data.flags.map((f) => (
              <li key={`${f.dimension}:${f.key}`} className="flex items-start gap-2">
                <Badge tone="warn">{f.kind === 'OBLIGOR' ? 'Account' : 'Segment'}</Badge>
                <span>{f.text}</span>
              </li>
            ))}
          </ul>
        )}
      </section>
    </Card>
  )
}

function FxNote({ data }: { data: Portfolio }) {
  return (
    <div role="note" className="mb-5 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 text-sm text-amber-900">
      <Badge tone="warn" className="mr-2">Illustrative FX</Badge>
      {data.fx_note} This is the only page that adds amounts across currencies.
      {data.unconverted_facilities > 0 && (
        <> {countOf(data.unconverted_facilities, 'facility', 'facilities')} in a currency not in the table {data.unconverted_facilities === 1 ? 'is' : 'are'} left out.</>
      )}
    </div>
  )
}

export function PortfolioPage() {
  const q = usePortfolio()
  return (
    <>
      <PageHeader
        title="Portfolio"
        description="Sanctioned limits, drawn amounts and headroom on the accounts you can see, worked out by fixed rules."
      />
      {q.isPending ? (
        <Card><Loading /></Card>
      ) : q.isError ? (
        <Card><ErrorState error={q.error} onRetry={() => void q.refetch()} /></Card>
      ) : q.data.totals.facilities === 0 ? (
        <>
          <FxNote data={q.data} />
          <Card><EmptyState title="No facilities on your accounts">Exposure shows here once a facility is booked.</EmptyState></Card>
        </>
      ) : (
        <PortfolioBody data={q.data} />
      )}
    </>
  )
}

function PortfolioBody({ data }: { data: Portfolio }) {
  const t = data.totals
  return (
    <>
      <FxNote data={data} />
      <div className="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
        <Tile label="Sanctioned limits" value={formatMoney(t.sanctioned, data.currency)} hint={`${countOf(t.accounts, 'account')}, ${countOf(t.facilities, 'facility', 'facilities')}`} />
        <Tile label="Drawn" value={formatMoney(t.utilised, data.currency)} hint={`${pct(t.utilisation_pct)} of limits`} />
        <Tile label="Headroom" value={formatMoney(t.headroom, data.currency)} hint="Limits less drawn" />
        <Tile label="Ten largest accounts" value={pct(data.top10_share_pct)} hint="Share of sanctioned limits" />
      </div>
      <div className="mt-5"><Flags data={data} /></div>
      <div className="mt-5"><TopObligors data={data} /></div>
      <div className="mt-5 grid gap-5 xl:grid-cols-2">
        {data.breakdowns.map((b) => (
          <BreakdownTable key={b.dimension} breakdown={b} currency={data.currency} threshold={data.segment_limit_pct} />
        ))}
      </div>
      <p className="mt-5 text-xs text-slate-500">Account currencies converted: {t.currencies.join(', ')}. {data.fx_source}.</p>
    </>
  )
}
