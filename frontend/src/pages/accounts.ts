import { useQuery } from '@tanstack/react-query'
import { api, unwrap } from '@/api/client'

export type WatchFilter = 'LISTED' | 'WATCH' | 'REMEDIAL'

export function useAccounts(q: string, watch?: WatchFilter | null) {
  return useQuery({
    queryKey: ['accounts', { q, watch: watch ?? null }],
    queryFn: async () =>
      unwrap(
        await api.GET('/api/accounts', {
          params: { query: { ...(q ? { q } : {}), ...(watch ? { watch } : {}) } },
        }),
      ),
    placeholderData: (prev) => prev,
  })
}
