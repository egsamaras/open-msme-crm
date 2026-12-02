# SPEC — Open MSME CRM

An open-source, agentic CRM for **MSME (micro, small and medium enterprise) corporate banking**, with
human-in-the-loop (HITL) controls on every AI action.

This is a **reference implementation and demo**, not a production banking system. It runs on synthetic
data only. Read section 9 (non-goals) before deploying anything.

---

## 1. Problem and users

MSME relationship managers (RMs) carry 100–300+ business accounts. They lose time to messy financial
documents, KYB renewals, slow credit memo drafting, and late detection of cash-flow stress.

Three roles, enforced on the server:

| Role | Does |
|---|---|
| `RM` | Manages accounts, pipeline, outreach; starts agent runs; approves outreach and task proposals. |
| `CREDIT_OFFICER` | Reviews financial health and credit memos; resolves early-warning alerts. |
| `COMPLIANCE` | Reviews KYB/UBO discrepancies and compliance flags; reads the audit trail. |
| `ADMIN` | Everything, for demos and setup. |

---

## 2. Stack (pinned majors)

Monorepo: `/backend`, `/frontend`, root `docker-compose.yml`.

**Backend** — Python 3.12, FastAPI, Pydantic v2 + `pydantic-settings`, managed with **uv** only.
- PostgreSQL 16 (Docker Compose). Async SQLAlchemy 2.x with `asyncpg`. Alembic migrations.
- LangGraph 1.x with `langgraph-checkpoint-postgres` (`AsyncPostgresSaver`).
- LLM providers behind one interface: `mock` (default), `anthropic`, `openai_compatible`
  (any OpenAI-compatible base URL: vLLM, Ollama, LM Studio, a hosted gateway), and `replay`
  (answers recorded earlier from a real provider, played back with no model call).
- Server-Sent Events via `sse-starlette` for agent progress.
- Auth: JWT in an HTTP-only cookie, argon2 password hashing (`pwdlib`), RBAC as FastAPI dependencies.

**Frontend** — React 19, TypeScript (strict), Vite, React Router, Tailwind CSS v4, shadcn/ui-style
components, lucide-react icons, Recharts, TanStack Query, and a typed client generated from the
backend's `/openapi.json` with `openapi-typescript` + `openapi-fetch`.

**Tests** — pytest + pytest-asyncio + httpx against a real Postgres test database; Vitest; Playwright
for end-to-end flows (Phase 5).

---

## 3. Data model

UUID primary keys everywhere. Timezone-aware UTC timestamps. **Money is `Numeric(18, 2)`, ratios and
rates are `Numeric(10, 4)`, and Python code uses `Decimal` — never `float`.**

Every company carries an ISO 4217 `currency`. Seed data uses GCC currencies (BHD, SAR, AED, KWD, OMR,
QAR); the default is set by `DEFAULT_CURRENCY`.

- **User** — email, full name, `role`, branch, hashed password, active flag.
- **Company** (MSME account) — legal name, trading name, commercial registration (`cr_number`,
  unique), country (ISO 3166 alpha-2), industry (ISIC section), tier (`MICRO`, `SMALL`, `MEDIUM`),
  annual turnover, currency, internal risk rating (1–10), `kyb_status` (`VERIFIED`,
  `PENDING_RENEWAL`, `FLAGGED`), next KYB review date, assigned RM.
- **BeneficialOwner** — company, name, nationality, ownership % (`Numeric(5, 2)`), is-UBO flag
  (computed against `UBO_THRESHOLD_PCT`, default 25), PEP status, sanctions status.
- **Contact** — company, name, title, email, phone, primary flag.
- **Facility** — company, product (`WORKING_CAPITAL`, `TERM_LOAN`, `TRADE_FINANCE_LC`,
  `LETTER_OF_GUARANTEE`, `POS_MERCHANT`, `FX_LINE`, `CASH_MANAGEMENT`, `MURABAHA`, `IJARA`),
  `is_islamic`, sanctioned limit, current utilised amount, profit/interest rate, start and maturity
  dates, covenants (JSONB list of `{metric, operator, threshold}`).
- **FacilityUtilization** — facility, `as_of` date, utilised amount. Weekly history, so time-based
  rules ("above 90% for 30+ days") can be computed.
- **FinancialSnapshot** — company, period end, period type (`MONTHLY`, `ANNUAL`), and **raw inputs
  only**: revenue, EBITDA, net profit, interest expense, principal repayment, total debt, total
  equity, current assets, current liabilities, average bank balance, bounced cheque count.
  **No stored ratios.** DSCR, leverage and current ratio are always computed by
  `financial_math.py` from these inputs.
- **Deal** — company, product, stage (`LEAD`, `QUALIFICATION`, `DOC_COLLECTION`,
  `CREDIT_UNDERWRITING`, `APPROVAL`, `DISBURSED`, `LOST`), requested amount, probability %, expected
  close date, owner RM, assigned credit officer, draft CAM (JSONB, nullable; set when a credit
  officer approves the memo).
- **Document** — company, optional deal, type (`TRADE_LICENSE`, `CR_CERTIFICATE`,
  `FINANCIAL_STATEMENT`, `BANK_STATEMENT`, `TAX_RETURN`, `UBO_DECLARATION`), file name, expiry date,
  verification status (`PENDING`, `VERIFIED`, `REJECTED`), extracted fields (JSONB).
- **Interaction** — company, user, type (`CALL`, `MEETING`, `EMAIL`, `SITE_VISIT`), occurred at,
  summary, notes.
- **Task** — company, optional deal, assignee, title, due date, status (`OPEN`, `DONE`), source
  (`MANUAL`, `AGENT`).
- **EarlyWarningSignal** — company, trigger (`CASHFLOW_DROP`, `UTILIZATION_SPIKE`, `DOC_EXPIRY`,
  `BOUNCED_CHEQUES`, `COVENANT_BREACH`), severity (`LOW`, `MEDIUM`, `HIGH`, `CRITICAL`), status
  (`OPEN`, `INVESTIGATING`, `RESOLVED`), the metric values that fired it (JSONB), AI root-cause
  summary, resolution note, detected at, resolved by/at.
- **AgentRun** — `thread_id` (the LangGraph thread), optional `parent_run_id`, agent name,
  triggered by, company/deal, status (`RUNNING`, `AWAITING_APPROVAL`, `COMPLETED`, `FAILED`,
  `REJECTED`), `trace` (JSONB: ordered node events, tool inputs/outputs, cited record ids (`cited`: only the
  ids the call was given, with `cited_count` for all it cited; ids it was not given in
  `rejected_citations`, capped at 20, with `rejected_citations_count`), latency,
  token usage; for each LLM call the versioned prompt's id, version and SHA-256 (of the system
  text, plus the front matter's `max_tokens` when one is set), the output schema's
  hash, model parameters, the data `manifest` (field paths sent, count withheld), the capped prompts
  and raw answer, and any parse or citation error; one event per attempt, with `attempt`,
  `attempts_allowed` and `outcome`), `result` (JSONB: what the graph produced, such as a briefing or a draft memo, saved
  whenever the run pauses or ends), timestamps.
- **ApprovalItem** — agent run, `thread_id`, `idempotency_key` (**unique**), action type
  (`SEND_EMAIL`, `CREATE_TASK`, `ESCALATE_EWS`, `SUBMIT_CAM`, `FLAG_KYB`, `UPDATE_KYB_RECORD`),
  proposed payload, edited payload, status (`PENDING`, `APPROVED`, `EDITED_AND_APPROVED`,
  `REJECTED`), `initiator_id`, `reviewer_id`, review note, resolved at.
- **OutboxMessage** — approved outbound messages. Status `SIMULATED` only: this project never sends
  real email.
- **AuditEvent** — **append-only**: actor (user or agent), action, entity type/id, payload,
  `prev_hash`, `hash` (SHA-256 over prev hash + canonical JSON of the event). A Postgres trigger
  rejects `UPDATE` and `DELETE` on this table.
- **AgentControl** — the kill switch (4.1, rule 12): `scope` (primary key: `*` for every agent, or a
  graph name), `paused`, reason, `changed_by_id`, `changed_at`. One row per scope ever paused,
  holding its latest change; the history is in the audit trail.

### LangGraph tables

The checkpointer's tables live in a separate Postgres schema, `langgraph`, created by
`checkpointer.setup()`. Alembic's `env.py` only manages the `public` schema (`include_name` /
`include_object` filters), so autogenerate never proposes dropping checkpointer tables.

---

## 4. Agent layer

Four LangGraph workflows, checkpointed with `AsyncPostgresSaver` so a paused run survives restarts.

### 4.1 Guardrails (all agents)

1. **HITL as three nodes.** Any path that changes business state or prepares outbound communication
   uses this shape:
   - `propose_<action>` — upserts the `ApprovalItem` on its `idempotency_key`
     (`{thread_id}:{action}:{target_id}`). No other side effects.
   - `await_<action>` — contains **only** `interrupt(...)`. LangGraph re-runs the interrupted node
     from the top on resume, so nothing with side effects may live in this node.
   - `apply_<action>` — runs only on `APPROVED` / `EDITED_AND_APPROVED`, using the edited payload if
     present.
   Resume happens only through `POST /api/approvals/{id}/resolve`, which calls the graph with
   `Command(resume={"decision": ..., "payload": ...})`.
2. **Four-eyes.** For `SUBMIT_CAM`, `ESCALATE_EWS`, `FLAG_KYB` and `UPDATE_KYB_RECORD`, the reviewer
   must not be the initiator, and must hold the right role (`CREDIT_OFFICER` for credit and EWS,
   `COMPLIANCE` for KYB). The server enforces this, and a test proves it.
3. **Deterministic numbers.** Ratios, utilisation, balance changes, covenant tests and thresholds
   come only from pure, unit-tested functions in `app/services/financial_math.py`. The LLM narrates
   numbers it is given and never computes them. **Enforced in code:** the `number_grounding` guard
   (`app/agents/guards.py`) checks every figure in narrative prose (memo sections, EWS root cause
   and outreach, briefing) against the facts the model was given, allowing for formatting
   (K/M/mn/bn in any case), percent against fraction (a `%` figure for a fraction fact, a bare
   decimal for a percent fact; an amount is never 100 times a fact) and rounding to the precision
   shown; dates, years (in year context, such as "in 2025" or "FY 2026"), list markers and ids are
   not figures, and the year of any ISO date in the facts counts as given (not its month or day). Only the
   currency codes in `CURRENCY_CODES` (BHD, BD, SAR and the like, with or without a space) are
   read as part of an amount. Where a run proposes only some of an output's fields (the EWS
   review's route), only those fields are checked, so a warning never concerns text the
   approval doesn't show. A miss is a warning on the approval card (`guard_warnings`), and approving or editing
   and approving such an item needs `acknowledge_warnings: true` (else 409); rejecting never does.
   The acknowledgement is recorded in the approval's audit event.
4. **Structured, cited output.** Every LLM step returns a Pydantic model with
   `source_record_ids: list[UUID]`. Unknown ids are rejected before anything is saved. **Enforced
   in code:** `ctx.generate` rejects unknown ids, then runs the output guards, each traced as a
   `guard` event (`guard`, `task`, `passed`, `blocking`, `findings: [{field, span, reason}]`).
   Client-facing text (the outreach email's subject and body, on a run that will propose the
   email) must not use internal wording (`CLIENT_BANNED_TERMS`: early warning, EWS, watchlist, risk
   grades and ratings, severity labels, alert and threshold codes and the like): the
   `client_language` guard blocks it, so the run fails and no person is shown the draft. Dates and
   the company, contact and RM names from the facts are taken out before matching (a company name
   also without its legal suffix, such as W.L.L. or LLC), so a name such as "GULF HIGH-TECH
   TRADING" never blocks its own email.
5. **Untrusted documents.** Text extracted from uploaded files is data, not instructions. The
   extraction node has no tools that write. Extracted values pass schema validation and range checks
   before reconciliation. The `extraction_grounding` guard drops any extracted value that isn't in
   the document text (after normalising case, spacing, date formats such as `01-Mar-2027` or
   `1 Mar 27`, amount suffixes and percent formats, but never a value 100 times off; one unfound
   owner drops the whole ownership list): the field becomes unreadable, which is a discrepancy, so the
   document goes to compliance instead of being verified, with a guard warning.
6. **No real outbound actions.** Approved emails go to `OutboxMessage` with status `SIMULATED`.
7. **Audit everything.** Every node transition, tool call and LLM call (failed ones included) is
   appended to `AgentRun.trace`. System prompts are versioned files in `app/agents/prompts/`, and
   the approvals API names the model and prompt version behind each item (`model_fingerprint`). Every
   approval decision and state change writes an `AuditEvent`.
8. **Mock mode is the real system.** With `LLM_PROVIDER=mock` (default), the real graphs,
   checkpointer, tools and interrupt/resume run end to end. Only the LLM call returns deterministic
   output. Tests and CI use mock mode or test fakes, never a real model. A real provider is built once when the app starts: a missing
   setting (`ANTHROPIC_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL`; a blank `LLM_MODEL` for either real
   provider, and an unset one for `openai_compatible`, since only `anthropic` falls back to
   `claude-sonnet-5-5`) or package stops it with a message naming what to set, and any error building the provider during a run ends that run `FAILED`
   with an `error` trace event, never stuck `RUNNING`. `GET /api/info` reports `llm_model` (null
   in mock and replay mode and to a signed-out caller; a model named by a local path is cut to
   its last part); the header badge reads "AI: mock mode", "AI: replay" (replay calls
   no model) or "AI: <provider> · <model>".
   **Record and replay** (`app/agents/cassettes.py`): with `LLM_RECORD_CASSETTES=<dir>` (refused
   when `ENVIRONMENT=production`) a real provider's answers are also written as cassettes, one
   JSON file per call keyed by the SHA-256 of the task, the system prompt's hash, the schema hash,
   the user prompt, the call's `max_tokens` and its attempt number; a cassette keeps
   those hashes (never the user prompt), the model, the parsed answer, the raw text, the stop
   reason, the tokens, the call's time, what the provider added to the system prompt (the schema
   under `json_mode`; the whole system prompt only if a provider rewrote it instead), whether its
   method enforced the schema (`constrains_schema`), when it was recorded and a `source` saying
   how it was made. An answer that
   failed the schema is recorded too (its error and raw text), so a repair replays: each attempt
   has its own key, even when two attempts send the same prompt. A cassette that can't be written
   is logged as a warning and skipped, never failing the call or hiding its error. `LLM_PROVIDER=replay` with `LLM_CASSETTE_DIR`
   (required, checked at boot) answers from them as `replay:<recorded model>`, validates each
   stored answer against today's schema (a schema change is a clear error) and names the task and
   key of a missing cassette and how to record it. Any change to the prompt or the token limit (`LLM_MAX_TOKENS` or the prompt's `max_tokens`)
   changes the key; the model is not in it, so one folder holds one model's recording. A
   prompt that includes today's date needs a new recording each day; the eval harness uses fixed
   facts. Cassettes hold the model's answers about the facts it was given, so they must only ever
   hold synthetic data (pseudonymised tasks carry tokens, not names). The repository ships no real
   recordings; tests write cassettes through the recorder around a scripted fake.
   **Bounded repair:** an answer that fails the output schema (`ModelOutputError`) or cites ids it
   was not given (`CitationError`) is asked for again, up to `LLM_REPAIR_ATTEMPTS` more times
   (default 1, at most 3, 0 off), with the same system prompt and the same minimised,
   pseudonymised user prompt plus a short note: the schema check's field locations and messages
   (`ModelOutputError.problems`, without input values or any quote of the model's answer, masked
   again) or the rejected ids, and to answer using only the records given. Nothing else is
   repaired (a blocking guard, a provider error, an answer cut off at its token limit, stop reason
   `max_tokens`/`length`, which fails at once naming the one limit that applied: the prompt's
   `max_tokens` when its front matter sets one, else `LLM_MAX_TOKENS`; an answer cut off by the
   context window, stop reason `model_context_window_exceeded`, which fails at once saying a
   higher limit won't help; an answer the model refused or the provider filtered, stop reason
   `refusal`/`content_filter`, which fails at once, an OpenAI-compatible refusal sent with
   finish reason `stop` and a `refusal` field counting as `refusal`), and a bad last attempt fails the run with its error; rejected
   citations are never dropped. Each attempt is its own `llm` trace event (`attempt`,
   `attempts_allowed`, `outcome`: `ok`, `repaired` when a retry follows, `failed`); guard events
   belong only to the attempt whose answer counted. The real clients get `LLM_TIMEOUT_SECONDS` (for
   `openai_compatible` as the SDK's timeout, keeping its 5-second connect limit, or less when the
   setting is shorter; for `anthropic` as one float that covers connecting too) and
   `LLM_MAX_RETRIES`; each call gets `max_tokens` from the prompt file's front matter or else
   `LLM_MAX_TOKENS`, recorded in the event's `params`.
   **Eval harness** (`app/evals/`, `uv run python -m app.evals`, guide in `docs/real-models.md`):
   versioned synthetic cases for every LLM task (at least two golden cases each, and an
   adversarial KYB corpus of prompt-injection documents) run through the same `ctx.generate`
   call the graph makes (each graph exposes it as an `LLMCall`), with an in-memory tracer and no
   database. Each case is scored on whether it ran (and why not), schema, citations, guards,
   expectations, repairs, latency and tokens, into `scorecard.json` (validated against a pydantic
   model) and `scorecard.md`, stamped with provider, model, every prompt's id, version and hash,
   the case-set version and the git commit (the base URL only as scheme, host and port, and
   folders never as absolute paths). `--provider` overrides `LLM_PROVIDER` (without it,
   the configured provider runs; the mock smoke check is `--provider mock`); a real
   provider needs `--yes`, or the harness prints how many calls it would make and exits 2;
   `--record` and `--cassettes` record and replay (without `--record`, a real provider records
   where `LLM_RECORD_CASSETTES` says). `schema_fields_only` and `absent_text` read every JSON
   object and tool call in each raw answer (a tool call whose arguments were not valid JSON
   is searched as text); token sums leave out attempts that were answered, or timed out after
   sending, with no count reported, which the scorecard counts as `unmetered_calls` (the sums are
   then a lower bound; provider errors raised before an answer are not counted, and timeouts the
   client retried by itself are never seen, so an exact count needs `LLM_MAX_RETRIES=0`); `--validate`
   checks every total against the cases; where the provider's method enforces the schema
   (Anthropic `json_schema`) `schema_fields_only` can't fail and is listed as not applicable
   instead of counted. Mock results pass by construction and are not
   evidence of model behaviour, and the scorecard says so; CI runs the mock suite and validates
   its scorecard as a smoke check.
9. **Data residency.** Seed data is synthetic. The README warns against sending real customer data to
   an external model and documents `openai_compatible` for self-hosted models
   (`docs/real-models.md`).
   **Data minimisation, enforced in code:** each LLM task declares a `DataPolicy`
   (`app/agents/minimise.py`, registered next to its graph): the field paths of the facts that may
   reach the model (dotted, `[]` for list items; a path takes everything under it). `ctx.generate`
   cuts the facts to that allowlist before the prompt is rendered, so a field added later stays
   out until someone allows it; the EWS outreach never sends the contact's email (the
   `to_address` comes from graph state). The `llm` trace event carries a `manifest`: the field
   paths sent (never their values), how many were withheld, whether the call was pseudonymised and
   how many people it masked. **Pseudonymisation:** for the EWS root cause and outreach, the credit
   memo and the briefing, person names (contacts, beneficial owners, the RM; the briefing also
   masks them inside interaction summaries and root-cause notes) become stable tokens such as
   `[PERSON_1]` in everything the model sees, while company names, amounts and record ids stay.
   Masking is case-insensitive, on whole words and tolerant of extra spaces; a first name on its
   own becomes `[PERSON_1_FIRST]` (leading particles belong to it, "Abu Bakr"; a name such as
   "Al Mansoori" has none), the surname `[PERSON_1_LAST]`, and each part of either of three or
   more letters that is not a particle such as "Al" or "bin" its own numbered token
   (`[PERSON_1_LAST_2]`), so every token restores to exactly the words it replaced ("Khalid
   Al-Mansoori", the patronymic dropped, comes back as written). `[PERSON_1_FIRST]` for a name
   with no first name restores to the whole name, never to a particle. A company name is never
   masked, in its own field or in free text, even when it contains a person's name (it is sent as
   it is anyway), unless a longer match of a person's name overlaps it: "Khalid Al Mansoori" is
   masked whole even when the company trades as "Al Mansoori". Email addresses and international (`+`) phone numbers in those free-text fields are
   replaced with `[email removed]` and `[phone removed]`; a local-format phone number is not
   recognised. Text a model wrote earlier (a stored root cause) is masked again, with the same
   mapping, before it is sent in a later prompt. The trace's prompt and raw answer are what the
   model saw and wrote. The parsed answer gets the real names back before the citation check, the
   output guards (which run on the restored text against the real facts), graph state or any
   approval. A token that can't be restored, mangled or invented, fails the call: a blocking
   `pseudonymisation` guard event, so no token reaches a person; so does an answer that no longer
   fits its schema once the (longer) real names are back. Masking runs inside the traced call, so
   a failure there is traced too. KYB extraction is exempt (the document is the data
   to extract) and says so in its policy; it still sends only the document's id, type and text.
10. **Account access.** RMs see only the accounts assigned to them. Credit officers, compliance and
    admins see the whole bank.
    - **Every route.** The rule covers accounts, deals, tasks, documents, alerts, approvals and
      agent runs. A record the user may not see answers 404, like a missing one, so its existence
      doesn't leak.
    - **Scans.** An RM's scan covers only their accounts; cron, credit-officer and admin scans
      cover the bank. A scan run has no account, so it stays with whoever started it, as a record
      of what they could see then.
    - **Work follows the account.** When an account changes hands, its new RM takes over the
      previous RM's open work. The account's RM can edit all its deals, whoever is recorded as
      their owner. They can also update, and see in their task list, its tasks with no assignee,
      or whose assignee was an RM who no longer has the account. A task held by a credit officer,
      compliance officer or admin stays theirs, even if they are deactivated: only they or an
      admin can update it.
    - **Agent tasks.** A task from an approved `CREATE_TASK` goes to the first of these who is
      active and can see the account: the proposed assignee, the account's RM, the person who
      started the run. If none is, it has no assignee. A reviewer may give it to any active user
      who can see the account. The escalation's call task and the KYB follow-up go to the
      account's RM, and credit tasks to the reviewer.
    - **Accounts list.** It is ordered by role: credit by alerts then risk, compliance by KYB
      status then next expiry. Next expiry looks at the trade licence and the CR certificate. For
      each, it takes the latest expiry date on a verified document; the list shows the earlier of
      the two. A verified renewal moves it; pending or rejected uploads and other documents don't
      count. The briefing's expiry gaps, the `DOC_EXPIRY` early-warning rule (4.2) and the deal
      checklist (5) look at the same documents.
    - **In code.** Who may see an account is decided in `app/services/access.py`.
11. **Agent register.** Every registered graph carries a model card
    (`@register_graph(name, card=AgentCard(...))`, `app/agents/cards.py`) declaring its title,
    purpose, owner role, LLM tasks, the actions it may propose, the writes it makes without
    approval and its known limitations; a development-only graph (`demo_followup`) says so and why.
    The published card (`app/agents/register.py`) adds what the code says rather than restating
    it: per task, the prompt's id, version and SHA-256, the data categories its data policy lets
    reach the model, pseudonymisation (or the reason there is none), the guards that run and
    whether each blocks or warns, and whether mock mode has an answer; per action, the roles that
    may approve it and whether four-eyes applies (`app/services/approvals.py`); and the providers
    (`LLM_PROVIDER` values). **Enforced in code:** `ctx.generate` refuses a task that is not on the
    running agent's card, and the runtime refuses to compile a graph whose approval steps propose
    other actions than its card (`add_approval_step` records each step's action in its node
    metadata). `GET /api/agents/register` serves the cards to any signed-in user (they hold no
    customer data); `docs/AGENT_REGISTER.md` is generated from the same data
    (`uv run python -m app.agents.register_doc`), and CI and a test fail when it is out of date.
12. **Kill switch.** An admin can pause every agent or one graph, with a reason (required), from
    the Agent register page or `POST /api/agents/controls/pause` and `/resume`; the
    `agent_controls` table keeps the latest state per scope (`*` or a graph name) with who and
    when, and each pause and resume writes an `AuditEvent` (`agent.paused`, `agent.resumed`) on
    the hash chain. **Enforced in code:** `runtime.create_run`, the single place a run starts,
    refuses a paused agent (or any, under the global pause) with `AgentPaused`, which every start
    route answers with 503 and its reason; the cron scan prints the reason to stderr and exits
    with status 1, as it does when a started scan ends FAILED. A graph that starts child runs is
    blocked while any of them is paused, so the portfolio scan does not start while the
    early-warning review is paused, and it never half-runs: a pause that lands after a scan
    started but before its first write (`create_ews_records`, which checks again) fails it before
    any signal is written; once that check has passed, the scan is a run under way, so it writes
    its signals and starts a review for every company it flagged (`fan_out` creates those child
    runs with `parent_checked`, without a second check). Pending approvals: rejecting is always
    allowed; approving or editing and approving an item whose agent is paused answers 409 ("Agent
    paused"), since applying it resumes the graph. A pause does not kill a run already under way:
    it goes on to its next approval or its end (EWS reviews a scan started before the pause still
    run, and stop at their approvals). `GET /api/info` reports the pauses with no staff names and,
    per agent, why it can't start; it is public (the sign-in page reads it), so the admin's
    free-text reason is included only for a signed-in caller (a valid session cookie), and others
    get each pause's scope, title and time and a reason-free "is paused" line per agent. `GET
    /api/agents/controls` lists the latest change per scope with who made it, for any signed-in
    user. A first pause of a scope by two admins at once both succeed (an upsert, then a row
    lock). Seeding leaves agents running, and a reset clears every pause.
13. **Override and rejection analytics.** `GET /api/governance/metrics` (compliance and admin;
    optional `days` window, else all time) reports what people did with the agents' proposals,
    computed deterministically in `app/services/governance.py` (no LLM) with a fixed number of
    queries: per agent, per action type and in total, proposals approved as drafted, edited and
    approved, rejected and pending, with rates over decided items (override = edited + rejected)
    and the median and nearest-rank 90th percentile time from proposal to decision; the most
    edited payload fields (a field-level diff of `proposed_payload` against `edited_payload`, CAM
    sections matched by `key` as `sections[<key>].body`, other lists by position, folded to `[]`;
    `LOCKED_FIELDS` never appear since they can't change); runs by status and why failed runs
    failed, from their trace (citation error, blocking guard, pseudonymisation failure, other);
    guard warnings raised, and decisions that acknowledged them (from the `approval.resolved`
    audit events); LLM calls (every attempt, a repair included, is a call; a replayed call,
    provider `replay`, adds no call, tokens, time or cost), tokens and latency per
    agent from the `llm` trace events, with an
    optional cost at `GOVERNANCE_COST_PER_1K_TOKENS`, labelled illustrative, never a real price.
    Approvals fall in the window by when they were proposed, runs by when they started. The same
    diff is served on each decided card as `ApprovalOut.edits` (`[{path, before, after}]`).

### 4.2 The four graphs

**Graph 1 — Pre-meeting briefing and next-best-product** (read-only, no interrupt)
`POST /api/agents/briefing/{company_id}` starts it (any role); progress streams from
`GET /api/agent-runs/{id}/stream` (SSE), like every agent run.
`fetch_account_context` → `compute_health_metrics` (deterministic) → `synthesize_briefing`.
Output: account health, talking points, open document/compliance gaps, and up to 2 product ideas.
Gaps are required documents missing, documents pending or rejected, and the trade licence or CR
certificate in force (4.1) expiring within 60 days or expired, which also makes health at least
`WATCH`. A verified renewal clears the old document's expiry gap; a pending or rejected upload
doesn't, and never shows as expiring itself. Other document types never make an expiry gap.
Health (`GOOD` / `WATCH` / `CONCERN`) and the product candidates come from rules on computed
metrics: working capital above 85% for 8+ weeks → limit review or term-out; an LC line and no FX
line → FX line; average balance swinging 15%+ peak to trough over six months → Murabaha working
capital; no cash management → cash management. The LLM writes the pitches and may only pitch a
candidate; anything else is dropped and the drop is traced. (The seed has no FX volume data, so the
FX rule uses LC usage as its proxy.)

**Graph 2 — KYB and document intake**
`POST /api/documents/upload` (multipart: account, document type, file) stores the document as
`PENDING` and starts it; `POST /api/documents/{id}/check` re-runs it on a document already on file.
RMs and compliance may start it.
`parse_document` → `extract_fields` (LLM, no write tools) → `validate_fields` (ranges, ownership
total ≤ 100%, duplicates, plausible dates) → `reconcile_against_db` (CR number; licence/CR expiry;
owners against the register, including UBO-threshold crossings; revenue/EBITDA within 10% of the
annualised monthly snapshots) → then:
- no discrepancies → `mark_verified` (the only writes without a person: status and extracted
  fields, and clearing `PENDING_RENEWAL`, below);
- ownership differences only → `propose_kyb_update` → `await_kyb_update` → `apply_kyb_update`
  (`UPDATE_KYB_RECORD`: the register takes the declared percentages);
- anything else → `propose_kyb_flag` → `await_kyb_flag` → `apply_kyb_flag` (`FLAG_KYB`: account
  flagged, document rejected, RM task).
Both approvals are four-eyes (compliance). For the trade licence and the CR certificate, an expiry
date in the past (`expired`), no readable expiry date (`missing_expiry`) and an expiry more than
`KYB_MAX_VALIDITY_YEARS` (default 5) years from today (`implausible_expiry`) are discrepancies, so
the document goes to compliance as a `FLAG_KYB` instead of being verified. A value the
`extraction_grounding` guard (4.1, rule 5) dropped because the document text doesn't contain it is
an `unreadable` discrepancy (it replaces `missing_expiry` for an expiry date), so that document
goes to compliance too. Uploads accept `.txt`,
`.json` and `.pdf` (text via `pypdf`), up to 1 MB.
When `mark_verified` verifies a trade licence or CR certificate on an account whose `kyb_status`
is `PENDING_RENEWAL`, and both types now have a document in force (4.1) that expires more than
`EWS_DOC_EXPIRY_DAYS` (default 30) days from today, the status goes back to `VERIFIED`, with a
`company.kyb_status` audit event naming the document and the old and new status. `FLAGGED` is never
cleared this way (the demo has no action that clears a flag).

**Graph 3 — Early-warning portfolio scan**
`POST /api/agents/ews-scan` (button) and a CLI entry point for cron
(`uv run python -m app.jobs.ews_scan`). The CLI prints a summary that counts as waiting only the
child reviews in `AWAITING_APPROVAL`, lists each `FAILED` child review with its error on stderr,
and exits with status 1 when the scan was not started (a pause), ended `FAILED`, or any child
review failed; otherwise 0.
Parent graph: `scan_portfolio` (deterministic rules) → `create_ews_records` (idempotent: an
unresolved signal with the same trigger and source records is refreshed, not duplicated) →
`fan_out`, which creates **one child run per company with new signals**. Children run as their own
threads after the parent finishes. A refreshed signal that is `HIGH` or `CRITICAL`, still `OPEN`,
and appears in no `ESCALATE_EWS` approval's `signal_ids` (whatever that approval's decision) is
flagged for a review too, in the same child run as the company's new signals, so it reaches a credit
officer once. That covers one a refresh raised from below `HIGH` (say a licence going from 18 days
left to 7), and also one whose earlier review failed or never ran. One that is `INVESTIGATING` is
already with credit, and a signal is never escalated twice. The result's `new_signals` still
counts only new signals; `raised_to_high` counts the refreshed ones flagged this way,
and each review lists its `raised_signal_ids`. Each child: `load_signals` → `analyse_root_cause`
(writes the AI root-cause summary to the signals) → `draft_outreach` → **one approval per
company**, chosen by severity:
- any `HIGH` or `CRITICAL` signal → `ESCALATE_EWS` (four-eyes, credit officer): signals move to
  `INVESTIGATING`, the reviewing officer gets a credit-review task and the RM a call task;
- otherwise → a simulated email to the primary contact (`SEND_EMAIL`), or a call task
  (`CREATE_TASK`) if there's no contact email. The model never sees the contact's email address:
  `to_address` comes from graph state. A draft whose subject or body uses internal risk wording
  fails the `client_language` guard (4.1, rule 4), so that review run fails with no approval.
  The guard runs only on this branch: an escalation or a call task never sends the email, so its
  wording can't fail those runs. Likewise `number_grounding` checks only the fields the chosen
  approval uses (`ROUTE_FIELDS`: escalation summary and call title, the email, or the call title).
While the early-warning review is paused (4.1, rule 12) the scan doesn't start, and a pause that
lands mid-scan fails it at `create_ews_records`, before it writes a signal.
Rules (all thresholds in settings):
- average bank balance down more than 25% across the last two months (latest monthly snapshot
  against the one two months earlier) → `CASHFLOW_DROP` (`CRITICAL` at 40%+, else `HIGH`)
- working capital utilisation above 90% on every weekly point for the last 30+ days →
  `UTILIZATION_SPIKE` (`HIGH` at 60+ days or 97%+, else `MEDIUM`)
- any bounced cheques in the latest month → `BOUNCED_CHEQUES` (`HIGH` at 3+, else `MEDIUM`)
- the trade licence or CR certificate in force expiring within 30 days → `DOC_EXPIRY` (`HIGH`
  within 7 days, else `MEDIUM`). In force is the Accounts list's rule (4.1): for each type, the
  verified document with the latest expiry date. Until a renewal is verified the old document stays
  in force and keeps alerting; pending and rejected uploads never alert. The signal cites the
  document in force, and one already open when a renewal is verified stays open until resolved.
  Each scan marks the unresolved `DOC_EXPIRY` signals of the accounts it covers whose cited
  document is no longer in force: `metrics.in_force` holds the id and expiry date of the document
  now in force, or nulls when none of that type is in force. Severity, status and the other
  metrics stay as they were, and the Risk radar says the document is no longer in force instead of
  giving its stale day count. If the cited document comes back into force, the next scan removes
  the mark. Marking starts no review and isn't audited.
- any facility covenant failing on the latest snapshot → `COVENANT_BREACH` (`HIGH`)
The Risk radar (`GET /api/ews`, `PATCH /api/ews/{id}`) lists signals by severity and lets RMs and
credit officers mark them investigating or resolved (resolving needs a note).

**Graph 4 — Credit appraisal memo (CAM) drafting**
`POST /api/agents/cam/{deal_id}` (RMs), only for deals in `CREDIT_UNDERWRITING` and only one memo
in progress per deal.
`gather_deal_and_exposure` → `calculate_ratios` (deterministic: 3-month average EBITDA, DSCR today
and pro forma with the new facility's debt service, debt/EBITDA, debt/equity, current ratio, and an
indicative 1–10 scorecard grade; pricing and tenor come from an illustrative per-product table, with
revolving lines serviced interest-only and non-funded lines adding no debt service) →
`fetch_benchmarks` (static, illustrative industry table in `app/services/benchmarks.py`) →
`draft_cam_sections` (executive summary, business overview, financial analysis, facility structure,
risks and mitigants, preliminary risk grade — all cited) → `propose_cam_submission` →
`await_cam_submission` → `apply_cam_submission`. A credit officer who didn't start the run reviews
it and may edit the prose and grade, never the computed ratios or assumptions. Approving moves the
deal to `APPROVAL`, stores the memo on the deal, makes the reviewer its credit officer and gives
them a credit-decision task; if the deal moved while the memo waited, it's left where it is.

**Common to every graph.** Each starts only through `runtime.create_run`, which refuses a paused
agent (4.1, rule 12). Each LLM node calls `ctx.generate` with a task named `<graph>.<step>` that
is on the graph's card (rule 11), a versioned system prompt from `app/agents/prompts/` and the
facts filtered by the task's data policy and pseudonymised (rule 9), except KYB extraction (the
document is the data) and the development-only demo follow-up (its facts hold no names); the
output passes the citation check and the task's guards (rules 3 to 5) before the node sees it. An
approval inherits the run's guard warnings and model fingerprint.

---

## 5. Screens

1. **Command centre** (`/`) — KPIs over the accounts the user can see (accounts and markets, average
   utilisation, KYB attention, open EWS alerts), a "proposals need your approval" banner linking to
   the queue when any wait for them, and the user's open tasks with "add task" (a manual task on any
   account the user can see, assigned to them; `POST /api/tasks`). RMs, credit officers and admins also
   get "run portfolio scan" with live progress; compliance gets a pointer to their approvals queue and
   the audit trail instead. Upcoming document expiries are not here: they show on the account's
   documents tab, as `DOC_EXPIRY` alerts on the Risk radar, and, for compliance, in a "Next expiry"
   column on the Accounts list. In development only, a **demo tour** card above the KPIs lists the
   README's five-minute tour with each step's progress (`GET /api/dev/tour`, read from the agent
   runs and decided approvals, across all personas) and a "take me there" button per leg that
   switches to the step's persona and opens its page; it can be hidden (remembered per browser) and
   renders nothing when the route answers 404.
2. **Accounts** (`/accounts`, `/accounts/:id`) — searchable list; 360° view with tabs (overview,
   facilities and utilisation, financials with charts, owners and documents, interactions, EWS
   history) and a slide-over co-pilot panel for briefings. The open tab is in the address
   (`?tab=interactions`). The interactions tab also lists the account's simulated emails (the
   outbox, `GET /api/outbox?company_id=`), newest first, each marked `SIMULATED` and expandable to
   its recipient and body; `#outbox-<id>` opens and scrolls to one.
3. **Pipeline** (`/deals`) — kanban and table views, deal drawer (its deal in the address,
   `?deal=<id>`) with document checklist and "draft credit memo". RMs get "new deal": a dialog for
   account, title, product, requested amount (a decimal string, never a float) and optional expected
   close; the deal starts as a lead owned by the RM (`POST /api/deals`) and opens in the drawer. The checklist has a row per required document type. The trade licence and
   CR certificate rows show the document in force (4.1), `EXPIRED` once its date has passed, and
   note the newest pending or rejected upload added after it (`newer_upload`: "Renewal uploaded,
   waiting for its check" or "A newer upload was rejected"). With none in force, and for the other
   types, a row shows the newest upload whatever its status. The credit memo's document facts are
   these rows.
4. **Risk radar** (`/risk`) — EWS table by severity, the metric values that fired, resolution.
5. **Approvals and audit** (`/approvals`, `/audit`) — proposed action with edit / approve / reject;
   a card the user can't decide says why (`review_blocker`). In development it also offers
   "review as <name> (<role>)" for a `suggested_reviewer` (active, can see the account, not the
   initiator, passes four-eyes), which switches persona and brings the same card back into view.
   Each decided card, and a status line after each decision, says in one server-worded sentence what
   the decision did (`outcome`, no LLM), with a link to the simulated email when one was saved
   (`outbox_message_id`); an inspection drawer showing the run's node trace, tool inputs/outputs and cited records; audit log
   with hash-chain verification status. Each card names the model and prompt behind it
   ("Drafted by mock · cam_draft.sections v2 · 1a2b3c4", from `model_fingerprint`). A card with
   guard warnings lists them, and **Approve** needs the **I have reviewed these warnings** checkbox
   (rejecting doesn't). While its agent is paused, **Approve** is disabled with the reason and
   **Reject** still works. In
   the drawer each model call shows its prompt id, version and short hash, the model and
   parameters, token use and latency, any error, **Sent to the model** (the manifest: fields sent
   and withheld, pseudonymised or not, with the field paths behind a disclosure) and, behind
   disclosures, the prompts sent and the raw response (with a note when the trace kept only part);
   each guard shows as its own step, passed, warning or failed, with its findings.

6. **Agent register** (`/agents`, in the navigation for every role) — read-only: one card per
   agent from `GET /api/agents/register` with its purpose, owner, the actions it may propose
   (approval role, four-eyes), writes made without approval, known limitations and, per LLM task,
   the prompt version and hash, the data sent, pseudonymisation and guards. Development-only
   agents are marked. Admins get a Pause/Resume control per agent and for all agents, each asking
   for a reason. While anything is paused every page shows a banner (which agents, why) and the
   start buttons of blocked agents are disabled with that reason.

7. **Governance** (`/governance`, in the navigation for compliance and admin) — rule 13's metrics
   for a chosen period: key-figure tiles, a bar chart of decision outcomes per agent, a per-agent
   and a per-action table, the most edited fields and why runs failed. On the Approvals page every
   edited-and-approved card shows **What the reviewer changed**, proposed against approved, field
   by field, from `ApprovalOut.edits`.

Every view handles loading, empty and error states.

---

## 6. Seed data

`uv run python -m app.db.seed` — idempotent (deterministic UUIDs from names, upserts).
- 5 users: two RMs (8 and 7 accounts; every planted anomaly is on the first) and one per other role, password from `SEED_PASSWORD` (default `demo1234`, development only).
- 15 synthetic companies in Bahrain, Saudi Arabia, UAE, Kuwait, Oman and Qatar, across manufacturing,
  wholesale trade, logistics, healthcare clinics, F&B and construction; turnover equivalent to roughly
  USD 250k–15M. All names are invented.
- Facilities (conventional and Islamic), 26 weeks of utilisation, 6 monthly snapshots, owners,
  contacts, documents, interactions and deals across every stage.
- Five planted anomalies, each on a different company: a licence expiring in under 30 days; a 30%+
  balance drop; working capital above 92% for 6 weeks; bounced cheques; a UBO ownership mismatch
  between the UBO declaration document and the database.

---

## 7. Phases

Each phase ends with all checks in CLAUDE.md green and a short summary, then stops for review.

- **Phase 1 — Foundation.** Docker Compose, FastAPI app factory, settings, all SQLAlchemy models,
  initial Alembic migration (including the audit trigger and the schema filter), seed script, auth
  (login, logout, `/me`, dev persona switch), RBAC dependency, audit-event writer with hash chain,
  read-only `/api/accounts` list. Frontend shell: login, persona switcher, navigation, placeholder
  pages, generated API types, accounts list wired to the API. Tests for auth, RBAC, seed idempotency,
  audit chain and the append-only trigger.
- **Phase 2 — Core CRM.** Endpoints and screens for accounts 360°, pipeline, facilities and
  financials charts, documents, interactions, tasks. `financial_math.py` with full test coverage.
- **Phase 3 — Agent infrastructure.** Checkpointer in the lifespan, LLM provider interface with mock,
  `AgentRun` tracing, approval endpoints with four-eyes rules, SSE, approvals screen and inspection
  drawer, audit trail screen. A small development-only demo agent (propose one follow-up task)
  exercises the full loop before the four main graphs exist.
- **Phase 4 — The four graphs.** Each with tests for the happy path, interrupt,
  approve / edit-and-approve / reject, idempotent proposals, and trace persistence. Risk radar page.
- **Phase 5 — Polish.** Playwright flows (scan → approve outreach → resolve; deal → draft CAM → credit
  officer edits and approves; KYB check → compliance; briefing → audit chain; error states) run in
  GitHub Actions against a freshly reset database; route-level error and not-found pages;
  `app.db.reset`; README screenshots generated by Playwright.

---

## 8. Configuration

All settings come from environment variables via `pydantic-settings`; `.env.example` lists every one.
Key ones: `ENVIRONMENT`, `DATABASE_URL`, `CHECKPOINT_DATABASE_URL`, `JWT_SECRET`,
`LLM_PROVIDER` (`mock` | `anthropic` | `openai_compatible` | `replay`), `LLM_CASSETTE_DIR`
(required for `replay`), `LLM_RECORD_CASSETTES` (a folder; `anthropic` and `openai_compatible`
only; refused in production), `MOCK_LLM_LATENCY_MS` (mock pacing for
demos, default 0), `LLM_MODEL`, `LLM_BASE_URL` (required for `openai_compatible`),
`ANTHROPIC_API_KEY` (required for `anthropic`), `OPENAI_API_KEY`, `LLM_REPAIR_ATTEMPTS` (default 1,
0 to 3), `LLM_TIMEOUT_SECONDS` (600: answers are not streamed, so it covers the whole answer), `LLM_MAX_RETRIES` (2), `LLM_MAX_TOKENS` (8192; a prompt's
`max_tokens` front matter replaces it for that task), `LLM_MAX_TOKENS_FIELD` (`openai_compatible`
only: `max_completion_tokens`, the default, or `max_tokens`), `LLM_STRUCTURED_METHOD`
(`json_schema`, the default when empty, or `function_calling` for either provider; `json_mode`
for `openai_compatible` only, with the schema written into the system prompt), `DEFAULT_CURRENCY`, `UBO_THRESHOLD_PCT`,
`KYB_MAX_VALIDITY_YEARS`, EWS thresholds, `GOVERNANCE_COST_PER_1K_TOKENS` (an illustrative price
per 1,000 tokens for the Governance page, unset by default, never a real price). The kill switch
is data (`agent_controls`), not a setting.

Development only (`ENVIRONMENT=development`; every one answers 404 otherwise): one-click sign-in
as a seeded persona on the login page (`GET /api/auth/personas`, `POST /api/auth/dev-switch`,
audited), the "View as" switcher, "reset demo data" in the header (`POST /api/dev/reset`: empties
every `public` table but `alembic_version`, clears the LangGraph threads and seeds again, keeping
the caller signed in), the demo tour (`GET /api/dev/tour`) and "review as" on approvals.
`docker compose --profile demo up -d --build` runs the whole app this way, with the mock LLM and
`MOCK_LLM_LATENCY_MS=700`, against its own `crm_demo` database.

---

## 9. Non-goals

- Not production banking software: no SSO, no core-banking integration, no real email, no
  regulatory certification, no claim of compliance with any regulator's rules.
- No real customer data. Ever.
- Credit decisions are always made by people; the system only drafts and routes.
