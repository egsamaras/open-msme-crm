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
uv run python -m app.agents.register_doc    # regenerate docs/AGENT_REGISTER.md (CI: --check)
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
so a spec after it (`08-governance.spec.ts`) starts from a fresh seed and may assert exact counts;
anything that needs 01-06's data goes before 07. A spec that pauses an agent lifts every pause in
`afterEach` (`liftPauses` in `e2e/helpers.ts`).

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
- **New agent:** add a module under `app/agents/graphs/`, decorate the builder with
  `@register_graph(name, card=AgentCard(...))` (`app/agents/cards.py`: title, purpose, owner role,
  its LLM tasks, named `<graph>.<step>`, the actions its approval steps propose, writes made
  without approval, known limitations; `development_only` with a reason for a dev-only graph),
  import it in `app/agents/graphs/__init__.py`, use `ctx.generate(..., allowed_sources=...)` for LLM
  calls (with a data policy, below) (its system prompt is `app/agents/prompts/<task>.md`: front matter `id`, `version`, `purpose`;
  bump `version` when you change the text; facts go in the user prompt via `prompts.to_json` in its `render`) and `add_approval_step` for anything that changes state. New action types need a payload
  schema and an idempotent applier in `app/agents/actions.py`.
- **New LLM task (or a changed prompt), all of:** (1) the prompt file
  `app/agents/prompts/<graph>.<step>.md` (id = the task name; bump `version` on any text change);
  (2) a `DataPolicy` allowlist registered next to the graph (`minimise.register`), with `people`
  to pseudonymise or a `not_pseudonymised` reason; (3) the task in the card's `llm_tasks`;
  (4) a `@mock_handler(task)` that reads the masked facts and passes `[PERSON_n]` tokens through
  (never real names), so mock mode works with no key and trips no guard; (5) the task in
  `guards.py` (`NARRATIVE_TASKS`, `CLIENT_FACING_FIELDS`, `EXTRACTION_TASKS`) if its output is
  prose, client-facing or extracted; (6) regenerate `docs/AGENT_REGISTER.md`. `tests/test_prompts.py`
  and `tests/test_register.py` fail if (1) to (4) or (6) is missing. The real-provider path
  (`ChatModelProvider` in `app/agents/llm.py`) uses the same system prompt and schema; keep it
  correct even though tests run mock.
- **LLM trace content.** Each `llm` trace event keeps the prompt fingerprint (`prompt_hash`,
  `schema_hash`), model parameters, the system and user prompts and the raw answer (each capped at
  `TRACE_TEXT_CAP` characters, full length in `*_chars`) and any error, written in a `finally` so a
  failed call is traced too. Anyone who can open the run (`visible_runs`) sees it; never log it.
- **Output guards** (`app/agents/guards.py`) run inside `ctx.generate` after the citation check;
  register a new narrative, client-facing or extraction task there. `number_grounding` and
  `extraction_grounding` warn (KYB drops the unfound value to unreadable); `client_language`
  (terms in `CLIENT_BANNED_TERMS`) raises `GuardError` and fails the run; it runs only when the
  run will show a client-facing field to a client. Pass `ctx.generate(..., shown_fields=(...))` when a run
  puts only some output fields in front of a person (the EWS review: `ROUTE_FIELDS`); the guards
  then check only those, so warnings never ask about text the approval does not show.
  Warnings show as `ApprovalOut.guard_warnings`, and approving needs `acknowledge_warnings: true`
  (409 otherwise).
  Mock answers must trip no guard (`assert_guards_passed` in the tests); fix the mock text, not
  the rule.
- **Data policy per LLM task** (`app/agents/minimise.py`): register a `DataPolicy` next to the
  graph with the allowlisted field paths (`a.b`, `items[].c`) and either the `people` paths to
  pseudonymise or a `not_pseudonymised` reason; `ctx.generate` refuses a task without one.
  Pass `facts=` and a `render=` function (it gets the filtered, masked facts); never put facts
  into the prompt yourself. Mock handlers get the masked facts, so they must pass tokens through
  (`minimise.first_name` for a greeting) and the restored draft must read as before. Pseudonymised
  tasks add a `pseudonymisation` guard event (blocking when a token can't be restored or the
  restored answer breaks a schema limit). Masking also covers first names (`_FIRST`, leading
  particles included), surnames (`_LAST`), their parts (`_FIRST_k`, `_LAST_k`; each token
  restores to exactly the words it replaced), emails and `+` phone numbers in free text (only in
  pseudonymised tasks), but never a company name; a company named after a person stays whole
  wherever it appears, unless a longer person-name match overlaps it (longest match wins).
- **Agent register** (`app/agents/register.py`): the published card joins the declared
  `AgentCard` with the prompt registry, data policies, guards and `app/services/approvals.py`
  (`roles_for`, `four_eyes_for`); never restate those on the card. `ctx.generate` refuses a task
  the running agent's card leaves out, and `runtime.compiled_graph` refuses a graph whose
  approval steps (read from node metadata set by `add_approval_step`) propose other actions than
  its card. Changing a card, prompt, policy, guard or approval rule changes
  `docs/AGENT_REGISTER.md`: regenerate it (`uv run python -m app.agents.register_doc`); pytest
  and CI fail until you do. `tests/test_register.py` holds the drift tests.
- **Kill switch** (`app/services/agent_controls.py`, table `agent_controls`: scope `*` or a graph
  name, with who, when and why). `runtime.create_run` is the only place a run starts, so it checks
  the pause there and raises `AgentPaused` (503 via the handler in `app/main.py`); never create an
  `AgentRun` any other way. A graph that starts child runs declares them
  (`@register_graph(..., starts=(...))`) so pausing a child blocks the parent too (the scan with
  `ews_review`). Approving a paused agent's item is 409 (applying resumes the graph); rejecting
  always works. Pause and resume are admin-only and audited; `/api/info` reports the state
  (`agents.blocked` per agent) for the banner and start buttons, with the admin's free-text
  reason only for a signed-in caller (`OptionalUser`), since the route is public. A child run its
  parent already checked (`fan_out` after `create_ews_records`) passes `parent_checked=True`. Tests that pause must lift it
  again (`lift_pauses` in `tests/test_agent_controls.py`); a reset clears it.
- **Governance metrics** (`app/services/governance.py`, `GET /api/governance/metrics`, compliance
  and admin): deterministic aggregates over approval items, run traces and `approval.resolved`
  audit events, in a constant number of queries (a test counts them). The reviewer diff
  (`payload_edits`, locked fields skipped, CAM sections by `key`) feeds both the most-edited
  fields and `ApprovalOut.edits`; never re-implement it in TypeScript. A new trace error kind
  belongs in `failure_kind`. `GOVERNANCE_COST_PER_1K_TOKENS` (default unset) is an illustrative
  price only, and the UI must say so.
- **Frontend types come from the API.** Change the Pydantic schema, then run `npm run generate:api`.
  Never hand-write duplicate types.
- Thin route handlers; logic lives in `app/services/` and `app/agents/`.
- Synthetic data only. No real names of banks, customers or people in seed data.

## Working rules

- Plan before multi-file changes; name the files you'll touch.
- Run the full check line for whatever you changed before saying a task is done.
- New setting, script or port → update `.env.example`, this file and the README in the same change.
- Keep diffs focused; don't refactor unrelated code.
