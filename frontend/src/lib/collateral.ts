import type { Collateral } from '@/api/collateral'

export const COLLATERAL_LABEL: Record<Collateral['collateral_type'], string> = {
  REAL_ESTATE: 'Real estate',
  CASH_MARGIN: 'Cash margin',
  ASSIGNMENT_OF_RECEIVABLES: 'Assignment of receivables',
  PERSONAL_GUARANTEE: 'Personal guarantee',
  CORPORATE_GUARANTEE: 'Corporate guarantee',
  POST_DATED_CHEQUES: 'Post-dated cheques',
}

/** Types whose value needs a dated valuation (the server's VALUATION_STALE rule checks them). */
export const REVALUED: Collateral['collateral_type'][] = ['REAL_ESTATE', 'ASSIGNMENT_OF_RECEIVABLES']
/**
 * Types the bank perfects by registering a charge (mirrors the server's REGISTRABLE set). Only
 * these show a charge status; an unregistered one is a gap to note.
 */
export const REGISTRABLE: Collateral['collateral_type'][] = ['REAL_ESTATE', 'ASSIGNMENT_OF_RECEIVABLES']
export const GUARANTEES: Collateral['collateral_type'][] = ['PERSONAL_GUARANTEE', 'CORPORATE_GUARANTEE']

/** A server percentage ("112.40") as shown, or "n/a" when the server says it can't be computed. */
export function pctText(value: string | null): string {
  return value === null ? 'n/a' : `${value}%`
}
