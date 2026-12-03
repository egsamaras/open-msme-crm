/** Labels for the covenant schedule and waiver cards. */

export const TEST_STATUS_LABEL: Record<string, string> = {
  PASSED: 'Passed',
  BREACHED: 'Breached',
  WAIVED: 'Waived',
  NOT_TESTABLE: 'Waiting for accounts',
}

export const TEST_STATUS_TONE: Record<string, 'good' | 'bad' | 'warn' | 'neutral'> = {
  PASSED: 'good',
  BREACHED: 'bad',
  WAIVED: 'warn',
  NOT_TESTABLE: 'neutral',
}

export const FREQUENCY_LABEL: Record<string, string> = { QUARTERLY: 'Quarterly', ANNUAL: 'Annual' }

export const METRIC_LABEL: Record<string, string> = {
  DSCR: 'DSCR',
  DEBT_TO_EQUITY: 'Debt to equity',
  DEBT_TO_EBITDA: 'Debt to EBITDA',
  CURRENT_RATIO: 'Current ratio',
}

/** `DSCR >= 1.25` */
export function covenantText(c: { metric: string; operator: string; threshold: string }): string {
  return `${METRIC_LABEL[c.metric] ?? c.metric} ${c.operator} ${c.threshold}`
}


/**
 * A covenant key from the server (`DEBT_TO_EBITDA<=3.5`: metric, operator, threshold) in words,
 * `Debt to EBITDA <= 3.5`. A key that does not parse is shown as it is.
 */
export function covenantKeyText(key: string): string {
  const m = /^([A-Z_]+)(<=|>=|<|>|==|=)(.+)$/.exec(key)
  return m ? covenantText({ metric: m[1]!, operator: m[2]!, threshold: m[3]! }) : key
}
