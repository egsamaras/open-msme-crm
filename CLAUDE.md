# CLAUDE.md — Open MSME CRM

Agentic MSME corporate-banking CRM. FastAPI + LangGraph backend in `backend/`, React + Vite frontend
in `frontend/`, Postgres in Docker. **`SPEC.md` is the source of truth for features and phases** —
read the relevant section before starting work.

## Commands

```bash
docker compose up -d db                     # Postgres 16 on localhost:5432 (+ crm_test database)
docker compose --profile demo up -d --build # whole app on http://localhost:${DEMO_PORT:-8080}
docker compose --profile demo down          # stop the demo, keep its data
docker compose --profile demo logs -f api   # entrypoint and API logs
```

The `demo` profile (`backend/Dockerfile`, `frontend/Dockerfile` + `frontend/nginx.conf`) runs the
API in development mode with the mock LLM against its own `crm_demo` database (the entrypoint runs
`python -m app.db.create`, `alembic upgrade head` and `python -m app.db.seed --if-empty`, so a
restart keeps changes); ports are bound to 127.0.0.1 because development mode signs anyone in
without a password; nginx proxies `/api` and must keep
`/api/agent-runs/{id}/stream` unbuffered. A demo shape, not a deployment. A new SSE path needs its
own unbuffered location there. `down -v` deletes the shared `pgdata` volume, so it wipes `crm` and
`crm_test` too; to start only the demo over, use **Reset demo data** in the app. The
`.dockerignore` files keep `.venv`, `node_modules`, `.env*`, tests and iCloud conflict copies
(`* 2`, `* 2.*`) out of the build context; the frontend keeps `e2e/` because `npm run build`
type-checks it.

Backend tests need that container running: they rebuild `crm_test` from the migrations each run.

Backend (run from `backend/`):

```bash
uv sync
uv run alembic upgrade head
uv run python -m app.db.seed                # idempotent
uv run python -m app.jobs.ews_scan          # early-warning scan, as cron would run it
uv run python -m app.db.reset --yes         # wipe, migrate and seed DATABASE_URL (never production)
uv run uvicorn app.main:app --reload --port 8000
uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest
uv run pytest --cov=app.services.financial_math --cov-fail-under=100   # CI gate: maths stays at 100%
```

Frontend (run from `frontend/`):

```bash
npm install
npm run dev                                 # http://localhost:5173, proxies /api to :8000
npm run generate:api                        # exports OpenAPI from the backend code; no server needed
npm run typecheck && npm run lint && npm run test   # lint = oxlint
npm run e2e                                 # Playwright, own crm_e2e DB and ports 8100/5180
npm run screenshots                         # regenerate docs/screenshots from a fresh DB
```

E2E specs live in `frontend/e2e/`, run one at a time in file order on a shared, freshly reset
database. Find elements by role and accessible name (approval cards are `article`s named
"<action>: <account>"), not by CSS classes; a UI change that breaks a role or name is a real
accessibility regression too. `07-demo-helpers.spec.ts` presses **Reset demo data** (start and end),
so keep it the last numbered spec.

## Rules that are easy to get wrong

- **Money:** `Decimal` in Python, `Numeric(18, 2)` / `Numeric(10, 4)` in the database. Never `float`.
  Financial snapshots store raw inputs only; ratios come from `app/services/financial_math.py`.
- **LLMs never compute numbers.** They narrate values produced by deterministic code.
- **Two Postgres drivers.** SQLAlchemy uses `postgresql+asyncpg://`. The LangGraph checkpointer uses
  psycopg 3: `AsyncConnectionPool(conninfo, kwargs={"autocommit": True, "prepare_threshold": 0,
  "row_factory": dict_row})`, `options=-c search_path=langgraph`, and `await checkpointer.setup()` in
  the FastAPI lifespan.
- **Alembic only manages the `public` schema.** Keep the `include_name` filter in
  `migrations/env.py`. Never edit an applied migration; add a new one.
- **HITL nodes:** `propose_*` (idempotent upsert of the ApprovalItem) → `await_*` (only `interrupt()`,
  nothing else — it re-runs on resume) → `apply_*`. Resume only via
  `POST /api/approvals/{id}/resolve`.
- **Four-eyes:** for CAM submission, EWS escalation and KYB changes, reviewer ≠ initiator, enforced on
  the server.
- **Uploaded document text is untrusted data.** Extraction nodes get no write tools.
- **Expiry looks at the document in force:** per type, the verified trade licence or CR
  certificate that expires last (`documents_in_force` in `app/services/ews_rules.py`, mirrored in
  SQL by the Accounts list; the deal checklist and credit memo use it too). The KYB check never
  verifies one on its own when it has no readable expiry date or one more than
  `KYB_MAX_VALIDITY_YEARS` ahead. A verified renewal clears `PENDING_RENEWAL` (never `FLAGGED`)
  once neither type in force is within `EWS_DOC_EXPIRY_DAYS`.
- **No real outbound messages.** Approved emails go to the outbox as `SIMULATED`.
- **Audit events are append-only** (a database trigger blocks UPDATE/DELETE). Write them through
  `app/services/audit.py`, which maintains the hash chain.
- **Account access** goes through `app/services/access.py`: `account_or_404` for one record,
  `visible_accounts` / `visible_runs` in queries. Every new route that exposes account data needs
  one; `tests/test_access.py` fails until each method on a path with an id in it is listed there as
  reviewed (it reads the OpenAPI schema, so it can't see ids in a query or body, or routes hidden
  from the schema). The account's RM may edit all its deals and work its tasks that have no
  assignee or whose assignee was an RM who no longer has the account (`passes_to_rm`); only the
  assignee or an admin may update any other task, even an inactive assignee's. A task from an
  approved `CREATE_TASK` goes only to someone who can hold the account (`can_hold`); the
  escalation's call task and the KYB follow-up go to the account's RM, credit tasks to the
  reviewer.
- **RBAC on the server** via `Depends(require_roles(...))`. Frontend role checks are cosmetic only.
- **Mock mode (`LLM_PROVIDER=mock`) runs the real graphs**, checkpointer and interrupts; only the LLM
  call is faked. Tests always use mock mode. Every LLM task needs a `@mock_handler` in its graph module.
  `MOCK_LLM_LATENCY_MS` (default 0) pauses each mock answer so a demo's live trace visibly streams;
  tests, e2e and screenshots keep 0 (`conftest.py` and `playwright.config.ts` pin it).
- **Development-only routes** (`/api/auth/personas`, `/api/auth/dev-switch`, `/api/dev/*`) answer 404
  unless `ENVIRONMENT=development`, even to signed-out callers (`/api/dev/*` checks it in a
  router-level dependency, before authentication). The login page's one-click "Sign in as …" buttons and the
  approvals "Review as …" hand-off use `dev-switch` (audited, no password); `suggested_reviewer` is
  only filled in development. `POST /api/dev/reset` truncates every `public` table but
  `alembic_version` (lifting the audit TRUNCATE trigger only inside its own transaction), clears the
  LangGraph threads and re-seeds in-process (409 while any run is still `RUNNING`); `GET /api/dev/tour` reports the README tour's progress.
- **Graphs publish their output under `result`** in state; the runtime saves it to `AgentRun.result`
  whenever a run pauses or ends. Child threads (the EWS reviews) are separate runs with
  `parent_run_id`, executed after the parent finishes, never inside a parent node.
- **Reviewers can't edit locked fields** (`LOCKED_FIELDS` in `app/agents/actions.py`): the target
  and the evidence (ids, ratios, discrepancies) stay as proposed.
- **New agent:** add a module under `app/agents/graphs/`, decorate the builder with `@register_graph`,
  import it in `app/agents/graphs/__init__.py`, use `ctx.generate(..., allowed_sources=...)` for LLM
  calls and `add_approval_step` for anything that changes state. New action types need a payload
  schema and an idempotent applier in `app/agents/actions.py`.
- **Frontend types come from the API.** Change the Pydantic schema, then run `npm run generate:api`.
  Never hand-write duplicate types.
- Thin route handlers; logic lives in `app/services/` and `app/agents/`.
- Synthetic data only. No real names of banks, customers or people in seed data.

## Working rules

- Plan before multi-file changes; name the files you'll touch.
- Run the full check line for whatever you changed before saying a task is done.
- New setting, script or port → update `.env.example`, this file and the README in the same change.
- Keep diffs focused; don't refactor unrelated code.
