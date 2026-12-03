import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { infoKey } from '@/auth'
import { ApiError, api, unwrap, type Schemas } from './client'

export type Approval = Schemas['ApprovalOut']
export type AgentRun = Schemas['AgentRunDetail']
export type AgentRunSummary = Schemas['AgentRunSummary']
export type AuditEvent = Schemas['AuditEventOut']
export type TraceEvent = Record<string, unknown> & { type: string; at: string }
export type TourStatus = Schemas['TourStatus']
export type AgentCard = Schemas['AgentCardOut']
export type LlmTask = Schemas['LlmTaskOut']
export type AgentControl = Schemas['AgentControlOut']
export type AgentControlIn = Schemas['AgentControlIn']

export const tourKey = ['dev', 'tour'] as const

/**
 * Development only: how far the README's five-minute tour got. The route answers 404 outside
 * development, so this never retries; it refetches when the window regains focus.
 */
export function useTourStatus(enabled = true) {
  return useQuery({
    queryKey: tourKey,
    queryFn: async () => unwrap(await api.GET('/api/dev/tour')),
    enabled,
    retry: false,
    refetchOnWindowFocus: true,
  })
}

export function useApprovals(state: 'pending' | 'resolved') {
  return useQuery({
    queryKey: ['approvals', state],
    queryFn: async () => unwrap(await api.GET('/api/approvals', { params: { query: { state } } })),
    placeholderData: keepPreviousData,
  })
}

export function useApprovalCount() {
  return useQuery({
    queryKey: ['approvals', 'count'],
    queryFn: async () => unwrap(await api.GET('/api/approvals/count')),
    refetchInterval: 30_000,
  })
}

/** `onResolved` gets the decided item (with its outcome), even if the card has gone by then. */
export function useResolveApproval(id: string, onResolved?: (item: Approval) => void) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (body: Schemas['ResolveIn']) =>
      unwrap(await api.POST('/api/approvals/{approval_id}/resolve', { params: { path: { approval_id: id } }, body })),
    onSuccess: (item) => {
      onResolved?.(item)
      void qc.invalidateQueries({ queryKey: ['approvals'] })
      void qc.invalidateQueries({ queryKey: ['tasks'] })
      void qc.invalidateQueries({ queryKey: ['agent-runs'] })
      void qc.invalidateQueries({ queryKey: tourKey })
      // Approved actions change alerts, deals, owners and documents.
      for (const key of ['ews', 'deals', 'accounts']) void qc.invalidateQueries({ queryKey: [key] })
    },
    onError: (error) => {
      // 409 includes "Agent paused": the agent was paused since /api/info was read, so refresh the
      // banner and the Approve buttons now rather than at the next poll.
      if (error instanceof ApiError && error.status === 409) void qc.invalidateQueries({ queryKey: infoKey })
    },
  })
}

/** How often a run that is still going is re-read when the caller asks to poll it. */
export const RUN_POLL_MS = 1500

export function useAgentRun(id: string | null, opts: { pollWhileRunning?: boolean } = {}) {
  return useQuery({
    queryKey: ['agent-runs', id],
    queryFn: async () => unwrap(await api.GET('/api/agent-runs/{run_id}', { params: { path: { run_id: id! } } })),
    enabled: id !== null,
    refetchInterval: opts.pollWhileRunning ? (q) => (q.state.data?.status === 'RUNNING' ? RUN_POLL_MS : false) : false,
  })
}

export function useStartBriefing(companyId: string) {
  return useMutation({
    mutationFn: async () =>
      unwrap(await api.POST('/api/agents/briefing/{company_id}', { params: { path: { company_id: companyId } } })),
  })
}

export function useStartDemoAgent(companyId: string) {
  return useMutation({
    mutationFn: async () =>
      unwrap(await api.POST('/api/dev/agents/demo-followup/{company_id}', { params: { path: { company_id: companyId } } })),
  })
}

/** Live trace of a run via Server-Sent Events. Stops when the run pauses or finishes. */
export function useRunStream(runId: string | null) {
  const qc = useQueryClient()
  // State is tagged with its run id, so a new run starts empty without resetting state in the effect.
  const [stream, setStream] = useState<{ runId: string; events: TraceEvent[]; status: string | null }>()
  useEffect(() => {
    if (!runId) return
    const source = new EventSource(`/api/agent-runs/${runId}/stream`, { withCredentials: true })
    const update = (fn: (s: { events: TraceEvent[]; status: string | null }) => { events: TraceEvent[]; status: string | null }) =>
      setStream((prev) => ({ runId, ...fn(prev?.runId === runId ? prev : { events: [], status: null }) }))
    source.addEventListener('trace', (e) =>
      update((s) => ({ ...s, events: [...s.events, JSON.parse((e as MessageEvent).data) as TraceEvent] })),
    )
    source.addEventListener('status', (e) => {
      const status = (JSON.parse((e as MessageEvent).data) as { status: string }).status
      update((s) => ({ ...s, status }))
      source.close()
      void qc.invalidateQueries({ queryKey: ['approvals'] })
    })
    source.addEventListener('error', () => {
      update((s) => ({ ...s, status: s.status ?? 'FAILED' }))
      source.close()
    })
    return () => source.close()
  }, [runId, qc])
  const current = stream?.runId === runId ? stream : undefined
  return { events: current?.events ?? [], status: runId ? (current?.status ?? 'RUNNING') : null }
}

export function useAuditEvents() {
  return useInfiniteQuery({
    queryKey: ['audit', 'events'],
    initialPageParam: undefined as number | undefined,
    queryFn: async ({ pageParam }) =>
      unwrap(await api.GET('/api/audit/events', { params: { query: { limit: 50, ...(pageParam ? { before_seq: pageParam } : {}) } } })),
    getNextPageParam: (last) => (last.length === 50 ? last[last.length - 1]!.seq : undefined),
  })
}

export function useAuditVerify() {
  return useQuery({
    queryKey: ['audit', 'verify'],
    queryFn: async () => unwrap(await api.GET('/api/audit/verify')),
  })
}

/** Model cards for every registered agent. Generated from the code, so they change only on deploy. */
export function useAgentRegister() {
  return useQuery({
    queryKey: ['agents', 'register'],
    queryFn: async () => unwrap(await api.GET('/api/agents/register')),
    staleTime: Infinity,
  })
}

export const controlsKey = ['agents', 'controls'] as const

/** The latest pause or resume of every scope ever paused, with who made it. */
export function useAgentControls() {
  return useQuery({
    queryKey: controlsKey,
    queryFn: async () => unwrap(await api.GET('/api/agents/controls')),
  })
}

/** Admin only (the server enforces it): pause or resume one agent, or all with agent_name null. */
export function useSetAgentPaused(action: 'pause' | 'resume') {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (body: AgentControlIn) =>
      unwrap(
        action === 'pause'
          ? await api.POST('/api/agents/controls/pause', { body })
          : await api.POST('/api/agents/controls/resume', { body }),
      ),
    // Settled, not only on success: a conflict (another admin already resumed) means this page's
    // state is stale, so reload it either way. The banner and start buttons read /api/info.
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: controlsKey })
      void qc.invalidateQueries({ queryKey: infoKey })
    },
  })
}

export type GovernanceMetrics = Schemas['GovernanceMetricsOut']
export type FieldEdit = Schemas['FieldEdit']

/** Compliance and admin only (the server enforces it): override and rejection analytics. */
export function useGovernanceMetrics(days: number | null) {
  return useQuery({
    queryKey: ['governance', 'metrics', days],
    queryFn: async () =>
      unwrap(await api.GET('/api/governance/metrics', { params: { query: days ? { days } : {} } })),
    placeholderData: keepPreviousData,
  })
}
