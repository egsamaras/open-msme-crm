import type { Product } from '@/api/queries'

/** A positive amount with at most two decimals and 16 whole digits, as Numeric(18, 2) holds. */
const AMOUNT = /^\d{1,16}(\.\d{1,2})?$/

/** Today's local date as a date input holds it (`YYYY-MM-DD`). */
export function todayInput(): string {
  const d = new Date()
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}

export type DealFields = { company: string; title: string; product: Product | ''; amount: string; close: string }

/** Client-side checks that mirror DealIn. The server still validates everything. */
export function validateDeal(f: DealFields): Partial<Record<keyof DealFields, string>> {
  const errors: Partial<Record<keyof DealFields, string>> = {}
  if (!f.company) errors.company = 'Choose an account.'
  const title = f.title.trim()
  if (title.length < 3) errors.title = 'Give the deal a title of at least 3 characters.'
  else if (title.length > 255) errors.title = 'Keep the title to 255 characters.'
  if (!f.product) errors.product = 'Choose a product.'
  const amount = f.amount.replaceAll(',', '').trim()
  if (!AMOUNT.test(amount) || !/[1-9]/.test(amount)) {
    errors.amount = 'Enter an amount above zero, with at most two decimals.'
  }
  if (f.close && f.close < todayInput()) errors.close = "Expected close can't be in the past."
  return errors
}
