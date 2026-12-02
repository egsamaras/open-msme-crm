import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, unwrap, type Schemas } from './client'

export type ScreeningOverview = Schemas['ScreeningOverview']
export type ScreeningResult = Schemas['ScreeningResultOut']

const path = (id: string) => ({ params: { path: { company_id: id } } })

/** Owners' screening and every match against the fictional test list (compliance, credit, admin). */
export function useScreening(companyId: string, enabled: boolean) {
  return useQuery({
    queryKey: ['accounts', companyId, 'screening'],
    queryFn: async () => unwrap(await api.GET('/api/accounts/{company_id}/screening', path(companyId))),
    enabled,
  })
}

/** Screen every owner again (compliance, admin). Refreshes the account, whose owner statuses may change. */
export function useRunScreening(companyId: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async () => unwrap(await api.POST('/api/accounts/{company_id}/screening', path(companyId))),
    onSuccess: (data) => {
      qc.setQueryData(['accounts', companyId, 'screening'], data)
      void qc.invalidateQueries({ queryKey: ['accounts', companyId], exact: true })
    },
  })
}
