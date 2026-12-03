import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, unwrap, type Schemas } from './client'

export type CollateralOverview = Schemas['CollateralOverview']
export type Collateral = Schemas['CollateralOut']
export type CollateralIn = Schemas['CollateralIn']
export type CollateralPatch = Schemas['CollateralPatch']

const key = (companyId: string) => ['accounts', companyId, 'collateral']

/** The account's security, with coverage and LTV computed by the server. */
export function useCollateral(companyId: string) {
  return useQuery({
    queryKey: key(companyId),
    queryFn: async () =>
      unwrap(await api.GET('/api/accounts/{company_id}/collateral', { params: { path: { company_id: companyId } } })),
  })
}

/** Add an item of security (the account's RM, credit, admin). */
export function useAddCollateral(companyId: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (body: CollateralIn) =>
      unwrap(await api.POST('/api/accounts/{company_id}/collateral', { params: { path: { company_id: companyId } }, body })),
    onSuccess: (data) => qc.setQueryData(key(companyId), data),
  })
}

/** Revalue an item, record its charge or release it. */
export function useUpdateCollateral(companyId: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ id, body }: { id: string; body: CollateralPatch }) =>
      unwrap(await api.PATCH('/api/collateral/{collateral_id}', { params: { path: { collateral_id: id } }, body })),
    onSuccess: (data) => qc.setQueryData(key(companyId), data),
  })
}
