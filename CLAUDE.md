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
`python -m app.db.create` only in development or with `CREATE_DATABASE=true` (elsewhere the
database must already exist), `alembic upgrade head` and, only when `ENVIRONMENT=development`,
`python -m app.db.seed --if-empty`, so a restart keeps changes); the image itself defaults to
`ENVIRONMENT=production` (a released image needs a real `JWT_SECRET` and never seeds), and compose
sets development; ports are bound to 127.0.0.1 because development mode signs anyone in
without a password; nginx proxies `/api` and must keep
`/api/agent-runs/{id}/stream` unbuffered. A demo shape, not a deployment. A new SSE path needs its
own unbuffered location there. A location that serves the SPA must `include` the security headers
(`frontend/nginx-security-headers.conf`: `add_header` in a location drops the inherited ones); the
`/api/` locations must not (FastAPI sets its own CSP), and they overwrite `X-Forwarded-For` with
`$remote_addr` for the sign-in throttle and pass `X-Request-ID $request_id` (nginx's access log
drops query strings and shares that id with the API line; the server block's `error_log` stays at
`emerg` because request errors end with the query string). uvicorn trusts `X-Forwarded-For` only
from `FORWARDED_ALLOW_IPS` (`docker-entrypoint.sh` defaults to 127.0.0.1,::1; compose sets `*`
for the api service, safe only because it publishes no port: never add an api port with it). The
api image defaults to `COOKIE_SECURE=true`; compose sets false for plain HTTP. API docs are at `/api/docs`. `down -v` deletes the shared `pgdata` volume, so it wipes `crm` and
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
uv run python -m app.jobs.renewals          # ask for a task for every review or renewal due (not run by seed/reset)
uv run python -m app.db.reset --yes         # wipe, migrate and seed DATABASE_URL (never production)
uv run python -m app.agents.register_doc    # regenerate docs/AGENT_REGISTER.md (CI: --check)
uv run uvicorn app.main:app --reload --port 8000
uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest
uv run pytest --cov=app --cov-report=      # as CI: measure the whole app once (writes .coverage)
uv run coverage report --include=app/services/financial_math.py --fail-under=100   # CI gate: maths stays at 100%
uv run coverage report --skip-empty         # whole-app table from the same run, as CI's summary (no threshold)
uv run python -m app.evals --provider mock  # eval cases, no DB (no flag = configured LLM_PROVIDER)
```

Frontend (run from `frontend/`):

```bash
npm install
npm run dev                                 # http://localhost:5173, proxies /api to :8000
npm run generate:api                        # exports OpenAPI from the backend code; no server needed
npm run check:api                           # CI: src/api/schema.d.ts matches openapi.json
npm run typecheck && npm run lint && npm run test   # lint = oxlint
npm run e2e                                 # Playwright, own crm_e2e DB and ports 8100/5180
npm run screenshots                         # regenerate docs/screenshots from a fresh DB
```

`npm run screenshots` writes every PNG in `docs/screenshots`; `tests/test_screenshots.py` checks
that the spec, the folder and the README gallery list the same images, each with its own alt text.
A new shot needs all three. Look at each image before committing it.

E2E specs live in `frontend/e2e/`, run one at a time in file order on a shared, freshly reset
database. Find elements by role and accessible name (approval cards are `article`s named
"<action>: <account>"), not by CSS classes; a UI change that breaks a role or name is a real
accessibility regression too. `07-demo-helpers.spec.ts` presses **Reset demo data** (start and end),
so a spec after it (`08-governance.spec.ts`) starts from a fresh seed and may assert exact counts;
anything that needs 01-06's data goes before 07. The banking-depth flows (09-12) also run on
that seed, after 08, and touch different accounts (Marina Cafe, Oasis Clinics, Pearl Bay Foods,
Nakheel Dates, Sadaf Build). A spec that pauses an agent lifts every pause in
`afterEach` (`liftPauses` in `e2e/helpers.ts`). `13-accessibility.spec.ts` runs last and scans the
main pages, tabs and drawers with axe (`e2e/a11y.ts`; it uses Dunes Freight, the Oasis Clinics
deal and Gulf Spice's KYB check (compliance pass), so a new spec leaves those alone). WCAG 2.1
A/AA serious or critical axe findings fail it; fix the component, never disable a rule. Text on white or `slate-50` is `slate-500` or darker (`slate-400` only for `aria-hidden`
icons); a wide table with nothing focusable inside goes in `ScrollArea` (`components/ui.tsx`).

## Rules that are easy to get wrong

- **Logging.** Use `logging.getLogger(__name__)` with `log_event` / `extra={"fields": …}`; ids and
  counts only. Never log document text, prompt or answer text, payloads, trace events, query
  strings, emails typed at sign-in, passwords, tokens or settings values; exception text goes
  through `core.logging.safe_text` / `error_fields` (capped, SQL parameters removed; the engine
  uses `hide_parameters=True`). Request lines come from `RequestContextMiddleware`
  (`X-Request-ID`); middlewares are pure ASGI, never `BaseHTTPMiddleware` (it buffers the SSE
  stream). The cron jobs log their summary and errors the same way; tests read them with `caplog`.
- **Sign-in throttle.** `services/login_throttle.py` counts failed sign-ins only, per email and
  per client address, in memory in one process (`app.state.login_throttle`; each `create_app()`
  gets a fresh one, so tests don't share counts). A lock answers 429 with `Retry-After` before any
  password hashing. Audit `auth.login_failed` (reason and `client_ref`, a keyed hash of the
  client's /24 or /48 network) and `auth.locked`; never log or audit the address, the password,
  or the email typed for an unknown user (the chain cannot forget a row). Unknown emails still
  check a dummy hash, so timing doesn't show which emails exist. One process is the documented shape (ADR 0008).
- **Money:** `Decimal` in Python, `Numeric(18, 2)` / `Numeric(10, 4)` in the database. Never `float`.
  Financial snapshots store raw inputs only; ratios come from `app/services/financial_math.py`.
- **LLMs never compute numbers.** They narrate values produced by deterministic code.
- **Two Postgres drivers.** SQLAlchemy uses `postgresql+asyncpg://`. The LangGraph checkpointer uses
  psycopg 3: `AsyncConnectionPool(conninfo, kwargs={"autocommit": True, "prepare_threshold": 0,
  "row_factory": dict_row})`, `options=-c search_path=langgraph`. `open_checkpointer` (called from the FastAPI lifespan) creates
  the `langgraph` schema first, then `await saver.setup()` creates the tables in it.
- **Alembic only manages the `public` schema.** Keep the `include_name` filter in
  `migrations/env.py`. Never edit an applied migration; add a new one.
- **HITL nodes:** `propose_*` (idempotent upsert of the ApprovalItem) → `await_*` (only `interrupt()`,
  nothing else — it re-runs on resume) → `apply_*`. Resume only via
  `POST /api/approvals/{id}/resolve`.
- **Four-eyes:** for CAM submission, EWS escalation, KYB changes (flag, register update, clearing a
  flag), screening decisions, covenant waivers and watchlist changes, reviewer ≠ initiator, enforced
  on the server (`FOUR_EYES_ROLES` in `app/models/enums.py`).
- **A person's request is a `proposal` run, never a hand-written ApprovalItem.** Routes under
  `app/api/routes/proposals.py` call `services/proposals.start` (hidden account 404, wrong role
  403, stale request or one already live 409, paused 503; audited `proposal.requested`), which
  starts graph `proposal`: deterministic code loads the evidence and sets the outcome, the model
  writes only the rationale (`proposal.rationale`), then an ordinary approval step. The requester is
  the run's initiator, so four-eyes applies. Who may ask is `PROPOSER_ROLES` (an RM only on an
  account they hold). New request types get a `ProposalSpec` in `SPECS`, a payload, an applier and
  `LOCKED_FIELDS` (the request, note and evidence stay locked; reviewers edit the rationale and
  what the action allows).
- **One live run per subject.** `runtime.create_run(subject_key=...)` raises `ProposalInFlight`
  (409) while a run with the same agent and key is `RUNNING` or `AWAITING_APPROVAL` (partial unique
  index). Keys are built only in `services/proposals.subject_key_for`: `kyb_flag:{company_id}`,
  `screening:{result_id}`, `waiver:{facility_id}:{covenant_key}`, `watch:{company_id}:{level}`,
  `watch_exit:{company_id}`, `renewal:{facility_id}:{maturity}`, `review:{company_id}:{date}`.
- **Approve-time checks** live in `app/services/preconditions.py` (`approve_blockers`): the card
  shows `approve_blocker` and the resolve route answers 409 for a stale item; rejecting always
  works; the applier checks again and skips (the `CLEAR_KYB_FLAG` applier re-checks for a
  confirmed screening hit). Watchlist items block when the account's level moved (place and
  remove; also when it moved and came back, `watchlist.level_changed_since`) and,
  unedited, when the review date has passed (approving with an edited date is
  checked by `actions.edit_error` instead: after today and within a year
  (`watchlist.review_date_too_far`), and never a level edited to the account's current one); an
  unedited review date more than a year ahead also blocks; a scan entry blocks once none of its
  reasons is still there, and a scan `WATCH`-to-`REMEDIAL` escalation once a watchlist review was
  recorded since (`watchlist.py`); a `CLEAR_KYB_FLAG` blocks at approve time too while an owner has
  a confirmed hit; an `ESCALATE_EWS` blocks once all the alerts it cites were resolved since (a
  waiver, say), and its applier then skips and applies nothing; a waiver blocks when its test is superseded by a later testable test
  (`covenants.superseded_reason`), another waiver of the covenant is in force, or the covenant is
  no longer in force after a renewal (only the latest testable test can be waived, also checked
  on asking); an `UPDATE_KYB_RECORD` blocks when it removes an owner with a confirmed hit or an
  open match; a renewal or review task blocks once it is no longer due
  (`renewals.no_longer_due`); and any item blocks once its run is not `AWAITING_APPROVAL`
  (`RUN_NOT_WAITING`).
- **Orphaned runs.** A `RUNNING` run untouched for `runtime.STALE_RUN_AFTER` (30 minutes) is
  failed by `runtime.fail_stale_runs`: for its own subject when a proposal starts, and for all at
  startup (`main.fail_orphaned_runs`), every `runtime.SWEEP_EVERY` (5 minutes) while the app runs
  (`runtime.sweep_periodically`) and at the start of each cron job (`runtime.sweep_orphaned_runs`
  in `jobs/ews_scan.py` and `jobs/renewals.py`); a failed run's `PENDING` items are closed as `REJECTED`
  with no reviewer and `runtime.ORPHANED_ITEM_NOTE` (`runtime.close_orphaned_items`). Until then,
  the account page, the review-due list and the scan's watchlist candidates ignore such a run
  (`runtime.not_orphaned`).
- **Screening** (`services/screening.py`, fictional list in `app/data/screening_list.json`, every
  entry `fictional: true`; demo-grade matching with a 15-point penalty for a different
  nationality when the owner's nationality is on record; owners added by a KYB register update
  have none). RMs never see screening runs: `visible_runs` and `can_see_run` hide subject keys
  starting `screening:`, and screening results answer 403 to an RM. The credit gate is one function,
  `screening.gate_blockers` (an owner at or above the UBO threshold `PENDING` or `HIT`), used by
  `DealDetail.blockers`, the `SUBMIT_CAM` approve check and its applier, and booking.
- **Credit decisions are people's forms** (`services/credit.py`, SPEC 9), audited, never an
  ApprovalItem. Booking is the only route to `DISBURSED` (`pipeline.allowed_stages` refuses it by
  hand), and a deal leaves `APPROVAL` for `LOST` by hand only once a decision is recorded.
  The decision is recorded by a credit officer or admin who neither owns nor opened the deal nor
  started its credit memo draft (`credit.decision_blockers`, opener = actor of its first
  `deal.create` audit event, drafters = whoever started a `cam_draft` run on it,
  `credit.memo_drafters`).
  Recording the decision, booking or moving the deal to `LOST` closes the open "Credit decision"
  task (`credit.close_decision_task`, found by the approval item id in `draft_cam`, row-locked
  before the first audit record).
  Booking a renewal deal (`renews_facility_id`) updates that facility in place, and is refused
  when the renewed limit is below the drawn amount, or when the decision leaves out a covenant
  the facility carries that the request does not confirm in `drop_covenants` (a covenant kept on
  another test frequency counts too: booking re-books it from today, so its earlier tests stop
  counting). The memo figures a renewal on a replacement
  basis (only the step from the drawn balance to the new limit is added, `graphs/cam.py`).
  Booked covenants carry `effective_from` and are tested only on full periods from that date.
- **FX only on the Portfolio page.** `app/services/fx.py` is the only FX table (illustrative).
  At runtime only `services/portfolio.py` uses it; everything else keeps each account in its own
  currency. The seed also reads it (`db/seed.py` `FX_PER_USD`) to turn each company's USD turnover
  into its own currency, so changing a rate changes the seeded turnovers and breaks
  `tests/test_seed_stability.py`'s hash.
  Collateral haircuts (`services/collateral.py`) are illustrative too, and exposure means sanctioned
  limits there and on the Portfolio page. LTV uses the whole exposure when any real-estate item
  is tied to no facility.
- **Seed stability.** `tests/test_seed_stability.py` hashes the seed rows that existed before the
  banking-depth plants. A new plant runs after the other rows and draws no numbers from the
  existing random generators (use its own, e.g. `Random('<key>:collateral')`); list new rows in
  `ADDED` and changed fields in `PLANTED` there.
- **Uploaded document text is untrusted data.** Extraction nodes get no write tools.
- **Expiry looks at the document in force:** per type, the verified trade licence or CR
  certificate that expires last (`documents_in_force` in `app/services/ews_rules.py`, mirrored in
  SQL by the Accounts list; the deal checklist and credit memo use it too). The KYB check never
  verifies one on its own when it has no readable expiry date or one more than
  `KYB_MAX_VALIDITY_YEARS` ahead. A verified renewal clears `PENDING_RENEWAL` (never `FLAGGED`)
  once neither type in force is within `EWS_DOC_EXPIRY_DAYS`. Only an approved `CLEAR_KYB_FLAG`
  clears `FLAGGED` (refused while an owner has a confirmed screening hit).
- **No real outbound messages.** Approved emails go to the outbox as `SIMULATED`.
- **Audit events are append-only** (a database trigger blocks UPDATE/DELETE). Write them through
  `app/services/audit.py`, which maintains the hash chain.
- **Account access** goes through `app/services/access.py`: `account_or_404` for one record,
  `visible_accounts` / `visible_runs` in queries. Every new route that exposes account data needs
  one; `tests/test_access.py` fails until each method on a path with an id in it is listed there as
  reviewed (it reads the OpenAPI schema, so it can't see ids in a query or body, or routes hidden
  from the schema). The account's RM may edit all its deals (not the requested amount from `APPROVAL` on:
  `deals.AMOUNT_LOCKED_STAGES`, 409) and work its tasks that have no
  assignee or whose assignee was an RM who no longer has the account (`passes_to_rm`); only the
  assignee or an admin may update any other task, even an inactive assignee's. A task from an
  approved `CREATE_TASK` goes only to someone who can hold the account (`can_hold`); the
  escalation's call task and the KYB follow-up go to the account's RM, credit tasks to the
  reviewer.
- **Resolving a serious alert is credit-only.** `PATCH /api/ews/{id}` lets an RM mark any signal
  Investigating and resolve a LOW or MEDIUM one, but resolving a HIGH or CRITICAL one
  (`watchlist.SERIOUS`) needs `CREDIT_ROLES` (403 for an RM): open serious alerts gate the
  watchlist decisions, so an RM must not clear them alone.
- **RBAC on the server** via `Depends(require_roles(...))`. Frontend role checks are cosmetic only.
- **Mock mode (`LLM_PROVIDER=mock`) runs the real graphs**, checkpointer and interrupts; only the LLM
  call is faked. Tests always use mock mode or test fakes (a scripted `LLMProvider`, a fake
  LangChain model in `tests/test_llm_providers.py`), never a real model. Every LLM task needs a `@mock_handler` in its graph module.
  `MOCK_LLM_LATENCY_MS` (default 0) pauses each mock answer so a demo's live trace visibly streams;
  tests, e2e and screenshots keep 0 (`conftest.py` and `playwright.config.ts` pin it).
- **Real provider config fails early.** `Settings` refuses `anthropic` without `ANTHROPIC_API_KEY`
  and `openai_compatible` without `LLM_BASE_URL` or an explicitly set `LLM_MODEL` (the default
  model name is Anthropic's; `llm_config_problem` in `app/core/config.py`, which reads
  `model_fields_set`, so a `model_copy` for `openai_compatible` must pass `llm_model`);
  the lifespan calls `check_llm_at_boot()` before anything else, so a missing setting or package
  stops the app. No message may hold a setting's value: `Settings` has
  `hide_input_in_errors=True`, `get_settings()` raises `SettingsError` (from `settings_problems`,
  names and messages only, no chained pydantic dump), and the boot check re-raises it as
  `LLMConfigError` `from None`; a client constructor's error goes through `llm.checked_provider`
  (pydantic errors as messages only, unchained), which the eval CLI shares (exit 2). `LLM_RECORD_CASSETTES` is refused when `ENVIRONMENT=production`. `runtime.execute` builds the context (and `get_llm()`) inside its error
  handling: any failure ends the run `FAILED` with an `error` event, never `RUNNING`. Tests that
  break the provider monkeypatch `runtime.get_llm`; never call a real model.
- **Bounded repair** (`ctx.generate`): only `ModelOutputError` and `CitationError` are re-asked,
  `LLM_REPAIR_ATTEMPTS` times (default 1), with the same prompts plus `repair_note` (masked again
  in pseudonymised tasks). The note never quotes model output, only `ModelOutputError.problems`
  (from `llm.schema_problems`: locations and messages, no input values) or the rejected ids.
  Never repair a `GuardError`, a provider error, a cut-off answer (`llm.TRUNCATED` stop
  reasons, which fail at once naming the one limit that applied: the prompt's `max_tokens`,
  `LLM_MAX_TOKENS`, or for `model_context_window_exceeded` (`llm.CONTEXT_FULL`) the context
  window) or a declined one (`llm.DECLINED`: `refusal`, `content_filter`, which fail at once;
  `ChatModelProvider` maps an OpenAI refusal, finish reason `stop` with a `refusal` field or a
  `ModelRefusalError` in `parsing_error`, to `refusal` via `llm.refused`), never drop rejected citations (the `CitationError` keeps them all; the note
  and the trace's `rejected_citations` list the first `REJECTED_CAP`, with a count, and `cited`
  holds only ids the call was given). `llm.raw_text` keeps refusal text and `invalid_tool_calls`
  (their raw argument strings), so traces and evals see what a declined or malformed answer said.
  `ChatModelProvider` turns parse errors raised inside the openai SDK (pydantic ValidationError,
  `LengthFinishReasonError`, `ContentFilterFinishReasonError`, `ModelRefusalError`) and
  LangChain's `OutputParserException` into `ModelOutputError`; token counts it can't know (an
  escaped parse error, or a good answer whose provider sent no usage report) are None
  (`LLMResult` tokens are `int | None`), and the `llm` event then has no token fields
  (`context._put_tokens`), so governance doesn't count it as metered. Anthropic `function_calling` uses `llm.anthropic_tool_runnable`,
  which keeps the answer message (text, usage, stop reason) when no tool was called. One `llm` event per attempt (`attempt`, `attempts_allowed`, `outcome`); guard events
  only for the attempt that counted; anything reading `llm` events for a failure or the records
  used skips `outcome: repaired` (governance counts every attempt as a call, except replayed ones). Tests script
  answers with a fake `LLMProvider` (`Scripted` in `tests/test_llm_repair.py`).
- **Record and replay** (`app/agents/cassettes.py`): `LLM_RECORD_CASSETTES=<dir>` wraps a real
  provider in `RecordingProvider` (one cassette per call, `ModelOutputError` answers included, so
  repair replays; refused when `ENVIRONMENT=production`; a failed write, of any kind, is logged and
  never fails the call or hides its error; cassettes are ASCII JSON and store the call's `ms`,
  which replay reports, what the provider added to the system prompt (`system_suffix`, or
  `system_sent` when it rewrote it) and `constrains_schema`; a cassette without them replays
  the bare prompt); `LLM_PROVIDER=replay` + `LLM_CASSETTE_DIR` (required, checked like the other
  settings) answers from them. The key hashes task, system prompt, schema and user prompt, plus `max_tokens` and the
  attempt number (`structured(..., attempt=)`, passed by `ctx.generate`), so any prompt, schema
  or token-limit change needs a new recording (bump `FORMAT` when the key or layout changes), and
  replay re-validates the stored answer. `ReplayProvider.system_for` (looked up by system-prompt
  and schema hash, the latest recording winning) and `constrains_schema` (True only when every
  cassette in the folder says so) read those fields; the missing-cassette error also names the
  eval CLI's `--record`. Governance (`run_stats`) skips `llm` events from the
  `replay` provider.
  Replay exists for real recordings, which only a person with a key can make; never write a
  cassette by hand or present one as recorded. Tests record through the wrapper around a fake in
  `tmp_path` (`tests/test_llm_cassettes.py`) with a `source` saying so. Cassettes hold synthetic
  data only.
- **Per-call limits.** `build_provider` passes `LLM_TIMEOUT_SECONDS` and `LLM_MAX_RETRIES` to the
  client; a provider whose `params` list `max_tokens` takes each call's limit (prompt front matter
  `max_tokens:`, else `LLM_MAX_TOKENS`) on a `model_copy`. `LLM_STRUCTURED_METHOD` goes to
  `with_structured_output(method=...)` for both providers; Anthropic defaults to `json_schema`
  (`output_config.format`), refuses `json_mode` and gets no temperature (current Claude models
  reject one), `openai_compatible` gets temperature 0, and with `json_mode` the system prompt
  carries the schema (`json_mode_system`; traces and cassette keys use the prompt file's text, and the trace
  also carries `system_suffix`, the schema text actually appended, or `system_sent` when a
  provider rewrote the prompt; eval traces get it through `harness._Watch.system_for` and replays
  from the cassette). The Anthropic `function_calling` runnable sends
  `parallel_tool_calls=False` (`disable_parallel_tool_use`). `LLM_TIMEOUT_SECONDS`
  defaults to 600, the SDKs' non-streaming default, since it covers the whole answer; it is sent
  to openai_compatible as the OpenAI SDK's `Timeout` with the 5-second connect limit
  (`llm._openai_timeout`), and to ChatAnthropic as a float through its public `timeout` field,
  which covers connecting too and keeps the SDK from refusing a non-streamed call above about
  21,333 max_tokens (a check it applies only under its own default timeout); don't pass it an
  SDK `Timeout` or override its private client params.
  `LLM_MAX_TOKENS_FIELD=max_tokens` sends the limit in `extra_body` instead of
  `max_completion_tokens`.
- **Eval harness** (`app/evals/`, guide in `docs/real-models.md`): fixed synthetic cases per LLM
  task (`app/evals/cases/`, bump `CASE_SET_VERSION` on any change; ids from `eid`, fixed dates)
  run through `ctx.generate` with no database. Each graph builds its call with a public
  `*_call(...)` function returning an `LLMCall` (render, schema, facts, allowed sources, shown
  fields) that both its node and `app/evals/tasks.py` use, so evals make exactly the live call;
  keep render functions and deterministic steps (`compute_metrics`, `compute_ratios`) importable.
  A new LLM task needs a builder in `tasks.BUILDERS` and at least two golden cases
  (`tests/test_evals.py` fails otherwise). A real provider needs `--yes` (else exit 2, no call);
  only a summary goes to stdout, prompts and answers to `<out>/traces/` (cleared at the start of
  each run, after every trace is serialised; files are written to a temporary name and renamed,
  lone surrogates as `\uXXXX` escapes, and `scorecard.write` does the same; the scorecard's
  `traces` field names it). `schema_fields_only` and `absent_text` read every JSON object and
  tool call in every attempt's raw answer (`harness.raw_objects`, also on the caught path;
  `absent_text` also searches `harness.unparsed_tool_args`),
  since the validated output can never hold an extra key. An answered attempt (its event has a
  `model`) with no reported token count, and a timeout after sending (`harness._timed_out`,
  counted by `_Watch`), are never summed as 0: `run_case` counts them in `unmetered_calls` (case
  and totals) and the scorecard says the sums are a lower bound; CassetteError, connection,
  connect-timeout, auth and rate-limit errors are not counted. Timeouts the SDK retried by itself
  (`LLM_MAX_RETRIES`) never reach the harness, so the guide says to use `LLM_MAX_RETRIES=0` for an
  exact count. `cli.validate` checks every total
  against the cases and takes its exit code from the cases' `passed`, never `totals.failed`;
  `totals.calls` is the sum of `attempts` ("model call attempts"). Where `provider.constrains_schema` is
  True (Anthropic `json_schema` only) `schema_fields_only` can't fail, so `run_case` moves it to
  `CaseResult.not_applicable` (`harness.SCHEMA_ENFORCED`) and out of the count. The CLI records
  where `--record` says, else (real providers only) where `LLM_RECORD_CASSETTES` says; mock and
  replay clear it. `Totals.caught` counts only caught cases that
  passed (`cli.validate` checks it), and `harness.model_name` shows a path-style model name by
  its last part only (`llm.public_model_name`, POSIX, `~` and Windows paths; `/api/info` uses it
  too and gives `llm_model` only to signed-in users). Golden cases also fail on any guard warning
  (`no_guard_warnings`, default on for golden, off for adversarial), and `allowed_values` limits
  a path to given values (the briefing's products). The scorecard never holds an absolute path
  or credentials: `folder_label`, `hide_paths`, and `redact_url` keeps only scheme, host and
  port. Mock results pass by
  construction and are not evidence of model behaviour; never publish them as results, and never
  invent real-model numbers in the docs. Output goes to `backend/evals-out/` (gitignored), and
  git ignores any `cassettes/` folder (`tests/test_llm_cassettes.py` checks it).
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
  calls (with a data policy, below) (its system prompt is `app/agents/prompts/<task>.md`: front matter `id`, `version`, `purpose`, optional `max_tokens`, which `Prompt.hash` covers when set;
  bump `version` when you change the text; facts go in the user prompt via `prompts.to_json` in its `render`) and `add_approval_step` for anything that changes state. New action types need a payload
  schema and an idempotent applier in `app/agents/actions.py`.
- **New LLM task (or a changed prompt), all of:** (1) the prompt file
  `app/agents/prompts/<graph>.<step>.md` (id = the task name; bump `version` on any text change);
  (2) a `DataPolicy` allowlist registered next to the graph (`minimise.register`), with `people`
  to pseudonymise or a `not_pseudonymised` reason; (3) the task in the card's `llm_tasks`;
  (4) a `@mock_handler(task)` that reads the masked facts and passes `[PERSON_n]` tokens through
  (never real names), so mock mode works with no key and trips no guard; (5) the task in
  `guards.py` (`NARRATIVE_TASKS`, `CLIENT_FACING_FIELDS`, `EXTRACTION_TASKS`) if its output is
  prose, client-facing or extracted; (6) regenerate `docs/AGENT_REGISTER.md`; (7) an `LLMCall` builder
  in the graph, its entry in `app/evals/tasks.py` and two golden eval cases. `tests/test_prompts.py`,
  `tests/test_register.py` and `tests/test_evals.py` fail if (1) to (4), (6) or (7) is missing. The real-provider path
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
  `ews_review` and `proposal`, which starts its watchlist proposals). Approving a paused agent's item is 409 (applying resumes the graph); rejecting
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
  Never hand-write duplicate types. CI checks both generated files: pytest
  `test_frontend_openapi_json_matches_the_backend` (openapi.json against the code, also byte-stable
  across hash seeds) and `npm run check:api` (schema.d.ts against openapi.json). A new route tag
  needs an entry in `main.OPENAPI_TAGS` (a test checks); a route that starts a run or changes
  state gets a short `summary=`. Never put `GIT_SHA` in the FastAPI version.
- **Probes and version.** `/api/health` is liveness and must not touch the database;
  `/api/ready` (database, checkpointer, Alembic head; 503 when one fails) is what the compose
  health checks and the Playwright webServer wait on. A readiness `detail` is a fixed phrase or an
  exception class name, never the message (it can hold the DSN). The version lives only in
  `backend/pyproject.toml` (`core/version.py` reads it; the image copies the file);
  `frontend/package.json` must carry the same one (a test checks). `GIT_SHA` is optional.
- **CI, audits and releases.** CI measures the whole app once (`--cov=app`), gates only
  `financial_math.py` at 100% from that run and writes the whole-app table to the job summary
  (no threshold). The `security` job runs pip-audit on the locked runtime set and
  `npm audit --omit=dev --audit-level=high`; either failing fails the job (dev-tool audits only
  report). No check is required on `main` (no branch protection or ruleset), so a red job does
  not stop a merge on its own; never describe the checks as blocking a merge unless the
  maintainer adds a ruleset. A pip
  advisory with no fix gets `--ignore-vuln <ID>` in `ci.yml` with the reason and a review date;
  an npm one gets a line in `.github/npm-audit-waivers.txt` (GHSA id, review date, reason; read by
  `.github/scripts/npm_audit_gate.py`, which fails on an expired line), and an npm `overrides`
  entry only when a fixed version exists. Never drop the step. CI also runs weekly (schedule) so
  the audits see new advisories. CodeQL (`codeql.yml`) and Dependabot
  (`.github/dependabot.yml`) need no local action. Python stays on 3.12: a move to a new minor
  version is made by hand; digest updates of the base images come from Dependabot.
  Releases: a `vX.Y.Z` tag runs `release.yml` (tag = pyproject version, the tagged commit on
  `main` with every ci.yml job green, checked by `.github/scripts/ci_passed.py`; notes from
  `CHANGELOG.md` via `.github/scripts/changelog_section.py`, images to GHCR, GitHub release).
  Its actions are pinned to commit SHAs with a `# vX.Y.Z` comment; keep them pinned.
  Add user-visible changes under `## [Unreleased]` in `CHANGELOG.md`; to release, the maintainer
  bumps `backend/pyproject.toml` and `frontend/package.json`, then runs `uv lock` (backend),
  `npm install --package-lock-only` and `npm run generate:api` (frontend) so `uv.lock`,
  `package-lock.json` and `openapi.json` carry the same version (see CONTRIBUTING "Releases"),
  and renames that section. A manual run (`workflow_dispatch`) on main is a dry run: the main
  and CI-passed checks, the image push, the GitHub release and the visibility warning run only
  for `github.event_name == 'push'`, and the tag comparison is skipped through `DRY_RUN`. In the
  images and release jobs, any step not on the dry-run list in `tests/test_repo_automation.py`
  must be gated on the push event; the test fails until it is. Never tag, push a
  tag or run the release from an agent. `tests/test_repo_automation.py` guards the workflow permissions and gates.
- Thin route handlers; logic lives in `app/services/` and `app/agents/`.
- Synthetic data only. No real names of banks, customers or people in seed data.

## Banking-depth settings

`SCREENING_MATCH_SCORE`, `CREDIT_REVIEW_INTERVAL_MONTHS`, `RENEWAL_WINDOW_DAYS`,
`CREDIT_REVIEW_WINDOW_DAYS`, `PORTFOLIO_SEGMENT_LIMIT_PCT`, `PORTFOLIO_OBLIGOR_LIMIT_PCT`,
`COLLATERAL_VALUATION_MAX_MONTHS`, `COVENANT_WAIVER_MAX_DAYS`, `WATCHLIST_PERSIST_DAYS`,
`WATCHLIST_REVIEW_DAYS`, `WATCHLIST_REPROPOSE_DAYS` (defaults and meaning in `.env.example` and
SPEC 8).

## Operations settings

`LOG_FORMAT`, `LOG_LEVEL`, `LOGIN_THROTTLE_ENABLED`, `LOGIN_MAX_FAILURES_PER_EMAIL`,
`LOGIN_MAX_FAILURES_PER_IP`, `LOGIN_FAILURE_WINDOW_SECONDS`, `LOGIN_LOCKOUT_SECONDS` and
`GIT_SHA` (defaults and meaning in `.env.example` and SPEC 8.1).

## Working rules

- Plan before multi-file changes; name the files you'll touch.
- Run the full check line for whatever you changed before saying a task is done.
- New setting, script or port → update `.env.example`, this file and the README in the same change.
- Keep diffs focused; don't refactor unrelated code.
- Docs: `docs/architecture.md` draws the middleware order, the approval loop, the proposal graph's
  node names and the audit chain; change a diagram when you change what it shows
  (`tests/test_docs.py` checks the links and anchors). A decision that changes how the system
  works gets a new record in `docs/adr/` (template in its README), never an edit to an accepted
  one. Contributor-facing rules go in `CONTRIBUTING.md`. `SECURITY.md` sends reports to GitHub
  private vulnerability reporting (fallback: a detail-free issue, then a draft advisory); never put
  a personal email address in the repo.
- **Maintainer-only repo settings** (GitHub writes; an agent never makes them, only reminds):
  turn on private vulnerability reporting (Settings, Code security) so `SECURITY.md`'s button
  works; optionally add a ruleset on `main` requiring every `ci.yml` job (`backend`,
  `frontend`, `security`, `e2e`, `docker-demo`) and the CodeQL checks as GitHub names them
  (`Analyze (python)`, `Analyze (javascript-typescript)`, `Analyze (actions)`; the job id
  `analyze` never reports as a check), and only then call them merge-blocking in the docs;
  after the first release, set the `open-msme-crm-api` and `open-msme-crm-web` packages to public
  and check each is linked to the repo (a first GHCR push from `GITHUB_TOKEN` is private).
