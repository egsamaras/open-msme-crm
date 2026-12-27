import { Plus } from 'lucide-react'
import { useEffect, useId, useRef, useState, type FormEvent } from 'react'
import { useCreateTask } from '@/api/queries'
import { Loading } from '@/components/ui'
import { todayInput } from '@/lib/deals'
import { useAccounts } from '@/pages/accounts'

/**
 * "Add task" button that opens a small form for a manual task. Pass `companyId` on an account page;
 * otherwise the user picks one of the accounts they can see. Anyone who can see an account may add
 * a task to it; the server assigns it to whoever adds it.
 */
export function AddTaskButton({ companyId }: { companyId?: string }) {
  const [open, setOpen] = useState(false)
  const [added, setAdded] = useState<string | null>(null)
  const triggerRef = useRef<HTMLButtonElement>(null)
  const wasOpen = useRef(false)

  useEffect(() => {
    // Back on the button after closing the form, so keyboard users don't lose their place.
    if (!open && wasOpen.current) triggerRef.current?.focus()
    wasOpen.current = open
  }, [open])

  return (
    <div className="text-sm">
      {open ? (
        <AddTaskForm
          companyId={companyId}
          onCancel={() => setOpen(false)}
          onAdded={(title) => {
            setAdded(title)
            setOpen(false)
          }}
        />
      ) : (
        <button
          ref={triggerRef}
          type="button"
          onClick={() => {
            setAdded(null)
            setOpen(true)
          }}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-300 bg-white px-2 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50"
        >
          <Plus className="size-3.5" aria-hidden /> Add task
        </button>
      )}
      <p role="status" className="sr-only">{added ? `Task "${added}" added` : ''}</p>
    </div>
  )
}

function AddTaskForm({ companyId, onCancel, onAdded }: { companyId?: string; onCancel: () => void; onAdded: (title: string) => void }) {
  const create = useCreateTask()
  const id = useId()
  const formRef = useRef<HTMLFormElement>(null)
  const [company, setCompany] = useState(companyId ?? '')
  const [title, setTitle] = useState('')
  const [due, setDue] = useState('')
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    formRef.current?.querySelector<HTMLElement>('select, input')?.focus()
  }, [])

  function submit(e: FormEvent) {
    e.preventDefault()
    // The button stays focusable while sending: disabling it would drop focus out of the form and
    // Escape would stop working. So a second press is ignored here instead.
    if (create.isPending) return
    const t = title.trim()
    const problem = !company
      ? 'Choose an account.'
      : t.length < 3
        ? 'Give the task a title of at least 3 characters.'
        : due && due < todayInput()
          ? "The due date can't be in the past."
          : null
    setError(problem)
    if (problem) return
    create.mutate(
      // No assignee: the server gives the task to whoever adds it.
      { company_id: company, title: t, due_date: due || null },
      { onSuccess: () => onAdded(t) },
    )
  }

  const message = error ?? (create.isError ? create.error.message : null)
  return (
    <form
      ref={formRef}
      onSubmit={submit}
      noValidate
      aria-label="New task"
      onKeyDown={(e) => e.key === 'Escape' && !create.isPending && onCancel()}
      className="space-y-2 rounded-lg border border-slate-200 bg-slate-50 p-3"
    >
      {!companyId && <AccountSelect id={`${id}-account`} value={company} onChange={setCompany} />}
      <div className="grid gap-2 sm:grid-cols-[1fr_auto]">
        <label className="block">
          <span className="text-xs text-slate-500">Task</span>
          <input value={title} onChange={(e) => setTitle(e.target.value)} maxLength={255} placeholder="e.g. Call about the LC renewal" className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5" />
        </label>
        <label className="block">
          <span className="text-xs text-slate-500">Due (optional)</span>
          <input type="date" value={due} min={todayInput()} onChange={(e) => setDue(e.target.value)} className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5" />
        </label>
      </div>
      <p className="text-xs text-slate-500">Assigned to you.</p>
      {message && <p role="alert" className="text-rose-700">{message}</p>}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onCancel} disabled={create.isPending} className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-700 hover:bg-slate-50 disabled:opacity-60">
          Cancel
        </button>
        <button type="submit" aria-disabled={create.isPending} className="rounded-lg bg-brand-600 px-3 py-1.5 font-medium text-white hover:bg-brand-700 aria-disabled:opacity-60">
          {create.isPending ? 'Adding…' : 'Add task'}
        </button>
      </div>
    </form>
  )
}

function AccountSelect({ id, value, onChange }: { id: string; value: string; onChange: (id: string) => void }) {
  const accounts = useAccounts('')
  if (accounts.isPending) return <Loading label="Loading accounts…" />
  if (accounts.isError) {
    return (
      <p role="alert" className="text-rose-700">
        Couldn't load your accounts: {accounts.error.message}{' '}
        <button type="button" onClick={() => void accounts.refetch()} className="underline">Try again</button>
      </p>
    )
  }
  if (accounts.data.length === 0) return <p className="text-slate-600">You have no accounts to add a task to.</p>
  return (
    <label htmlFor={id} className="block">
      <span className="text-xs text-slate-500">Account</span>
      <select id={id} value={value} onChange={(e) => onChange(e.target.value)} className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-2 py-1.5">
        <option value="">Choose an account…</option>
        {accounts.data.map((a) => (
          <option key={a.id} value={a.id}>{a.trading_name ?? a.legal_name}</option>
        ))}
      </select>
    </label>
  )
}
