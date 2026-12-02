export const AGENT_LABEL: Record<string, string> = {
  demo_followup: 'Follow-up suggester (demo)',
  ews_scan: 'Portfolio scan',
  ews_review: 'Early-warning review',
  briefing: 'Pre-meeting briefing',
  kyb_intake: 'KYB document check',
  cam_draft: 'Credit memo drafter',
  proposal: 'Proposal drafter',
}

export const ACTION_LABEL: Record<string, string> = {
  CREATE_TASK: 'Create a task',
  SEND_EMAIL: 'Send an email (simulated)',
  ESCALATE_EWS: 'Escalate an early-warning alert',
  SUBMIT_CAM: 'Submit a credit memo',
  FLAG_KYB: 'Flag a KYB issue',
  UPDATE_KYB_RECORD: 'Update a KYB record',
  CLEAR_KYB_FLAG: 'Clear a KYB flag',
  RESOLVE_SCREENING_HIT: 'Resolve a screening match',
  REQUEST_COVENANT_WAIVER: 'Waive a covenant test',
  PLACE_ON_WATCHLIST: 'Place on the watchlist',
  REMOVE_FROM_WATCHLIST: 'Take off the watchlist',
}

/** The first seven characters of a SHA-256, as git shows a commit. */
export const shortHash = (hash: string | null | undefined): string | null => (hash ? hash.slice(0, 7) : null)

/** Roles that may start a portfolio scan (the server enforces this). */
export const SCAN_ROLES = new Set(['RM', 'CREDIT_OFFICER', 'ADMIN'])

export const RUN_TONE: Record<string, 'info' | 'warn' | 'good' | 'bad' | 'neutral'> = {
  RUNNING: 'info',
  AWAITING_APPROVAL: 'warn',
  COMPLETED: 'good',
  REJECTED: 'neutral',
  FAILED: 'bad',
}
