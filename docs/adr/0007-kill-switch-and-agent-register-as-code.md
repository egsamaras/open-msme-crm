# 0007. A kill switch and an agent register as code

- Status: Accepted
- SPEC: [4.1 Guardrails, rules 11 and 12](../../SPEC.md#41-guardrails-all-agents), [5 Screens](../../SPEC.md#5-screens) (Agent register)

## Context

A bank has to know which agents it runs, what data each may send to a model and what it may
propose. It also has to be able to stop them quickly. A hand-written document drifts from the
code.

## Decision

Each graph carries a model card in code (`backend/app/agents/cards.py`). The agent register is
generated from the cards into `docs/AGENT_REGISTER.md`, served by the API and shown on the Agent
register page; CI fails if the file is out of date. A graph can't call a task or propose an
action its card leaves out (`runtime.check_card`). The kill switch is data, not a setting: an
admin pauses every agent or one, with a reason, and `runtime.create_run` refuses to start a
paused agent. Each pause and resume is an audit event.

## Consequences

- The register can't drift from what the code does.
- Pausing needs no deploy and no restart, and pending approvals of a paused agent can be
  rejected but not approved.
- A run already under way finishes starting its children, which then stop at their approvals.
- Every agent change means regenerating the register.
