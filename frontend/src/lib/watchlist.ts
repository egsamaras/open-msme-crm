import type { Tone } from '@/components/ui'

export type WatchStatus = 'STANDARD' | 'WATCH' | 'REMEDIAL'

export const WATCH_LABEL: Record<WatchStatus, string> = { STANDARD: 'Standard', WATCH: 'Watch', REMEDIAL: 'Remedial' }

export const WATCH_TONE: Record<WatchStatus, Tone> = { STANDARD: 'neutral', WATCH: 'warn', REMEDIAL: 'bad' }

/** The action plan the portfolio scan proposes; offered as a starting point in the dialog. */
export const PLAN_TEMPLATE = 'Monthly call; obtain management accounts; review covenant position'

/** Who may ask for a watchlist change: the account's RM, a credit officer, an admin. Cosmetic:
 * the server enforces it. */
export function canAskWatchlist(role: string | undefined, userId: string | undefined, account: { rm_id: string | null }): boolean {
  if (role === 'CREDIT_OFFICER' || role === 'ADMIN') return true
  return role === 'RM' && account.rm_id === userId
}

/** Who may record a watchlist review held: a credit officer or an admin. Cosmetic: the server
 * enforces it. */
export function canRecordWatchReview(role: string | undefined): boolean {
  return role === 'CREDIT_OFFICER' || role === 'ADMIN'
}

/** The UTC date `days` from now as YYYY-MM-DD (the server's "today" is UTC). */
export function isoInDays(days: number): string {
  const d = new Date()
  d.setUTCDate(d.getUTCDate() + days)
  return d.toISOString().slice(0, 10)
}
