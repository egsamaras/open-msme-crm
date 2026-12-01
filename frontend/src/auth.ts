import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, unwrap, type User } from '@/api/client'

export const meKey = ['auth', 'me'] as const
/** Bumped by a demo reset; part of the router's key, so every page remounts with nothing stale. */
export const resetsKey = ['resets'] as const

export function useResetCount() {
  return useQuery({ queryKey: resetsKey, queryFn: () => 0, initialData: 0, staleTime: Infinity }).data
}

/** The signed-in user, or null when signed out. */
export function useMe() {
  return useQuery({
    queryKey: meKey,
    // /session answers 200 with user: null when signed out, so no 401 noise in the console.
    queryFn: async (): Promise<User | null> => unwrap(await api.GET('/api/auth/session')).user ?? null,
    staleTime: 60_000,
  })
}

export function useAppInfo() {
  return useQuery({
    queryKey: ['info'],
    queryFn: async () => unwrap(await api.GET('/api/info')),
    staleTime: Infinity,
  })
}

export function usePersonas(enabled: boolean) {
  return useQuery({
    queryKey: ['auth', 'personas'],
    queryFn: async () => unwrap(await api.GET('/api/auth/personas')),
    enabled,
    staleTime: Infinity,
  })
}

function useSetUser() {
  const qc = useQueryClient()
  return (user: User | null) => {
    // A different user can see different data: drop everything cached, then set the user.
    qc.removeQueries({ predicate: (q) => q.queryKey[0] !== 'info' && q.queryKey[0] !== 'auth' })
    qc.setQueryData(meKey, user)
  }
}

export function useLogin() {
  const setUser = useSetUser()
  return useMutation({
    mutationFn: async (body: { email: string; password: string }) =>
      unwrap(await api.POST('/api/auth/login', { body })),
    onSuccess: setUser,
  })
}

/**
 * Development only: become another seeded persona. `beforeSwitch` runs once the server has switched
 * (so its requests already go as the new persona) but before the pages rebuild for them, e.g. to
 * move the address bar to where the new persona should land.
 */
export function useSwitchPersona(beforeSwitch?: (user: User) => void | Promise<void>) {
  const setUser = useSetUser()
  return useMutation({
    mutationFn: async (userId: string) =>
      unwrap(await api.POST('/api/auth/dev-switch', { body: { user_id: userId } })),
    onSuccess: async (user) => {
      await beforeSwitch?.(user)
      setUser(user)
    },
  })
}

/**
 * Development only: wipe and re-seed the demo. Every cached row is stale, so it is all reset and
 * the pages on screen refetch. `beforeReload` runs first (e.g. to navigate home) so the rebuilt
 * pages start from there.
 */
export function useResetDemo(beforeReload?: () => void | Promise<void>) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async () => unwrap(await api.POST('/api/dev/reset')),
    onSuccess: async (user) => {
      await beforeReload?.()
      qc.setQueryData(meKey, user)
      // Reset, not clear: clearing drops the query objects mounted components observe, so a later
      // persona switch would land in a query nobody watches and the screen would not change.
      const keep = new Set(['info', 'auth', 'resets'])
      await qc.resetQueries({ predicate: (q) => !keep.has(String(q.queryKey[0])) })
      // Remount the pages too, so local state such as the scan panel's run doesn't outlive the data.
      qc.setQueryData<number>(resetsKey, (n) => (n ?? 0) + 1)
    },
  })
}

export function useLogout() {
  const setUser = useSetUser()
  return useMutation({
    mutationFn: async () => {
      await api.POST('/api/auth/logout')
    },
    onSuccess: () => setUser(null),
  })
}
