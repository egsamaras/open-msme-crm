# 0005. A person's request is a proposal run

- Status: Accepted
- SPEC: [4.1 Guardrails, rule 1](../../SPEC.md#41-guardrails-all-agents) ("A person's request"), [4.2 graph 5](../../SPEC.md#42-the-five-graphs)

## Context

People also ask for changes: clear a KYB flag, record a screening decision, waive a covenant
test, change the watchlist. If a person could write an `ApprovalItem` directly, those changes
would skip the evidence check, the trace and the approve-time checks that agent proposals get.

## Decision

A person never writes an `ApprovalItem`. Asking for a change starts a run of the `proposal` graph
(`backend/app/agents/graphs/proposal.py`). Code loads the evidence and sets the outcome; the model
writes only the rationale; the change goes through the same propose, await and apply nodes as any
agent action (ADR 0001). The requester started the run, so they are its initiator. For the four-eyes
actions (SPEC 4.1 rule 2), four-eyes stops them approving it; a renewal or review task
(`CREATE_TASK`) stays routine, and the account's RM or an admin approves it, the requester
included. One live request per subject (`subject_key`).

## Consequences

- One path for every change, with one audit trail and one set of governance metrics.
- Scheduled checks (the scan's watchlist proposals, the renewals job) use the same graph, marked
  `SYSTEM`.
- A small change still needs a graph run, and a four-eyes one a second person, which is slower
  than a form.
