# Architecture

A short map of how the parts fit together. The rules themselves live in [`SPEC.md`](../SPEC.md);
this page links to them rather than repeating them. Why the main choices were made is in the
[decision records](adr/README.md).

The repository has three parts: `backend/` (FastAPI, async SQLAlchemy, LangGraph), `frontend/`
(React, Vite) and one Postgres 16 database. The app's tables live in the `public` schema; the
LangGraph checkpointer's tables live in the `langgraph` schema
([SPEC 3](../SPEC.md#langgraph-tables)).

## 1. The path of a request

In development the browser talks to Vite, which proxies `/api` to uvicorn. In the Docker demo,
nginx serves the built SPA and proxies `/api` (`frontend/nginx.conf`).

```mermaid
flowchart LR
    B["Browser<br/>React SPA"] --> P["Vite dev proxy<br/>or nginx in the demo"]
    P --> SH["SecurityHeadersMiddleware<br/>CSP, nosniff, frame and referrer"]
    SH --> RC["RequestContextMiddleware<br/>X-Request-ID, request log line,<br/>JSON 500 with request_id"]
    RC --> CORS["CORSMiddleware"]
    CORS --> R["Route<br/>require_roles, account_or_404"]
    R --> S["app/services"]
    S --> DB[("Postgres<br/>public schema<br/>SQLAlchemy + asyncpg")]
    R -->|"starts an agent"| CR["runtime.create_run<br/>kill switch, one live run per subject"]
    CR --> BG["BackgroundTasks<br/>runtime.execute"]
    BG --> G["LangGraph graph"]
    G --> CP[("Postgres<br/>langgraph schema<br/>psycopg checkpointer")]
    G -->|"trace events"| AR["AgentRun.trace"]
    AR -->|"SSE"| ST["GET /api/agent-runs/{id}/stream"]
    ST --> B
```

- The middlewares are pure ASGI classes, so the SSE stream is not buffered
  (`backend/app/core/middleware.py`, added in `backend/app/main.py`).
- Who may call a route is checked by `require_roles` (`backend/app/api/deps.py`). Which accounts
  an RM may see is decided in one place, `backend/app/services/access.py`
  ([SPEC 4.1, rule 10](../SPEC.md#41-guardrails-all-agents)).
- Every agent run starts through `runtime.create_run` (`backend/app/agents/runtime.py`), which
  checks the kill switch and the one-live-run rule ([SPEC 4.2](../SPEC.md#42-the-five-graphs),
  "Common to every graph").

## 2. Propose, wait, approve, apply

Any agent step that would change data or prepare a message stops for a person
([SPEC 4.1, rule 1](../SPEC.md#41-guardrails-all-agents)). The three nodes come from
`add_approval_step` in `backend/app/agents/hitl.py`.

```mermaid
sequenceDiagram
    actor P as Person who starts it
    participant API as FastAPI route
    participant RT as runtime
    participant G as LangGraph graph
    participant DB as Postgres
    actor R as Reviewer

    P->>API: start a run
    API->>RT: create_run, then execute in the background
    RT->>G: run the graph
    G->>DB: propose_x upserts the ApprovalItem on its idempotency key
    G-->>RT: await_x calls interrupt()
    RT->>DB: run is AWAITING_APPROVAL, checkpoint saved
    R->>API: POST /api/approvals/{id}/resolve
    Note over API: four-eyes, approve-time checks,<br/>warnings acknowledged
    API->>DB: decision and audit event approval.resolved
    API->>RT: resume(decision, payload)
    RT->>G: Command(resume=...)
    G->>DB: apply_x runs the idempotent applier
    G->>DB: audit event approval.applied
    RT->>DB: run COMPLETED or REJECTED
```

A rejected item skips `apply_x`. A run never resumes any other way than through the resolve route
([ADR 0001](adr/0001-human-approval-through-langgraph-interrupts.md)).

## 3. The proposal graph

When a person asks for a change (clear a KYB flag, a screening decision, a covenant waiver, the
watchlist, a renewal or review task), they start a run of the `proposal` graph
([SPEC 4.2](../SPEC.md#42-the-five-graphs), graph 5; `backend/app/agents/graphs/proposal.py`).

```mermaid
flowchart TD
    S0(["Start"]) --> RQ["record_request"]
    RQ --> GE["gather_evidence<br/>code loads the evidence<br/>and sets the outcome"]
    GE -->|"request refused or stale"| SUM["summarise"]
    GE -->|"evidence loaded"| DR["draft_rationale<br/>model writes the rationale only"]
    DR -->|"one branch per action"| PR["propose_*"]
    PR --> AW["await_*<br/>interrupt"]
    AW -->|"approved or edited"| AP["apply_*"]
    AW -->|"rejected"| SUM
    AP --> SUM
    SUM --> S1(["Done"])
```

`summarise` writes the run's result: skipped (with the reason), applied or rejected. The person who
asks started the run, so they are its initiator. For the four-eyes actions
([SPEC 4.1 rule 2](../SPEC.md#41-guardrails-all-agents)), four-eyes stops them approving their own
request; a renewal or review task (`CREATE_TASK`) stays routine, so the account's RM or an admin
may approve it, the requester included
([ADR 0005](adr/0005-requests-are-proposal-runs.md)).

## 4. The audit chain

Every audit event is chained to the one before it
([SPEC 3](../SPEC.md#3-data-model), AuditEvent; `backend/app/services/audit.py`).

```mermaid
flowchart LR
    E1["event n-1<br/>hash"] --> E2["event n<br/>prev_hash = hash of n-1"]
    E2 --> H["hash = sha256 of<br/>prev_hash + canonical JSON of the event"]
    H --> E3["event n+1<br/>prev_hash = hash of n"]
    L["advisory lock<br/>one writer at a time"] -.-> E2
    T["database trigger<br/>blocks UPDATE, DELETE, TRUNCATE"] -.-> E2
    V["GET /api/audit/verify<br/>recomputes every hash"] -.-> E3
```

The first event's `prev_hash` is 64 zeros. `audit.record` takes a Postgres advisory lock, so two
writers never fork the chain. The trigger is created in the initial migration
([ADR 0003](adr/0003-append-only-hash-chained-audit.md)).

## Operations

- `GET /api/health` says the process is up and touches nothing else. `GET /api/ready` checks the
  database, the checkpointer and the migrations, and answers 503 if one fails. The compose health
  checks and Playwright wait on it ([SPEC 8.1](../SPEC.md#81-operations)).
- Each request gets an `X-Request-ID`. Its log lines, and the events of any agent run it starts,
  carry that id. Logs hold ids and counts only (`backend/app/core/logging.py`).
- The sign-in limits are counted in memory, and the orphaned-run sweeper runs inside the API
  process. One API process is the documented shape
  ([ADR 0008](adr/0008-single-process-operations.md)).
