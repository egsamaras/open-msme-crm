/** Shared number formatting. Amounts arrive from the API as decimal strings. */

export function toNumber(value: string | number): number {
  return typeof value === 'number' ? value : Number(value)
}

export function formatMoney(value: string | number, currency: string, compact = false): string {
  return new Intl.NumberFormat('en-US', {
    style: 'currency',
    currency,
    notation: compact ? 'compact' : 'standard',
    maximumFractionDigits: compact ? 1 : 0,
    minimumFractionDigits: 0,
  }).format(toNumber(value))
}

/** Ratio of two decimal strings as a percentage, or null when the base is zero. */
export function percentOf(part: string | number, whole: string | number): number | null {
  const w = toNumber(whole)
  return w === 0 ? null : (toNumber(part) / w) * 100
}

export function formatPct(value: number | null, digits = 0): string {
  return value === null ? '—' : `${value.toFixed(digits)}%`
}

/** A calendar date with no time of day (`YYYY-MM-DD`), as the API sends due and expiry dates. */
const DATE_ONLY = /^\d{4}-\d{2}-\d{2}$/

/**
 * A date-only value is shown as written, in every timezone. `new Date('2026-11-26')` is midnight
 * UTC, which local time west of UTC shows as the day before. A timestamp is shown in local time.
 */
function formatWith(iso: string, options: Intl.DateTimeFormatOptions): string {
  const zone = DATE_ONLY.test(iso) ? { timeZone: 'UTC' } : {}
  return new Intl.DateTimeFormat('en-GB', { ...options, ...zone }).format(new Date(iso))
}

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return '—'
  return formatWith(iso, { day: 'numeric', month: 'short', year: 'numeric' })
}

/** A timestamp with its local time of day, e.g. "1 Dec 2026, 14:05". */
export function formatDateTime(iso: string): string {
  return formatWith(iso, { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' })
}

/** Calendar days from today (local) to a date-only value; negative once it has passed. */
export function daysUntil(iso: string, today: Date = new Date()): number {
  const start = Date.UTC(today.getFullYear(), today.getMonth(), today.getDate())
  const [y, m, d] = iso.split('-').map(Number)
  return Math.round((Date.UTC(y!, m! - 1, d!) - start) / 86_400_000)
}

/** A number with its noun in the right form: "1 cheque", "3 cheques", "0 citations". */
export function countOf(n: number, singular: string, plural = `${singular}s`): string {
  return `${n} ${n === 1 ? singular : plural}`
}

/** A number of days in words: "1 day", "18 days". */
export function dayCount(days: number): string {
  return countOf(days, 'day')
}

/**
 * A document's expiry in words, the same on the Accounts list and the account's Documents tab.
 * `days` comes from `daysUntil`.
 */
export function expiryLabel(days: number): string {
  if (days < 0) return 'Expired'
  if (days === 0) return 'Expires today'
  return `${dayCount(days)} left`
}

export const ROLE_LABEL: Record<string, string> = {
  RM: 'Relationship manager',
  CREDIT_OFFICER: 'Credit officer',
  COMPLIANCE: 'Compliance officer',
  ADMIN: 'Admin',
}

export function titleCase(value: string): string {
  return value.toLowerCase().replace(/_/g, ' ').replace(/^\w/, (c) => c.toUpperCase())
}

export const PRODUCT_LABEL: Record<string, string> = {
  WORKING_CAPITAL: 'Working capital',
  TERM_LOAN: 'Term loan',
  TRADE_FINANCE_LC: 'Trade finance (LC)',
  LETTER_OF_GUARANTEE: 'Letter of guarantee',
  POS_MERCHANT: 'POS merchant',
  FX_LINE: 'FX line',
  CASH_MANAGEMENT: 'Cash management',
  MURABAHA: 'Murabaha',
  IJARA: 'Ijara',
}

export const STAGE_LABEL: Record<string, string> = {
  LEAD: 'Lead',
  QUALIFICATION: 'Qualification',
  DOC_COLLECTION: 'Documents',
  CREDIT_UNDERWRITING: 'Underwriting',
  APPROVAL: 'Approval',
  DISBURSED: 'Disbursed',
  LOST: 'Lost',
}

export const DOC_LABEL: Record<string, string> = {
  TRADE_LICENSE: 'Trade licence',
  CR_CERTIFICATE: 'CR certificate',
  FINANCIAL_STATEMENT: 'Financial statements',
  BANK_STATEMENT: 'Bank statements',
  TAX_RETURN: 'Tax return',
  UBO_DECLARATION: 'UBO declaration',
}

export function formatRatio(value: string | null | undefined, digits = 2): string {
  return value == null ? '—' : `${toNumber(value).toFixed(digits)}×`
}

export function formatMonth(iso: string): string {
  return formatWith(iso, { month: 'short', year: '2-digit' })
}

export function formatDayMonth(iso: string): string {
  return formatWith(iso, { day: 'numeric', month: 'short' })
}

/** A duration in seconds, short: "45 s", "12 min", "3.5 h", "2.0 d"; "—" for none. */
export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '—'
  // Round first, then pick the unit, so 59.6 s reads "1 min" (not "60 s") and 23.96 h "1.0 d".
  if (Math.round(seconds) < 60) return `${Math.round(seconds)} s`
  if (Math.round(seconds / 60) < 60) return `${Math.round(seconds / 60)} min`
  if (Number((seconds / 3600).toFixed(1)) < 24) return `${(seconds / 3600).toFixed(1)} h`
  return `${(seconds / 86_400).toFixed(1)} d`
}

/** The header badge text for the configured LLM: "AI: mock mode", or the provider and model. */
export function aiBadgeLabel(info: { llm_provider: string; llm_model?: string | null }): string {
  if (info.llm_provider === 'mock') return 'AI: mock mode'
  return info.llm_model ? `AI: ${info.llm_provider} · ${info.llm_model}` : `AI: ${info.llm_provider}`
}

/** Providers that call no model: mock answers from rules, replay answers from recorded cassettes. */
const NO_LIVE_MODEL = new Set(['mock', 'replay'])

/** The badge colour: amber only when a live model answers. */
export function aiBadgeTone(info: { llm_provider: string }): 'info' | 'warn' {
  return NO_LIVE_MODEL.has(info.llm_provider) ? 'info' : 'warn'
}
