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

export const infoKey = ['info'] as const

/**
 * Settings and the agent kill switch's state, refetched every 30 s so a pause shows everywhere.
 * Public, so the pause reasons come only while signed in (null otherwise).
 */
export function useAppInfo() {
  return useQuery({
    queryKey: infoKey,
    queryFn: async () => unwrap(await api.GET('/api/info')),
    staleTime: 30_000,
    refetchInterval: 30_000,
  })
}

/**
 * Why `agent` can't start right now (the kill switch), or null when it can. Cosmetic: the server
 * refuses the start with 503 anyway.
 */
export function useStartBlocked(agent: string): string | null {
  // `agents?.`: a page must never crash on the banner's data, even from an unexpected answer.
  return useAppInfo().data?.agents?.blocked[agent] ?? null
}

/**
 * Why proposals of `agent` can't be approved right now (it, or every agent, is paused), or null.
 * Rejecting is always allowed. Cosmetic: the server answers an approval with 409 anyway.
 */
export function useApprovalPaused(agent: string): string | null {
  const paused = useAppInfo().data?.agents?.paused ?? []
  const notice = paused.find((p) => p.agent_name === null) ?? paused.find((p) => p.agent_name === agent)
  if (!notice) return null
  const who = notice.agent_name === null ? 'All agents are' : `${notice.title} is`
  const why = notice.reason ? ` (${notice.reason.replace(/[ .]+$/, '')})` : ''
  return `${who} paused${why}, so this can't be approved yet. You can still reject it.`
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
    // /api/info gives the pause reasons only to a signed-in caller, so refetch it for the new session.
    void qc.invalidateQueries({ queryKey: infoKey })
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
      // Kept so the dev flags don't flicker, but refetched: a reset clears every agent pause.
      await qc.invalidateQueries({ queryKey: infoKey })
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
