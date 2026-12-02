/** Who sees screening details (results, list entries). RMs see owner statuses only. Cosmetic: the server enforces it. */
export const SCREENING_DETAIL_ROLES = new Set(['COMPLIANCE', 'CREDIT_OFFICER', 'ADMIN'])

/** Who runs screening and asks for a decision on a match (another compliance officer or admin approves). */
export const SCREENING_RUN_ROLES = new Set(['COMPLIANCE', 'ADMIN'])

export const LIST_LABEL: Record<string, string> = { SANCTIONS: 'Sanctions', PEP: 'PEP' }

export const RESULT_LABEL: Record<string, string> = {
  POSSIBLE_MATCH: 'Possible match',
  CONFIRMED_HIT: 'Confirmed hit',
  FALSE_POSITIVE: 'False positive',
}

export const RESULT_TONE: Record<string, 'warn' | 'bad' | 'good'> = {
  POSSIBLE_MATCH: 'warn',
  CONFIRMED_HIT: 'bad',
  FALSE_POSITIVE: 'good',
}

export const DECISION_LABEL: Record<string, string> = { TRUE_MATCH: 'True match', FALSE_POSITIVE: 'False positive' }

/** Badge tone for an owner's PEP or sanctions status. */
export function statusTone(status: string): 'good' | 'warn' | 'bad' {
  return status === 'HIT' ? 'bad' : status === 'PENDING' ? 'warn' : 'good'
}
