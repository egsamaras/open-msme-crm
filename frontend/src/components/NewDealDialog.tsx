import { Plus } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useCreateDeal, type DealDetail, type Product } from '@/api/queries'
import { useMe } from '@/auth'
import { Loading } from '@/components/ui'
import { todayInput, validateDeal, type DealFields } from '@/lib/deals'
import { PRODUCT_LABEL } from '@/lib/format'
import { useAccounts } from '@/pages/accounts'

/** RMs and admins may open deals, as on the server (which enforces it; hiding is cosmetic). */
export const DEAL_CREATE_ROLES = new Set(['RM', 'ADMIN'])

const PRODUCTS = Object.keys(PRODUCT_LABEL) as Product[]

type Account = { id: string; name: string; currency: string }

/**
 * "New deal" button and its dialog. On an account page pass `account` to preselect it; otherwise
 * the RM picks one of the accounts they can see. `onCreated` gets the new deal.
 */
export function NewDealButton({ account, onCreated }: { account?: Account; onCreated: (deal: DealDetail) => void }) {
  const me = useMe()
  const [open, setOpen] = useState(false)
  const triggerRef = useRef<HTMLButtonElement>(null)
  if (!DEAL_CREATE_ROLES.has(me.data?.role ?? '')) return null

  const close = () => {
    setOpen(false)
    triggerRef.current?.focus()
  }
  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1 rounded-lg bg-brand-600 px-3 py-1.5 text-sm font-medium text-white hover:bg-brand-700"
      >
        <Plus className="size-4" aria-hidden /> New deal
      </button>
      {open && (
        <NewDealDialog
          account={account}
          onClose={close}
          onCreated={(deal) => {
            setOpen(false)
            onCreated(deal)
          }}
        />
      )}
    </>
  )
}

function AccountPicker({ value, onChange, invalid, describedBy }: { value: string; onChange: (id: string, currency: string) => void; invalid: boolean; describedBy?: string }) {
  const accounts = useAccounts('')
  const id = useId()
  if (accounts.isPending) return <Loading label="Loading accounts…" />
  if (accounts.isError) {
    return (
      <p role="alert" className="text-rose-700">
        Couldn't load your accounts: {accounts.error.message}{' '}
        <button type="button" onClick={() => void accounts.refetch()} className="underline">Try again</button>
      </p>
    )
  }
  if (accounts.data.length === 0) return <p className="text-slate-600">You have no accounts to open a deal on.</p>
  return (
    <label htmlFor={id} className="block">
      <span className="text-xs text-slate-500">Account</span>
      <select
        id={id}
        value={value}
        aria-invalid={invalid || undefined}
        aria-describedby={describedBy}
        onChange={(e) => {
          const a = accounts.data.find((r) => r.id === e.target.value)
          onChange(e.target.value, a?.currency ?? '')
        }}
        className="mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5"
      >
        <option value="">Choose an account…</option>
        {accounts.data.map((a) => (
          <option key={a.id} value={a.id}>{a.trading_name ?? a.legal_name}</option>
        ))}
      </select>
    </label>
  )
}

function NewDealDialog({ account, onClose, onCreated }: { account?: Account; onClose: () => void; onCreated: (deal: DealDetail) => void }) {
  const create = useCreateDeal()
  const titleId = useId()
  const fieldId = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const [fields, setFields] = useState<DealFields>({ company: account?.id ?? '', title: '', product: '', amount: '', close: '' })
  const [currency, setCurrency] = useState(account?.currency ?? '')
  const [errors, setErrors] = useState<Partial<Record<keyof DealFields, string>>>({})
  const set = (key: keyof DealFields) => (value: string) => setFields((f) => ({ ...f, [key]: value }))
  const err = (key: keyof DealFields) => (errors[key] ? `${fieldId}-${key}-error` : undefined)

  useEffect(() => {
    formRef.current?.querySelector<HTMLElement>('select, input')?.focus()
  }, [])

  function dismiss() {
    if (!create.isPending) onClose()
  }

  function submit(e: FormEvent) {
    e.preventDefault()
    // The button stays focusable while sending: disabling it would drop focus out of the dialog and
    // Escape would stop working. So a second press is ignored here instead.
    if (create.isPending) return
    const found = validateDeal(fields)
    setErrors(found)
    if (Object.keys(found).length > 0) {
      const first = Object.keys(found)[0]
      formRef.current?.querySelector<HTMLElement>(`[data-field="${first}"] select, [data-field="${first}"] input`)?.focus()
      return
    }
    create.mutate(
      {
        company_id: fields.company,
        title: fields.title.trim(),
        product: fields.product as Product,
        // Money travels as a decimal string, never a float.
        requested_amount: fields.amount.replaceAll(',', '').trim(),
        expected_close: fields.close || null,
      },
      { onSuccess: onCreated },
    )
  }

  const errorText = (key: keyof DealFields) =>
    errors[key] && <p id={err(key)} className="mt-1 text-xs text-rose-700">{errors[key]}</p>
  const input = 'mt-1 w-full rounded-lg border border-slate-300 px-2 py-1.5 aria-[invalid=true]:border-rose-500'

  return (
    <div className="fixed inset-0 z-50 grid place-items-center px-4">
      <div className="absolute inset-0 bg-slate-900/30" onClick={dismiss} aria-hidden />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onKeyDown={(e) => e.key === 'Escape' && dismiss()}
        className="relative max-h-full w-full max-w-md overflow-y-auto rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id={titleId} className="text-lg font-semibold">New deal</h2>
        <p className="mt-1 text-sm text-slate-500">
          {account ? `For ${account.name}. ` : ''}It starts as a lead, owned by you.
        </p>
        <form ref={formRef} onSubmit={submit} noValidate className="mt-4 space-y-3 text-sm">
          <div data-field="company">
            {account ? null : (
              <AccountPicker
                value={fields.company}
                invalid={!!errors.company}
                describedBy={err('company')}
                onChange={(id, cur) => {
                  set('company')(id)
                  setCurrency(cur)
                }}
              />
            )}
            {errorText('company')}
          </div>
          <div data-field="title">
            <label className="block">
              <span className="text-xs text-slate-500">Title</span>
              <input value={fields.title} onChange={(e) => set('title')(e.target.value)} maxLength={255} placeholder="e.g. Working capital renewal" aria-invalid={!!errors.title || undefined} aria-describedby={err('title')} className={input} />
            </label>
            {errorText('title')}
          </div>
          <div data-field="product">
            <label className="block">
              <span className="text-xs text-slate-500">Product</span>
              <select value={fields.product} onChange={(e) => set('product')(e.target.value)} aria-invalid={!!errors.product || undefined} aria-describedby={err('product')} className={input}>
                <option value="">Choose a product…</option>
                {PRODUCTS.map((p) => <option key={p} value={p}>{PRODUCT_LABEL[p]}</option>)}
              </select>
            </label>
            {errorText('product')}
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div data-field="amount">
              <label className="block">
                <span className="text-xs text-slate-500">Requested amount{currency ? ` (${currency})` : ''}</span>
                <input inputMode="decimal" value={fields.amount} onChange={(e) => set('amount')(e.target.value)} placeholder="1,250,000" aria-invalid={!!errors.amount || undefined} aria-describedby={err('amount')} className={`${input} tabular-nums`} />
              </label>
              {errorText('amount')}
            </div>
            <div data-field="close">
              <label className="block">
                <span className="text-xs text-slate-500">Expected close (optional)</span>
                <input type="date" value={fields.close} min={todayInput()} onChange={(e) => set('close')(e.target.value)} aria-invalid={!!errors.close || undefined} aria-describedby={err('close')} className={input} />
              </label>
              {errorText('close')}
            </div>
          </div>
          {create.isError && <p role="alert" className="text-rose-700">{create.error.message}</p>}
          <div className="flex justify-end gap-2 pt-2">
            <button type="button" onClick={dismiss} disabled={create.isPending} className="rounded-lg border border-slate-300 px-4 py-2 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60">
              Cancel
            </button>
            <button type="submit" aria-disabled={create.isPending} className="rounded-lg bg-brand-600 px-4 py-2 font-medium text-white hover:bg-brand-700 aria-disabled:opacity-60">
              {create.isPending ? 'Creating…' : 'Create deal'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
