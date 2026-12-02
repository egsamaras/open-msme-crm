import { useQuery } from '@tanstack/react-query'
import { api, unwrap, type Schemas } from './client'
import type { AgentRunSummary } from './proposals'

export type CovenantSchedule = Schemas['CovenantScheduleOut']
export type CovenantScheduleItem = Schemas['CovenantScheduleItem']
export type CovenantTest = Schemas['CovenantTestOut']

/**
 * A facility's covenant schedule: terms, frequency, recorded tests, next test date, the waiver in
 * force and a waiver request waiting for approval. Keyed under the account, so the proposal
 * dialog's refresh of the account reloads it too.
 */
export function useCovenantSchedule(companyId: string, facilityId: string) {
  return useQuery({
    queryKey: ['accounts', companyId, 'covenants', facilityId],
    queryFn: async () =>
      unwrap(await api.GET('/api/facilities/{facility_id}/covenants', { params: { path: { facility_id: facilityId } } })),
  })
}

/** Ask for a breached covenant test to be waived until a date (starts the proposal drafter). */
export async function proposeCovenantWaiver(testId: string, validUntil: string, note: string): Promise<AgentRunSummary> {
  return unwrap(
    await api.POST('/api/covenant-tests/{test_id}/waiver-proposal', {
      params: { path: { test_id: testId } },
      body: { valid_until: validUntil, note },
    }),
  )
}
