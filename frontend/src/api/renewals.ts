import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, unwrap, type Schemas } from './client'
import type { AgentRunSummary } from './proposals'

export type ReviewDue = Schemas['ReviewDueOut']

/** Facility renewals and annual credit reviews due soon, on the accounts you can see. */
export function useReviewsDue() {
  return useQuery({
    queryKey: ['renewals'],
    queryFn: async () => unwrap(await api.GET('/api/renewals')),
  })
}

/** Ask for a task to prepare a facility's renewal pack (starts the proposal drafter). */
export async function proposeRenewalTask(facilityId: string, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/facilities/{facility_id}/proposals/renewal-task', {
      params: { path: { facility_id: facilityId } },
      body: { note },
    }),
  )
}

/** Ask for a task to prepare the account's annual credit review. */
export async function proposeReviewTask(companyId: string, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/accounts/{company_id}/proposals/review-task', {
      params: { path: { company_id: companyId } },
      body: { note },
    }),
  )
}

function useRefresh() {
  const qc = useQueryClient()
  return (companyId: string) => {
    void qc.invalidateQueries({ queryKey: ['renewals'] })
    void qc.invalidateQueries({ queryKey: ['accounts', companyId] })
    void qc.invalidateQueries({ queryKey: ['deals'] })
  }
}

/** Open a renewal deal in Qualification for a facility (the account's RM or an admin). */
export function useStartRenewalDeal() {
  const refresh = useRefresh()
  return useMutation({
    mutationFn: async (facilityId: string) =>
      unwrap(await api.POST('/api/facilities/{facility_id}/renewal-deal', { params: { path: { facility_id: facilityId } } })),
    onSuccess: (deal) => refresh(deal.company_id),
  })
}

/** Record the annual credit review done (a credit officer or admin). */
export function useRecordCreditReview() {
  const refresh = useRefresh()
  return useMutation({
    mutationFn: async ({ companyId, note }: { companyId: string; note: string }) =>
      unwrap(
        await api.POST('/api/accounts/{company_id}/credit-review', {
          params: { path: { company_id: companyId } },
          body: { note },
        }),
      ),
    onSuccess: (account) => refresh(account.id),
  })
}

/**
 * Record a watchlist review held (a credit officer or admin): the next review date moves and the
 * plan may be reworded. The level stays; changing it goes through an approval.
 */
export function useRecordWatchlistReview() {
  const refresh = useRefresh()
  return useMutation({
    mutationFn: async ({ companyId, body }: { companyId: string; body: Schemas['WatchlistReviewIn'] }) =>
      unwrap(
        await api.POST('/api/accounts/{company_id}/watchlist-review', {
          params: { path: { company_id: companyId } },
          body,
        }),
      ),
    onSuccess: (account) => refresh(account.id),
  })
}
