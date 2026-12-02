import type { ReviewDue } from '@/api/renewals'
import { dayCount, formatDate, PRODUCT_LABEL } from '@/lib/format'

/** "in 45 days", "today", "overdue by 10 days". */
export function whenText(daysLeft: number): string {
  if (daysLeft < 0) return `overdue by ${dayCount(-daysLeft)}`
  if (daysLeft === 0) return 'today'
  return `in ${dayCount(daysLeft)}`
}

/** What is due, in one line. */
export function dueLine(item: ReviewDue, showCompany: boolean): string {
  const who = showCompany ? ` for ${item.company_name}` : ''
  if (item.kind === 'MATURITY') {
    const product = item.product ? PRODUCT_LABEL[item.product] ?? item.product : 'Facility'
    const label = product.charAt(0).toUpperCase() + product.slice(1)
    return `${label}${who} matures ${formatDate(item.due_date)}`
  }
  return `Annual credit review${who} due ${formatDate(item.due_date)}`
}
