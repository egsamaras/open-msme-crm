# 0001. Human approval through LangGraph interrupts

- Status: Accepted
- SPEC: [4.1 Guardrails, rule 1](../../SPEC.md#41-guardrails-all-agents)

## Context

Agents draft emails, escalations, KYB changes and credit memos. None of that may change data or
reach a customer until a person has seen it. A paused run has to survive a restart, and a
reviewer may take days.

## Decision

Every step that changes data or prepares a message is three LangGraph nodes, built by
`add_approval_step` (`backend/app/agents/hitl.py`): `propose_*` writes the `ApprovalItem`,
`await_*` holds only `interrupt()`, and `apply_*` runs the action after an approval. The run's
state is kept by the Postgres checkpointer. A run resumes only through
`POST /api/approvals/{id}/resolve`, which records the decision first.

## Consequences

- One shape for every agent, so the approval queue, four-eyes, audit and governance metrics work
  the same everywhere.
- `await_*` re-runs from the top on resume, so it must have no side effects. `propose_*` upserts
  on an idempotency key, and appliers check again before they write.
- A decision can go stale while it waits. Approve-time checks refuse those, which adds code for
  each action.
