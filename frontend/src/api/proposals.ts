import { api, unwrap, type Schemas } from './client'

export type AgentRunSummary = Schemas['AgentRunSummary']
export type OpenProposal = Schemas['OpenProposalOut']

/** Ask for a flagged account's KYB flag to be cleared (starts the proposal drafter). */
export async function proposeClearKybFlag(companyId: string, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/accounts/{company_id}/proposals/clear-kyb-flag', {
      params: { path: { company_id: companyId } },
      body: { note },
    }),
  )
}

export type ScreeningDecision = Schemas['ResolveScreeningHitIn']['decision']

/** Ask for a possible screening match to be recorded as a true match or a false positive. */
export async function proposeScreeningDecision(resultId: string, decision: ScreeningDecision, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/screening-results/{result_id}/proposal', {
      params: { path: { result_id: resultId } },
      body: { decision, note },
    }),
  )
}

export type WatchLevel = Schemas['WatchlistIn']['level']

/** Ask for the account to go on the watchlist (a credit officer other than you approves). */
export async function proposeWatchlist(companyId: string, body: Schemas['WatchlistIn']): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/accounts/{company_id}/proposals/watchlist', {
      params: { path: { company_id: companyId } },
      body,
    }),
  )
}

/** Ask for the account to come off the watchlist. */
export async function proposeWatchlistExit(companyId: string, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/accounts/{company_id}/proposals/watchlist-exit', {
      params: { path: { company_id: companyId } },
      body: { note },
    }),
  )
}
