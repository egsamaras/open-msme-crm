import { describe, expect, it } from 'vitest'
import { describeSignal } from './ews'

describe('describeSignal', () => {
  it('puts a document expiry into words: one day, today, and after it has passed', () => {
    const expiry = (days_left: number, expiry_date: string) =>
      describeSignal('DOC_EXPIRY', { document_type: 'TRADE_LICENSE', expiry_date, days_left, threshold_days: 30 })
    expect(expiry(18, '2026-12-15')).toBe('Trade licence expires 15 Dec 2026 (in 18 days)')
    expect(expiry(1, '2026-11-28')).toBe('Trade licence expires 28 Nov 2026 (in 1 day)')
    expect(expiry(0, '2026-11-27')).toBe('Trade licence expires 27 Nov 2026 (today)')
    expect(expiry(-1, '2026-11-26')).toBe('Trade licence expired 26 Nov 2026 (1 day ago)')
    expect(expiry(-5, '2026-11-22')).toBe('Trade licence expired 22 Nov 2026 (5 days ago)')
  })

  it('counts bounced cheques and days above the line in words', () => {
    const cheques = (count: number) => describeSignal('BOUNCED_CHEQUES', { count, period: '2026-10-31' })
    expect(cheques(1)).toBe('1 bounced cheque in the month to 31 Oct 2026')
    expect(cheques(3)).toBe('3 bounced cheques in the month to 31 Oct 2026')
    const spike = describeSignal('UTILIZATION_SPIKE', {
      facility_product: 'WORKING_CAPITAL', threshold_pct: '90', days_above: 35, latest_utilization_pct: '93.15', threshold_days: 30,
    })
    expect(spike).toContain('above 90% for 35 days (latest 93.15%)')
  })

  it('says when the document an alert cites is no longer in force, without its stale day count', () => {
    const alert = (document_type: string, in_force: unknown) =>
      describeSignal('DOC_EXPIRY', { document_type, expiry_date: '2026-12-15', days_left: 18, threshold_days: 30, in_force })
    expect(alert('TRADE_LICENSE', { document_id: 'renewal-id', expiry_date: '2027-07-04' })).toBe(
      'Trade licence of 15 Dec 2026 is no longer in force: the one in force runs to 4 Jul 2027',
    )
    expect(alert('CR_CERTIFICATE', { document_id: null, expiry_date: null })).toBe(
      'CR certificate of 15 Dec 2026 is no longer in force, and none is in force now',
    )
    // No mark: the alert keeps its day count.
    expect(alert('TRADE_LICENSE', null)).toBe('Trade licence expires 15 Dec 2026 (in 18 days)')
  })

  it('names the test period of a covenant breach, and leaves it out on older alerts', () => {
    const m = { facility_product: 'TERM_LOAN', metric: 'DSCR', operator: '>=', threshold: '1.25', actual: '0.9800' }
    // en-GB writes September as "Sep" or "Sept", depending on the ICU version.
    expect(describeSignal('COVENANT_BREACH', { ...m, period: '2026-09-30' })).toMatch(
      /^DSCR 0\.9800 vs covenant >= 1\.25 on Term loan, test of 30 Sept? 2026$/,
    )
    expect(describeSignal('COVENANT_BREACH', m)).toBe('DSCR 0.9800 vs covenant >= 1.25 on Term loan')
  })

  it('describes a stale or undated valuation', () => {
    expect(describeSignal('VALUATION_STALE', { collateral_type: 'REAL_ESTATE', valuation_date: '2025-04-02', age_days: 609, max_months: 12 })).toBe(
      'Real estate last valued 2 Apr 2025 (609 days ago); rule needs one within 12 months',
    )
    expect(describeSignal('VALUATION_STALE', { collateral_type: 'ASSIGNMENT_OF_RECEIVABLES', valuation_date: null, age_days: null, max_months: 12 })).toBe(
      'Assignment of receivables has no valuation date; rule needs one within 12 months',
    )
  })
})
