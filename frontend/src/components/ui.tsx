import { AlertTriangle, Inbox, Loader2 } from 'lucide-react'
import type { ReactNode } from 'react'
import { cn } from '@/lib/cn'

export type Tone = 'neutral' | 'good' | 'warn' | 'bad' | 'info'

const TONES: Record<Tone, string> = {
  neutral: 'bg-slate-100 text-slate-700 ring-slate-200',
  good: 'bg-emerald-50 text-emerald-700 ring-emerald-200',
  warn: 'bg-amber-50 text-amber-800 ring-amber-200',
  bad: 'bg-rose-50 text-rose-700 ring-rose-200',
  info: 'bg-brand-50 text-brand-700 ring-brand-100',
}

export function Badge({
  tone = 'neutral',
  className,
  title,
  children,
}: {
  tone?: Tone
  className?: string
  title?: string
  children: ReactNode
}) {
  return (
    <span
      title={title}
      className={cn(
        'inline-flex items-center gap-1 whitespace-nowrap rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset',
        TONES[tone],
        className,
      )}
    >
      {children}
    </span>
  )
}

export function Card({ className, children }: { className?: string; children: ReactNode }) {
  return (
    <div className={cn('rounded-xl border border-slate-200 bg-white shadow-sm', className)}>
      {children}
    </div>
  )
}

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string
  description?: string
  actions?: ReactNode
}) {
  return (
    <div className="mb-6 flex flex-wrap items-end justify-between gap-4">
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
        {description && <p className="mt-1 text-sm text-slate-500">{description}</p>}
      </div>
      {actions}
    </div>
  )
}

export function Loading({ label = 'Loading…' }: { label?: string }) {
  return (
    <div role="status" className="flex items-center gap-2 p-8 text-sm text-slate-500">
      <Loader2 className="size-4 animate-spin" aria-hidden />
      {label}
    </div>
  )
}

export function ErrorState({ error, onRetry }: { error: unknown; onRetry?: () => void }) {
  const message = error instanceof Error ? error.message : 'Something went wrong.'
  return (
    <div role="alert" className="flex flex-col items-start gap-3 p-8 text-sm">
      <div className="flex items-center gap-2 font-medium text-rose-700">
        <AlertTriangle className="size-4" aria-hidden />
        Couldn't load this.
      </div>
      <p className="text-slate-600">{message}</p>
      {onRetry && (
        <button type="button" onClick={onRetry} className="btn-secondary">
          Try again
        </button>
      )}
    </div>
  )
}

export function EmptyState({ title, children }: { title: string; children?: ReactNode }) {
  return (
    <div className="flex flex-col items-center gap-2 p-10 text-center text-sm text-slate-500">
      <Inbox className="size-6 text-slate-400" aria-hidden />
      <p className="font-medium text-slate-700">{title}</p>
      {children}
    </div>
  )
}

type ScrollAreaName =
  | { label: string; labelledBy?: never }
  | { labelledBy: string; label?: never }

/**
 * A scrolling wrapper (a wide table, or a long block of text or JSON) with nothing focusable inside.
 * It takes keyboard focus, so keyboard users can scroll it with the arrow keys (WCAG 2.1.1, axe
 * scrollable-region-focusable). Sideways by default; pass e.g. `max-h-48 overflow-auto` to scroll
 * both ways. Name it with `label`, or `labelledBy` a visible label next to it. When the table
 * inside has its own name (a caption or aria-label), give the group a different, shorter name
 * ("Agent table"): screen readers announce the group and then the table, so the same name twice
 * is heard twice in a row.
 */
export function ScrollArea({ label, labelledBy, className, children }: ScrollAreaName & { className?: string; children: ReactNode }) {
  return (
    // A group, not a region: the label must not clash with the section landmark around it.
    <div role="group" aria-label={label} aria-labelledby={labelledBy} tabIndex={0} className={cn('overflow-x-auto', className)}>
      {children}
    </div>
  )
}
