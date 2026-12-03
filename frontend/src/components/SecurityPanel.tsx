import { useEffect, useRef, useState, type FormEvent, type RefObject } from 'react'
import {
  useAddCollateral,
  useCollateral,
  useUpdateCollateral,
  type Collateral,
  type CollateralIn,
  type CollateralOverview,
} from '@/api/collateral'
import { useFacilities, type Facility } from '@/api/queries'
import { Badge, Card, EmptyState, ErrorState, Loading, ScrollArea } from '@/components/ui'
import { COLLATERAL_LABEL, GUARANTEES, REGISTRABLE, REVALUED, pctText } from '@/lib/collateral'
import { countOf, formatDate, formatMoney, PRODUCT_LABEL } from '@/lib/format'
import { isoInDays } from '@/lib/watchlist'

const INPUT = 'mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5'
const TYPES = Object.keys(COLLATERAL_LABEL) as Collateral['collateral_type'][]

/** Today's UTC date: the server checks valuation dates against its UTC "today". */
function today(): string {
  return isoInDays(0)
}

/**
 * Focus an element once a toggle has flipped, when the toggle was flipped by the user (arm()).
 * The control they used goes away with the flip (a form closes, a button swaps), so without this
 * focus would fall to the page body.
 */
function useFocusAfterToggle<T extends HTMLElement>(toggle: boolean, target: RefObject<T | null>) {
  const armed = useRef(false)
  useEffect(() => {
    if (!armed.current) return
    armed.current = false
    target.current?.focus()
  }, [toggle, target])
  return () => {
    armed.current = true
  }
}

function Tile({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-slate-200 px-3 py-2">
      <dt className="text-xs text-slate-500">{label}</dt>
      <dd className="text-lg font-semibold tabular-nums break-words">{value}</dd>
      {hint && <dd className="text-xs text-slate-500">{hint}</dd>}
    </div>
  )
}

/** Coverage and LTV exactly as the server computed them; nothing is calculated here. */
function Figures({ data }: { data: CollateralOverview }) {
  return (
    <dl className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4" aria-label="Security figures">
      <Tile label="Exposure (sanctioned limits)" value={formatMoney(data.exposure, data.currency)} />
      <Tile label="Coverage" value={pctText(data.coverage_pct)} hint="Lendable value after haircuts" />
      <Tile label="Tangible coverage" value={pctText(data.tangible_coverage_pct)} hint="Without guarantees and cheques" />
      <Tile label="Loan to value" value={pctText(data.ltv_pct)} hint="Limits secured by real estate" />
    </dl>
  )
}

/**
 * A facility named so two of the same product can be told apart: product, sanctioned limit and
 * maturity ("Working capital · SAR 1.2M · matures 14 Mar 2028").
 */
function facilityLabel(f: Pick<Facility, 'product' | 'sanctioned_limit' | 'maturity_date'>, currency: string): string {
  const product = PRODUCT_LABEL[f.product] ?? f.product
  const matures = f.maturity_date ? `matures ${formatDate(f.maturity_date)}` : 'no maturity date'
  return `${product} · ${formatMoney(f.sanctioned_limit, currency, true)} · ${matures}`
}

function AddForm({ companyId, currency, onDone }: { companyId: string; currency: string; onDone: () => void }) {
  const add = useAddCollateral(companyId)
  const facilities = useFacilities(companyId)
  const [type, setType] = useState<Collateral['collateral_type']>('REAL_ESTATE')
  const [description, setDescription] = useState('')
  const [value, setValue] = useState('')
  const [facility, setFacility] = useState('')
  const [valued, setValued] = useState(today)
  const [valuer, setValuer] = useState('')
  const [charge, setCharge] = useState(false)
  const [guarantor, setGuarantor] = useState('')
  const guarantee = GUARANTEES.includes(type)
  const dated = REVALUED.includes(type)
  const registrable = REGISTRABLE.includes(type)
  // The Add security button that opened this form is gone with the open, so focus moves here.
  const firstRef = useRef<HTMLSelectElement>(null)
  useEffect(() => firstRef.current?.focus(), [])

  function submit(e: FormEvent) {
    e.preventDefault()
    const body: CollateralIn = {
      collateral_type: type,
      description,
      market_value: value,
      facility_id: facility || null,
      valuation_date: dated && valued ? valued : null,
      valuer: dated && valuer ? valuer : null,
      // A tick left over from a registrable type is not sent for one the bank never registers.
      charge_registered: registrable && charge,
      guarantor_name: guarantee ? guarantor : null,
    }
    add.mutate(body, { onSuccess: onDone })
  }

  return (
    <form onSubmit={submit} aria-label="Add security" className="mt-4 space-y-3 rounded-lg border border-slate-200 p-4 text-sm">
      <div className="grid gap-3 sm:grid-cols-3">
        <label className="block">
          <span className="text-xs text-slate-500">Type</span>
          <select ref={firstRef} value={type} onChange={(e) => setType(e.target.value as typeof type)} className={INPUT}>
            {TYPES.map((t) => <option key={t} value={t}>{COLLATERAL_LABEL[t]}</option>)}
          </select>
        </label>
        <label className="block sm:col-span-2">
          <span className="text-xs text-slate-500">Description</span>
          <input value={description} onChange={(e) => setDescription(e.target.value)} minLength={3} maxLength={255} required className={INPUT} />
        </label>
        <label className="block">
          <span className="text-xs text-slate-500">Market value</span>
          <input type="number" min="0" step="0.01" value={value} onChange={(e) => setValue(e.target.value)} required className={INPUT} />
        </label>
        <label className="block">
          <span className="text-xs text-slate-500">Secures</span>
          <select value={facility} onChange={(e) => setFacility(e.target.value)} className={INPUT}>
            <option value="">The whole account</option>
            {facilities.data?.map((f) => <option key={f.id} value={f.id}>{facilityLabel(f, currency)}</option>)}
          </select>
        </label>
        {guarantee && (
          <label className="block">
            <span className="text-xs text-slate-500">Guarantor</span>
            <input value={guarantor} onChange={(e) => setGuarantor(e.target.value)} maxLength={255} required className={INPUT} />
          </label>
        )}
        {registrable && (
          <label className="flex items-center gap-2 pt-5">
            <input type="checkbox" checked={charge} onChange={(e) => setCharge(e.target.checked)} />
            <span>Charge registered</span>
          </label>
        )}
        {dated && (
          <>
            <label className="block">
              <span className="text-xs text-slate-500">Valuation date</span>
              <input type="date" value={valued} max={today()} onChange={(e) => setValued(e.target.value)} className={INPUT} />
            </label>
            <label className="block sm:col-span-2">
              <span className="text-xs text-slate-500">Valuer (optional)</span>
              <input value={valuer} onChange={(e) => setValuer(e.target.value)} maxLength={255} className={INPUT} />
            </label>
          </>
        )}
      </div>
      {add.isError && <p role="alert" className="text-rose-700">{add.error.message}</p>}
      <div className="flex gap-2">
        <button type="submit" disabled={add.isPending} className="rounded-lg bg-brand-600 px-4 py-2 font-medium text-white hover:bg-brand-700 disabled:opacity-60">
          {add.isPending ? 'Saving…' : 'Add security'}
        </button>
        <button type="button" onClick={onDone} className="rounded-lg border border-slate-300 px-4 py-2">Cancel</button>
      </div>
    </form>
  )
}

function RevalueForm({ companyId, item, onDone }: { companyId: string; item: Collateral; onDone: () => void }) {
  const update = useUpdateCollateral(companyId)
  const [value, setValue] = useState(item.market_value)
  // The date starts at the recorded one, so ticking only the charge leaves a stale valuation stale.
  // A new market value moves it to today until the user picks a date themselves.
  const recorded = item.valuation_date ?? ''
  const [picked, setPicked] = useState<string | null>(null)
  const [valuer, setValuer] = useState(item.valuer ?? '')
  const [charge, setCharge] = useState(item.charge_registered)
  const dated = REVALUED.includes(item.collateral_type)
  const registrable = REGISTRABLE.includes(item.collateral_type)
  const revalued = Number(value) !== Number(item.market_value)
  const valued = picked ?? (revalued ? today() : recorded)
  const valuerChanged = (valuer.trim() || null) !== item.valuer
  // The Revalue button that opened this form is gone with the open, so focus moves here.
  const firstRef = useRef<HTMLInputElement>(null)
  useEffect(() => firstRef.current?.focus(), [])

  function submit(e: FormEvent) {
    e.preventDefault()
    update.mutate(
      {
        id: item.id,
        body: {
          ...(revalued ? { market_value: value } : {}),
          ...(registrable ? { charge_registered: charge } : {}),
          ...(dated && (revalued || picked !== null) ? { valuation_date: valued || null } : {}),
          ...(dated && valuerChanged ? { valuer: valuer || null } : {}),
        },
      },
      { onSuccess: onDone },
    )
  }

  return (
    <form onSubmit={submit} aria-label={`Revalue ${item.description}`} className="space-y-3 text-sm">
      <div className="grid gap-3 sm:grid-cols-4">
        <label className="block">
          <span className="text-xs text-slate-500">Market value</span>
          <input ref={firstRef} type="number" min="0" step="0.01" value={value} onChange={(e) => setValue(e.target.value)} required className={INPUT} />
        </label>
        {dated && (
          <>
            <div>
              <label className="block">
                <span className="text-xs text-slate-500">Valuation date</span>
                <input
                  type="date"
                  value={valued}
                  min={recorded || undefined}
                  max={today()}
                  onChange={(e) => setPicked(e.target.value)}
                  required={revalued || recorded !== ''}
                  aria-describedby={recorded ? `valued-hint-${item.id}` : undefined}
                  className={INPUT}
                />
              </label>
              {recorded && (
                <p id={`valued-hint-${item.id}`} className="mt-1 text-xs text-slate-500">
                  Can't be cleared or set before {recorded}, the date on record.
                </p>
              )}
            </div>
            <label className="block">
              <span className="text-xs text-slate-500">Valuer (optional)</span>
              <input value={valuer} onChange={(e) => setValuer(e.target.value)} maxLength={255} className={INPUT} />
            </label>
          </>
        )}
        {registrable && (
          <label className="flex items-center gap-2 pt-5">
            <input type="checkbox" checked={charge} onChange={(e) => setCharge(e.target.checked)} />
            <span>Charge registered</span>
          </label>
        )}
      </div>
      {update.isError && <p role="alert" className="text-rose-700">{update.error.message}</p>}
      <div className="flex gap-2">
        <button type="submit" disabled={update.isPending} className="rounded-lg bg-brand-600 px-3 py-1.5 font-medium text-white hover:bg-brand-700 disabled:opacity-60">
          {update.isPending ? 'Saving…' : 'Save'}
        </button>
        <button type="button" onClick={onDone} className="rounded-lg border border-slate-300 px-3 py-1.5">Cancel</button>
      </div>
    </form>
  )
}

function ReleaseButton({ companyId, item, onReleased }: { companyId: string; item: Collateral; onReleased: () => void }) {
  const update = useUpdateCollateral(companyId)
  const [asking, setAsking] = useState(false)
  // Release swaps for Confirm and Keep swaps back: focus follows to the control that replaced it.
  const swapped = useRef<HTMLButtonElement>(null)
  const armSwap = useFocusAfterToggle(asking, swapped)
  const toggle = (next: boolean) => {
    armSwap()
    setAsking(next)
  }
  if (!asking)
    return (
      <button ref={swapped} type="button" onClick={() => toggle(true)} aria-label={`Release ${item.description}`} className="text-slate-600 underline">
        Release
      </button>
    )
  return (
    <span className="inline-flex items-center gap-2">
      <button
        ref={swapped}
        type="button"
        disabled={update.isPending}
        // A released item has no actions left, so focus goes to the panel heading.
        onClick={() => update.mutateAsync({ id: item.id, body: { status: 'RELEASED' } }).then(onReleased, () => {})}
        className="rounded-md bg-rose-600 px-2 py-0.5 text-white disabled:opacity-60"
      >
        Confirm release
      </button>
      <button type="button" onClick={() => toggle(false)} className="underline">Keep</button>
      {update.isError && <span role="alert" className="text-rose-700">{update.error.message}</span>}
    </span>
  )
}

function Row({ item, data, companyId, onReleased }: { item: Collateral; data: CollateralOverview; companyId: string; onReleased: () => void }) {
  const facilities = useFacilities(companyId)
  const [revaluing, setRevaluing] = useState(false)
  const revalueRef = useRef<HTMLButtonElement>(null)
  const armRevalue = useFocusAfterToggle(revaluing, revalueRef)
  const closeRevalue = () => {
    armRevalue()
    setRevaluing(false)
  }
  const facility = item.facility_id ? facilities.data?.find((f) => f.id === item.facility_id) : undefined
  const active = item.status === 'ACTIVE'
  const money = (v: string) => formatMoney(v, item.currency)
  return (
    <>
      <tr className={active ? '' : 'text-slate-500'}>
        <td className="px-3 py-2">
          <div className="font-medium">{COLLATERAL_LABEL[item.collateral_type]}</div>
          <div className="text-xs text-slate-500">
            {item.description}
            {item.guarantor_name && <> · guarantor {item.guarantor_name}</>}
          </div>
        </td>
        <td className="px-3 py-2">
          {facility
            ? facilityLabel(facility, data.currency)
            : item.facility_product
              ? (PRODUCT_LABEL[item.facility_product] ?? item.facility_product)
              : 'Whole account'}
        </td>
        <td className="px-3 py-2 text-right tabular-nums">{money(item.market_value)}</td>
        <td className="px-3 py-2 text-right tabular-nums">{item.haircut_pct}%</td>
        <td className="px-3 py-2 text-right tabular-nums">{item.lendable_value === null ? '—' : money(item.lendable_value)}</td>
        <td className="px-3 py-2">
          {formatDate(item.valuation_date)}
          {item.stale && (
            <span className="ml-1 align-middle">
              <Badge tone={item.stale === 'HIGH' ? 'bad' : 'warn'}>{item.valuation_date ? 'Valuation stale' : 'No valuation date'}</Badge>
            </span>
          )}
        </td>
        <td className="px-3 py-2">
          {!REGISTRABLE.includes(item.collateral_type) ? '—' : item.charge_registered ? <Badge tone="good">Registered</Badge> : <Badge tone="warn">Not registered</Badge>}
        </td>
        <td className="px-3 py-2">{active ? 'Active' : 'Released'}</td>
        <td className="px-3 py-2 text-right whitespace-nowrap">
          {data.can_edit && active && !revaluing && (
            <span className="inline-flex gap-3">
              <button ref={revalueRef} type="button" onClick={() => setRevaluing(true)} aria-label={`Revalue ${item.description}`} className="text-brand-700 underline">
                Revalue
              </button>
              <ReleaseButton companyId={companyId} item={item} onReleased={onReleased} />
            </span>
          )}
        </td>
      </tr>
      {revaluing && (
        <tr>
          <td colSpan={9} className="bg-slate-50 px-3 py-3">
            <RevalueForm companyId={companyId} item={item} onDone={closeRevalue} />
          </td>
        </tr>
      )}
    </>
  )
}

/** The account's Security tab: the register, coverage and LTV from the server, stale valuations. */
export function SecurityPanel({ companyId }: { companyId: string }) {
  const q = useCollateral(companyId)
  const [adding, setAdding] = useState(false)
  const headingRef = useRef<HTMLHeadingElement>(null)
  const panelRef = useRef<HTMLDivElement>(null)
  const addRef = useRef<HTMLButtonElement>(null)
  const armAdd = useFocusAfterToggle(adding, addRef)
  const closeAdd = () => {
    armAdd()
    setAdding(false)
  }
  const focusHeading = () => {
    const active = document.activeElement
    if (!active || active === document.body || panelRef.current?.contains(active)) headingRef.current?.focus()
  }
  if (q.isPending) return <Loading />
  if (q.isError) return <ErrorState error={q.error} onRetry={() => void q.refetch()} />
  const data = q.data
  return (
    <Card className="p-5">
      <div ref={panelRef}>
        <div className="mb-3 flex items-center justify-between gap-2">
          <h2 ref={headingRef} tabIndex={-1} className="text-sm font-semibold">Security</h2>
          {data.can_edit && !adding && (
            <button ref={addRef} type="button" onClick={() => setAdding(true)} className="rounded-lg border border-slate-300 px-3 py-1.5 text-sm">
              Add security
            </button>
          )}
        </div>
        <Figures data={data} />
        <p className="mt-2 text-xs text-slate-500">{data.haircut_source} Coverage is context for credit; it does not change the risk grade.</p>
        {data.stale_ids.length > 0 && (
          <p role="status" className="mt-3 rounded-lg bg-amber-50 px-3 py-2 text-sm text-amber-900">
            {countOf(data.stale_ids.length, 'valuation')} out of date (older than {data.valuation_max_months} months, or undated). The
            early-warning scan raises an alert for each until it is revalued.
          </p>
        )}
        {adding && <AddForm companyId={companyId} currency={data.currency} onDone={closeAdd} />}
        {data.items.length === 0 ? (
          <EmptyState title="No security recorded" />
        ) : (
          // Read-only viewers (compliance, or every item released) get no buttons in the table, so the
          // scrolling wrapper itself must take focus. Named apart from the table's caption.
          <ScrollArea label="Security table" className="mt-4">
            <table className="w-full text-sm">
              <caption className="sr-only">Security items</caption>
              <thead className="text-left text-xs text-slate-500">
                <tr>
                  <th className="px-3 py-1.5 font-medium">Type</th>
                  <th className="px-3 py-1.5 font-medium">Secures</th>
                  <th className="px-3 py-1.5 text-right font-medium">Market value</th>
                  <th className="px-3 py-1.5 text-right font-medium">Haircut</th>
                  <th className="px-3 py-1.5 text-right font-medium">Lendable</th>
                  <th className="px-3 py-1.5 font-medium">Valued</th>
                  <th className="px-3 py-1.5 font-medium">Charge</th>
                  <th className="px-3 py-1.5 font-medium">Status</th>
                  <th className="px-3 py-1.5"><span className="sr-only">Actions</span></th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {data.items.map((i) => <Row key={i.id} item={i} data={data} companyId={companyId} onReleased={focusHeading} />)}
              </tbody>
            </table>
          </ScrollArea>
        )}
      </div>
    </Card>
  )
}
