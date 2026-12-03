# 0008. One API process as the documented shape

- Status: Accepted
- SPEC: [8.1 Operations](../../SPEC.md#81-operations), [4.1 Guardrails, rule 1](../../SPEC.md#41-guardrails-all-agents) ("Orphaned runs"), [9 Non-goals](../../SPEC.md#9-non-goals)

## Context

This is a reference implementation and demo. Adding Redis, a task queue or a separate worker
would make it harder to run and to read, for little gain at demo scale.

## Decision

The API runs as one uvicorn process. Agent runs execute in that process through FastAPI
`BackgroundTasks`. The sign-in limits are counted in memory (`backend/app/services/login_throttle.py`).
The orphaned-run sweeper runs in the process every 5 minutes, at start-up and at the start of
each cron job. `GET /api/ready` tells a load balancer or compose when the process can take
traffic.

## Consequences

- Nothing to run beyond Postgres. The demo is one `docker compose` command.
- A restart stops runs that are under way. They stay `RUNNING` until the sweeper marks them
  `FAILED` after 30 minutes, and their pending approvals are closed.
- A restart clears the sign-in counts.
- With N workers or N replicas: each sign-in limit is about N times higher, and each process
  sweeps. To scale out, move the throttle to a shared store (Postgres or Redis) and the agent runs
  to a queue with its own workers. Those changes are out of scope here.
