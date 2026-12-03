import { useId, useRef, useState } from 'react'
import { Link } from 'react-router'
import {
  proposeCovenantWaiver,
  useCovenantSchedule,
  type CovenantScheduleItem,
  type CovenantTest,
} from '@/api/covenants'
import type { Schemas } from '@/api/client'
import { ProposalDialog } from '@/components/ProposalDialog'
import { Badge, ErrorState, Loading } from '@/components/ui'
import { covenantText, FREQUENCY_LABEL, TEST_STATUS_LABEL, TEST_STATUS_TONE } from '@/lib/covenants'
import { formatDate, formatRatio } from '@/lib/format'
import { useReturnFocus } from '@/lib/useReturnFocus'

/** A covenant's result on the latest accounts, as the facility list returns it. */
export type LiveCovenantResult = Schemas['CovenantResult']

/** The live result for a schedule covenant: same metric, operator and threshold (compared as numbers). */
function liveFor(item: CovenantScheduleItem, live: LiveCovenantResult[]): LiveCovenantResult | undefined {
  return live.find(
    (c) => c.metric === item.metric && c.operator === item.operator && Number(c.threshold) === Number(item.threshold),
  )
}

/** Tests shown per covenant, newest first. */
const SHOWN = 4

/** The UTC date `days` from now as YYYY-MM-DD (the server's "today" is UTC). */
function isoInDays(days: number): string {
  const d = new Date()
  d.setUTCDate(d.getUTCDate() + days)
  return d.toISOString().slice(0, 10)
}

/** Ask for a breached test to be waived until a date. A credit officer other than the requester approves. */
function WaiverDialog({
  companyId,
  covenant,
  test,
  maxUntil,
  onClose,
}: {
  companyId: string
  covenant: CovenantScheduleItem
  test: CovenantTest
  maxUntil: string
  onClose: () => void
}) {
  const dateId = useId()
  const helpId = useId()
  const min = isoInDays(1)
  const suggested = isoInDays(90)
  const [until, setUntil] = useState(suggested < maxUntil ? suggested : maxUntil)
  const valid = until >= min && until <= maxUntil
  return (
    <ProposalDialog
      title="Request a covenant waiver"
      companyId={companyId}
      send={(note) => {
        if (!valid) return Promise.reject(new Error(`Choose an end date from ${formatDate(min)} to ${formatDate(maxUntil)}.`))
        return proposeCovenantWaiver(test.id, until, note)
      }}
      onClose={onClose}
    >
      <p className="text-slate-600">
        {covenantText(covenant)} breached on the test of {formatDate(test.test_date)} (actual {formatRatio(test.value)}).
      </p>
      <div>
        <label htmlFor={dateId} className="text-xs text-slate-500">Waived until</label>
        <input
          id={dateId}
          type="date"
          value={until}
          min={min}
          max={maxUntil}
          required
          aria-describedby={helpId}
          aria-invalid={!valid}
          onChange={(e) => setUntil(e.target.value)}
          className="mt-1 block rounded-lg border border-slate-300 px-2 py-1.5"
        />
        <p id={helpId} className="text-xs text-slate-500">
          Covers this test and later breached tests of the covenant up to that day, at most until {formatDate(maxUntil)}. The reviewer may shorten it.
        </p>
      </div>
    </ProposalDialog>
  )
}

function CovenantRow({
  item,
  live,
  canAsk,
  onAsk,
}: {
  item: CovenantScheduleItem
  live: LiveCovenantResult | undefined
  canAsk: boolean
  onAsk: (test: CovenantTest) => void
}) {
  const label = covenantText(item)
  const waiting = item.open_proposal
  const waiver = item.active_waiver
  return (
    <section aria-label={`Covenant ${label}`} className="mt-3 first:mt-0">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h4 className="font-medium">Covenant: {label}</h4>
        <span className="text-xs text-slate-500">
          Tested {FREQUENCY_LABEL[item.frequency]?.toLowerCase() ?? item.frequency} · next test {formatDate(item.next_test_date)}
        </span>
      </div>
      {waiver && (
        <p className="mt-1 rounded-lg bg-amber-50 px-3 py-1.5 text-xs text-amber-900">
          Waived until {formatDate(waiver.valid_until)}
          {waiver.approved_by_name ? `, approved by ${waiver.approved_by_name}` : ''}.
        </p>
      )}
      {waiting && (
        <p className="mt-1 text-xs text-slate-600">
          Waiver request waiting for approval ·{' '}
          <Link to={waiting.approval_id ? `/approvals#approval-${waiting.approval_id}` : '/approvals'} className="underline">Approvals</Link>
        </p>
      )}
      {item.tests.length === 0 ? (
        <div className="mt-1 text-xs text-slate-500">
          <p>No test recorded yet. The portfolio scan records each test after its date passes.</p>
          {live && (
            <p className="mt-1 flex flex-wrap items-center gap-2 text-slate-700">
              <span>
                On the latest accounts{live.tested_on ? ` (${formatDate(live.tested_on)})` : ''}: actual {formatRatio(live.actual)}
              </span>
              {live.passes === null ? (
                <Badge>Not testable</Badge>
              ) : live.passes ? (
                <Badge tone="good">Pass</Badge>
              ) : (
                <Badge tone="bad">Breach</Badge>
              )}
            </p>
          )}
        </div>
      ) : (
        <table className="mt-1 w-full text-xs">
          <caption className="sr-only">Tests of {label}, newest first</caption>
          <thead className="text-left text-slate-500">
            <tr>
              <th scope="col" className="font-normal">Test date</th>
              <th scope="col" className="text-right font-normal">Actual</th>
              <th scope="col" className="text-right font-normal">Result</th>
            </tr>
          </thead>
          <tbody>
            {item.tests.slice(0, SHOWN).map((t) => (
              <tr key={t.id}>
                <th scope="row" className="py-0.5 text-left font-normal">{formatDate(t.test_date)}</th>
                <td className="py-0.5 text-right tabular-nums">{t.value === null ? '–' : formatRatio(t.value)}</td>
                <td className="py-0.5 text-right">
                  <Badge tone={TEST_STATUS_TONE[t.status]}>{TEST_STATUS_LABEL[t.status] ?? t.status}</Badge>
                  {t.in_force === false && <span className="ml-2 text-slate-500">Earlier terms</span>}
                  {t.status === 'BREACHED' && t.latest && t.in_force !== false && canAsk && !waiting && !waiver && (
                    <button
                      type="button"
                      onClick={() => onAsk(t)}
                      aria-label={`Request a waiver for the ${formatDate(t.test_date)} test of ${label}`}
                      className="ml-2 rounded-lg border border-slate-300 px-2 py-0.5 hover:bg-slate-50"
                    >
                      Request waiver
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}

/**
 * A facility's covenant schedule on the Facilities tab: each covenant's frequency, next test date
 * and recorded tests. The account's RM, a credit officer or an admin may ask for a waiver of a
 * breached test; another credit officer or admin approves it. Until a covenant has a recorded
 * test, its result on the latest accounts (`live`, from the facility list) is shown instead, so a
 * breach is not hidden before the first scan.
 */
export function CovenantSchedule({
  companyId,
  facilityId,
  live = [],
}: {
  companyId: string
  facilityId: string
  live?: LiveCovenantResult[]
}) {
  const q = useCovenantSchedule(companyId, facilityId)
  const [asking, setAsking] = useState<{ item: CovenantScheduleItem; test: CovenantTest } | null>(null)
  const returnTo = useRef<HTMLElement | null>(null)
  const regionRef = useRef<HTMLDivElement>(null)
  const returnFocus = useReturnFocus(regionRef, q.data)
  if (q.isPending) return <Loading />
  if (q.isError) return <ErrorState error={q.error} onRetry={() => void q.refetch()} />
  const schedule = q.data
  if (schedule.covenants.length === 0) return null
  return (
    <div ref={regionRef} tabIndex={-1} role="region" aria-label="Covenant schedule" className="mt-3 border-t border-slate-100 pt-3 text-sm focus:outline-none">
      {schedule.covenants.map((item) => (
        <CovenantRow
          key={item.covenant_key}
          item={item}
          live={liveFor(item, live)}
          canAsk={schedule.can_request_waiver}
          onAsk={(test) => {
            returnTo.current = document.activeElement as HTMLElement | null
            setAsking({ item, test })
          }}
        />
      ))}
      {asking && (
        <WaiverDialog
          companyId={companyId}
          covenant={asking.item}
          test={asking.test}
          maxUntil={schedule.waiver_max_until}
          onClose={() => {
            setAsking(null)
            returnFocus(returnTo.current)
          }}
        />
      )}
    </div>
  )
}
