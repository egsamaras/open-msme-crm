# Open MSME CRM

[![CI](https://github.com/egsamaras/open-msme-crm/actions/workflows/ci.yml/badge.svg)](https://github.com/egsamaras/open-msme-crm/actions/workflows/ci.yml)

**An open-source, agentic CRM for MSME corporate banking, where AI drafts and people decide.**

Relationship managers who serve small and medium businesses carry hundreds of accounts. Much of
their day goes to chasing documents, re-keying financials, drafting credit memos and spotting
trouble too late. This project shows how AI agents can take that work on **without ever acting
alone**: every action an agent proposes waits in an approval queue for a person to edit, approve
or reject it, and every step is written to a tamper-evident audit trail.

> **Status: all five phases done.** All four agents work end to end in mock mode: the briefing
> co-pilot, KYB document intake, the early-warning portfolio scan and credit memo drafting, each
> with live progress, cited output and (where anything changes) a human approval with server-side
> four-eyes rules. A fifth agent drafts the case for changes people ask for (clearing a KYB flag,
> a screening decision, a covenant waiver, the watchlist), and the credit cycle around them is
> covered: owner screening, credit decisions and booking, collateral, covenant testing dates,
> reviews and renewals, and a portfolio view. Browser end-to-end tests drive every flow in CI.
>
> **Reference implementation, not production banking software.** Synthetic data only. See
> [non-goals](#non-goals).

![Risk radar after a portfolio scan: alerts ranked by severity with the exact values that fired them](docs/screenshots/risk-radar.png)

## What makes it different

| Principle | How it's enforced |
|---|---|
| **Humans approve every consequential action** | LangGraph `interrupt()` before any write or outbound message; resume only through the approvals API. |
| **Four-eyes on credit and compliance** | For credit memo submission, risk escalation, KYB changes (clearing a flag included), screening decisions, covenant waivers and watchlist changes the reviewer must be a different person with the right role — checked on the server. |
| **People ask, agents draft, people approve** | A person never writes an approval directly. Asking for a change starts the proposal agent: fixed rules load the evidence and set the outcome, the model drafts only the rationale, and the change waits for a person to approve it (someone other than the requester for four-eyes actions; a renewal or review task stays routine). One live request per subject; a request that went stale while waiting can't be approved. |
| **RMs see only their own accounts** | Decided in `backend/app/services/access.py` and enforced on every route: other RMs' accounts answer 404, and credit and compliance see the whole bank. When an account changes hands, the new RM takes over the previous RM's open work; past scans stay with whoever ran them. |
| **The LLM never does the maths** | DSCR, leverage, utilisation, covenant tests, collateral coverage and LTV, and portfolio shares come from tested `Decimal` code. Snapshots store raw inputs only, never pre-computed ratios. |
| **Every claim is cited** | Agent outputs carry the ids of the database records they used; unknown ids are rejected. |
| **Tamper-evident audit** | Append-only table (a Postgres trigger blocks UPDATE, DELETE and TRUNCATE), with a SHA-256 hash chain you can verify. |
| **Untrusted documents stay untrusted** | Text pulled from uploaded files is treated as data; the extraction step has no tools that write. |
| **Every prompt is versioned and every call traced** | System prompts are files in `backend/app/agents/prompts/` with an id, a version and a SHA-256 fingerprint (of the system text, plus the header's `max_tokens` when one is set). Each model call's trace keeps that fingerprint, the output schema's hash, the model and parameters, the prompts sent and the raw answer (capped at 8,000 characters each), token use and any error, failed calls included; every approval card says which model and prompt version drafted it. **Inspect what the agent did** shows it all. |
| **Output guards** | Deterministic checks on every model answer, after the citation check. Blocking (the run fails, no person sees the draft): internal risk wording in a client email (`client_language`) and a name token that can't be restored (`pseudonymisation`). Warning: a figure in a memo, review or briefing that isn't one the model was given (`number_grounding`), and a KYB value not found in the document (`extraction_grounding`, which also drops the value, so the document goes to compliance). An approval with warnings shows them, and the reviewer must tick **I have reviewed these warnings** to approve (409 otherwise); the acknowledgement goes into the audit event. |
| **Only the data a task needs leaves** | Each LLM task has an allowlist of fields (`backend/app/agents/minimise.py`); anything else is cut before the prompt is built. In the pseudonymised tasks, people's names (contacts, owners, the RM), first names, surnames and their parts on their own included, go to the model as tokens such as `[PERSON_1]` and come back as exactly the words they replaced, and email addresses and international phone numbers in free text are removed (a local-format phone number is not recognised). The trace's manifest records the field paths sent (not their values), how many were withheld and how many people were masked, shown as **Sent to the model** in the inspection drawer. KYB extraction (the document is the data to extract) and the development-only demo follow-up (its facts hold no person names) are the tasks not pseudonymised, and their policies say why; KYB extraction sends the document text as written, contact details included. |
| **Every agent has a model card** | The [agent register](docs/AGENT_REGISTER.md) lists each agent's prompts (version and SHA-256, which also covers a prompt's own `max_tokens`), the data it may send to a model, pseudonymisation, guards, the actions it may propose and who approves them. It is generated from the code, served at `GET /api/agents/register` and shown on the Agent register page; CI fails if it is out of date, and an agent can't call a task or propose an action its card leaves out. |
| **A kill switch for agents** | An admin can pause every agent, or one, with a reason, from the Agent register page (`POST /api/agents/controls/pause` and `/resume`). A paused agent starts nothing (503 on every start button and API route, and the cron scan exits), its pending approvals can be rejected but not approved, every page shows a banner, and each pause and resume is a hash-chained audit event. |
| **Overrides are measured** | The Governance page (compliance and admin; `GET /api/governance/metrics`) shows, per agent and action, how often people approved a draft as is, edited it or rejected it, how long decisions took, the fields reviewers change most, why runs failed (citation, guard, pseudonymisation) and token use. Every edited approval shows what the reviewer changed, field by field. Deterministic counts; no model involved. |
| **Runs without an API key** | Mock mode runs the real graphs, checkpointer and approvals with deterministic LLM output. Swap in Anthropic, or any OpenAI-compatible endpoint (vLLM, Ollama, LM Studio) to keep data in-house: [Running with a real model](docs/real-models.md) covers the setup and an eval harness, with a prompt-injection corpus, to score a model before you rely on it. A real provider is checked when the app starts: without `ANTHROPIC_API_KEY` (for `anthropic`) or `LLM_BASE_URL` and `LLM_MODEL` (for `openai_compatible`) it refuses to start and names the variable, and the header badge shows the provider and model (the model only to signed-in users, and a model named by a local path by its last part only). |

## The agents

1. **Pre-meeting briefing** — account health, talking points, open gaps and up to two product
   ideas. Fixed rules choose the health status and which products to suggest (for example a
   working-capital line above 85% for eight weeks suggests a limit review or term-out); the model
   only writes them up, and a pitch for any other product is dropped. Read-only.
2. **KYB and document intake** — upload a `.txt`, `.json` or `.pdf`; the model extracts fields with
   no tools that write, then fixed rules validate them and reconcile CR number, expiry, owners and
   financials against the record. Clean documents are verified; differences go to a compliance
   officer as a register update or a KYB flag (four-eyes). A licence or CR certificate with no
   readable expiry date, or one more than five years away (`KYB_MAX_VALIDITY_YEARS`), counts as a
   difference, so it is never verified on its own.
3. **Early-warning scan** — fixed rules (balance drop over two months, working capital above 90%
   for 30+ days, bounced cheques, licence or CR expiring, covenant breaches, out-of-date collateral
   valuations) find the signals; each flagged company gets its own agent thread that explains the
   likely cause and drafts a follow-up. High or critical signals go to a credit officer as an
   escalation (four-eyes); others become a simulated email or a call task for the RM. An account
   with an unwaived breached covenant test, or a high or critical alert open 30 days or more
   (`WATCHLIST_PERSIST_DAYS`), is also proposed for the watchlist: the scan starts a Proposal
   drafter run that a credit officer approves (four-eyes). Also runs from cron. Expiry looks only
   at the licence and certificate in force, as the Accounts list does: for each, the verified
   document that expires last. A verified renewal stops new alerts on the old document (it alerts in its own
   right if it expires within 30 days); an alert already open stays open until someone resolves
   it, and the next scan marks it on the Risk radar as no longer in force. Pending or rejected
   uploads change nothing.
4. **Credit memo drafting** — ratios, pro-forma DSCR with the new facility and an indicative
   scorecard grade come from code, benchmarks from a static table; the model drafts six cited
   sections. A credit officer who didn't start the run edits and approves it, which moves the deal
   to Approval and makes them its credit officer. Collateral coverage and LTV join the locked
   ratios. While an owner with 25% or more (`UBO_THRESHOLD_PCT`) has an open or confirmed
   screening match, the memo can't be approved.
5. **Proposal drafter** — for changes a person asks for: clear a KYB flag, decide a screening
   match, waive a covenant test, put an account on or take it off the watchlist, or a renewal or
   annual-review task. Code checks the request and sets the outcome; the model writes the
   rationale for the reviewer; a second person approves. The portfolio scan uses it too, to
   propose watchlist entries.

## Credit workflows

People do these; no agent decides them, and each step is audited.

- **Owner screening.** Owners are screened against a fictional sanctions and PEP list (invented
  names, demo-grade name matching, `SCREENING_MATCH_SCORE`). While an owner with 25% or more
  (`UBO_THRESHOLD_PCT`) has an open or confirmed match, the credit memo can't be approved or the
  facility booked; compliance asks for a decision and another person approves it.
  RMs see an owner's status but never the screening requests.
- **Credit decision and booking.** On a deal in Approval, a credit officer who neither owns nor
  opened the deal nor drafted its credit memo records the decision (approved, approved with conditions, declined) with
  amount, tenor, rate and covenants. The conditions are marked met one by one, then **Book
  facility** creates the facility (no core-banking call). Booking is the only way a deal reaches Disbursed.
- **Collateral.** The Security tab registers security per account, with coverage and LTV from
  illustrative haircuts (exposure is sanctioned limits). The scan alerts on a property or
  receivables valuation older than `COLLATERAL_VALUATION_MAX_MONTHS`.
- **Covenant testing.** Covenants are tested at each quarter-end (or year-end) on that period's
  figures. A breach can be waived for a window (`COVENANT_WAIVER_MAX_DAYS`) through a four-eyes
  request; a waived test raises no alert.
- **Watchlist.** The scan proposes Watch or Remedial for a lasting breach or alert; a credit
  officer approves. A credit officer logs each review held with **Record review** (next review
  date and plan); a Watch account past its review date that still has a reason (an unwaived
  breached covenant test, or a high or critical alert open `WATCHLIST_PERSIST_DAYS` or more) is
  proposed for Remedial. An account comes off only when nothing serious is open, and only a credit
  officer or admin resolves a high or critical alert (an RM can mark it Investigating), so an RM
  can't clear the watchlist gates alone.
- **Reviews and renewals.** Facilities maturing within `RENEWAL_WINDOW_DAYS` and annual reviews
  within `CREDIT_REVIEW_WINDOW_DAYS` show on the Command centre, with buttons to propose a
  preparation task, start a renewal deal or record the review. `uv run python -m app.jobs.renewals`
  asks for every task nobody has asked for yet; nothing renews by itself.
- **Portfolio.** Exposure, drawn amounts and headroom by industry, country, product and more,
  with concentration flags (`PORTFOLIO_SEGMENT_LIMIT_PCT`, `PORTFOLIO_OBLIGOR_LIMIT_PCT`) that only
  draw attention. The only page that adds amounts across currencies, through an illustrative FX
  table it labels as such.

## Screenshots

| | |
|---|---|
| ![The Gulf Spice deal drawer over the pipeline board: stage, document checklist, owner screening and the Draft credit memo button](docs/screenshots/pipeline.png) | ![Falcon Steel's Security tab: exposure, coverage and loan to value, a stale valuation warning and the register with haircuts](docs/screenshots/account-security.png) |
| **Pipeline.** Stages, the deal checklist and the screening gate in one drawer. | **Collateral and LTV.** Illustrative haircuts, exposure as sanctioned limits, stale valuations flagged. |
| ![A credit officer reviews a drafted credit memo beside ratios the system computed](docs/screenshots/credit-memo-review.png) | ![The inspection drawer: every step, tool call and cited record of an agent run](docs/screenshots/inspection-drawer.png) |
| **Credit memo review.** Ratios are computed in code and locked; the officer edits the prose. | **Inspect any run.** Steps, tool inputs and outputs, model calls and cited records. |
| ![Compliance reviews an ownership change found by the KYB check](docs/screenshots/kyb-review.png) | ![Meeting briefing co-pilot with talking points, gaps and rule-based product ideas](docs/screenshots/briefing.png) |
| **KYB four-eyes.** Deterministic findings, the declared register as found, a second person approves or rejects. | **Briefing co-pilot.** Rules pick the products; the model writes the pitch. |
| ![Command centre with KPIs, approvals waiting and the portfolio scan](docs/screenshots/command-centre.png) | ![Audit trail with hash-chain verification](docs/screenshots/audit-trail.png) |
| **Command centre.** | **Tamper-evident audit trail.** |
| ![The agent register: a model card per agent with its data policy, guards, approvers and the kill switch](docs/screenshots/agent-register.png) | ![Governance metrics: approve, edit and reject rates per agent, time to decision, guard warnings and model usage](docs/screenshots/governance.png) |
| **Agent register.** A model card per agent, generated from the code, with a kill switch. | **Governance.** What reviewers did with the drafts, from approvals and run traces. |

Regenerate them with `npm run screenshots` (from `frontend/`).

## Stack

FastAPI · SQLAlchemy 2 (async) · Alembic · PostgreSQL 16 · LangGraph with a Postgres checkpointer ·
React 19 · TypeScript · Vite · Tailwind CSS v4 · TanStack Query · types generated from OpenAPI ·
Playwright.

## Just want to see it? One command.

With only Docker installed:

```bash
git clone https://github.com/egsamaras/open-msme-crm.git && cd open-msme-crm
docker compose --profile demo up -d --build
```

Open http://localhost:8080 and press one of the **Sign in as** buttons; no password needed. The
first build takes a few minutes; later starts take seconds. If port 8080 or 5432 is already in use,
pick others: `DEMO_PORT=8090 POSTGRES_PORT=55432 docker compose --profile demo up -d --build`. The
`api` container creates its own database, `crm_demo`, migrates it and seeds it the first time, then serves the API
behind the `web` container (nginx), which serves the built frontend and streams the live agent
traces. `web` starts once `/api/ready` says the API is ready. Mock LLM with `MOCK_LLM_LATENCY_MS=700`, so no API keys are needed and you can watch each
run stream in. The Command centre's **Demo tour** card walks you through the
[five-minute tour](#quick-start).

![The Demo tour card: the five tour steps, who does each, and a button that switches persona and opens the right page](docs/screenshots/demo-tour.png)

`docker compose --profile demo down` stops it and keeps the data for next time: a later start
seeds only an empty database, so your changes survive. Adding `-v`
deletes the Postgres volume, which wipes `crm_demo` and also the development `crm` and `crm_test`
databases if you use them. To start the demo over without touching anything else, press
**Reset demo data** in the header.

This is a demo shape, not a deployment: it runs with `ENVIRONMENT=development` (so the one-click
sign-in, the persona switcher, the demo tour and the in-app reset work), the development JWT
secret, plain HTTP and demo passwords. Its ports are published on 127.0.0.1 only; keep it that
way.

**Released images.** Each release publishes `ghcr.io/egsamaras/open-msme-crm-api` and
`open-msme-crm-web` (see [`CHANGELOG.md`](CHANGELOG.md)); they can be pulled once the first
release is out and the maintainer has made both packages public. They are the same demo shape as above,
but the api image starts in production mode: it refuses to start without your own `JWT_SECRET`
(32+ characters), does not create the demo users, and creates no database (the database in
`DATABASE_URL` must already exist, unless you set `CREATE_DATABASE=true`). The agent checkpoints
use `DATABASE_URL` too, as a plain `postgresql://` URL; set `CHECKPOINT_DATABASE_URL` only to keep
them in another database. The api image also defaults to `COOKIE_SECURE=true`
(the session cookie is sent over HTTPS only, and responses carry HSTS), so serve it over HTTPS or
set `COOKIE_SECURE=false` for plain HTTP on localhost. The web image proxies `/api` to
`API_UPSTREAM` (host:port of the api; default `api:8000`). The api takes the client address (used
by the sign-in limits; the audit trail keeps only a keyed hash of its network) from `X-Forwarded-For` only when the peer is in
`FORWARDED_ALLOW_IPS` (default: the container itself); behind a proxy, set it to the proxy's
address and make the proxy overwrite the header, never append to it. Running them for real is out of scope (see
[Non-goals](#non-goals)); the compose demo is the supported way to try the app.

## Quick start

To develop, you need Docker, [uv](https://docs.astral.sh/uv/) and Node.js 22.22.2+ or 24.15+ (what jsdom 31, used by the frontend tests, needs).

```bash
git clone https://github.com/egsamaras/open-msme-crm.git && cd open-msme-crm
docker compose up -d db
```

```bash
cd backend
uv sync
uv run alembic upgrade head
uv run python -m app.db.seed
uv run uvicorn app.main:app --reload --port 8000
```

In a second terminal:

```bash
cd frontend
npm install
npm run dev
```

Open http://localhost:5173 and sign in as `rm@demo.local`, `rm2@demo.local`, `credit@demo.local` or
`compliance@demo.local` with password `demo1234`, or in development press one of the
**Sign in as** buttons under the form. In development, the **View as** menu switches persona
without signing out.

A five-minute tour (use **View as** to switch persona). In development the Command centre shows it
as a **Demo tour** card that ticks off each step as it happens; its **Take me there** buttons switch
to the right persona and open the right page.

1. **Risk radar** as the RM Layla Rahman (the planted anomalies are on her accounts): press **Run portfolio scan**. Six alerts fire on four companies; each
   company's review streams in and waits in **Approvals**. Approve or edit the simulated email to
   Falcon Steel; once approved it lands, marked `SIMULATED`, in the account's outbox under **Interactions**
   (**View simulated email** on the decided card goes straight there).
2. As the **credit officer**, approve the escalations for Dunes Freight, Oasis Clinics and Pearl Bay Foods. The
   alerts move to "investigating" and both of you get tasks. In development a card the RM can't
   approve offers **Review as Omar Faris (Credit officer)**, which hands it over without leaving
   the page; after each decision a line says what it did.
3. **Pipeline** as Layla: open Gulf Spice (credit underwriting) and press **Draft credit memo**.
   As the credit officer, edit a section in **Approvals** and approve; the deal moves to Approval.
   **New deal** on the Pipeline opens another as a lead.
4. **Accounts → Gulf Spice → Owners & documents** as Layla: **Run KYB check** on the pending UBO
   declaration. As compliance, review the ownership changes and approve.
5. Any account: **Prepare briefing**. Then open **Audit trail** as compliance and re-check the
   hash chain.

More to try, all on Layla's accounts:

- **Marina Cafe → Owners & documents**: **Ask to clear the flag**; approve it as compliance.
- **Oasis Clinics → Owners & documents** as compliance: **Ask for a decision** on the screening
  match; approve it as the admin.
- **Pearl Bay Foods → Facilities**: **Request waiver** on the breached DSCR test; approve it as
  the credit officer.
- **Pipeline → Sadaf Build** as the credit officer: record a decision, mark the condition met and
  book the facility.
- **Portfolio**: concentration flags and the ten largest accounts.

Optionally, still as compliance, open **Governance** (period: All time) to see what reviewers did
with the drafts, including the memo section you edited in step 3, and **Agent register** for each
agent's model card. As the admin (**View as**), pause an agent there and watch its start button
switch off.

**Add task** under My tasks on the Command centre adds a task of your own. **Reset demo data** in
the header (development only) starts the whole tour over.

**Inspect what the agent did** on any run shows each step, every tool input and output, and the
records the model cited.

The scan also runs from cron: `uv run python -m app.jobs.ews_scan` (from `backend/`). While the scan, the
early-warning review, the Proposal drafter (it makes the watchlist entries) or every agent is paused,
it starts nothing, logs why and exits with status 1; a scan that ends FAILED (say, paused just
after it started) also exits with status 1 and logs why. Its summary counts as waiting only the
reviews, and apart from them the watchlist proposals, that reached an approval; a review or proposal
that failed (a blocking guard, say) is logged with its error, and the job exits with status 1. The
summary and errors are log lines on stderr (text, or JSON outside development; `LOG_FORMAT`), not
stdout.

Copy `.env.example` to `.env` to change anything; every setting has a safe development default.
The credit workflow settings (screening score, review interval and windows, valuation age, waiver
length, watchlist timings, portfolio thresholds) are listed there with their defaults.
`GOVERNANCE_COST_PER_1K_TOKENS` (unset by default) puts an illustrative cost beside the token
counts on the Governance page; it is not a real price.

To start the demo over, `uv run python -m app.db.reset --yes` (from `backend/`) wipes the database,
migrates and seeds it again. It refuses to run in production.

In development the running app can also start over in place: **Reset demo data** in the header
(`POST /api/dev/reset`, signed in) deletes all data, agent runs, approvals and the audit trail and
seeds again without migrating; you stay signed in as the same persona. It answers 409 while an
agent run is still working. `GET /api/dev/tour` says
which of the five tour steps above have been done, for the **Demo tour** card. Both answer 404
outside development.

In mock mode the agents answer instantly. To watch a run's trace stream in during a demo, set
`MOCK_LLM_LATENCY_MS=700` (as `.env.example` and the demo profile do) to pause before each mock
answer; tests, e2e and screenshots always use 0.

With a real model (`LLM_PROVIDER=anthropic` or `openai_compatible`), a few settings shape each
call. An answer that does not match the output schema, or cites a record it was not given, is
asked for once more with a note saying what was wrong (`LLM_REPAIR_ATTEMPTS`, default 1, at most
3, 0 turns it off); a second bad answer still fails the run, and the trace shows every attempt.
`LLM_TIMEOUT_SECONDS` (default 600, since answers are not streamed and it covers the whole answer) and `LLM_MAX_RETRIES` (default 2) go to the client, and
`LLM_MAX_TOKENS` (default 8192) caps each answer, except where a prompt file sets its own
`max_tokens` (the credit memo's asks for 12,000, and `LLM_MAX_TOKENS` then does not apply to it).
An answer cut off at its limit fails the run at once instead of being repaired, naming the limit
to raise; so does one cut off by the model's context window (send fewer records or use a
larger-context model) and one the model refused or the provider filtered. An OpenAI-compatible server gets the limit as `max_completion_tokens`; set
`LLM_MAX_TOKENS_FIELD=max_tokens` for a server that reads only the older field.
`LLM_STRUCTURED_METHOD` picks how structured output is requested: leave it empty for
`json_schema` (Claude's structured outputs with `anthropic`; fine for recent vLLM and LM Studio),
use `function_calling` for a server that supports tools but not JSON schema (many Ollama models),
and `json_mode` (OpenAI-compatible servers only) as a last resort, since the server is asked only
for JSON and the schema goes in the system prompt, where nothing enforces it. Anthropic runs at
the model's default temperature, an OpenAI-compatible server at 0.

To keep a real model's answers and play them back later without a key (for a demo or an
evaluation), set `LLM_RECORD_CASSETTES` to a folder while running with `anthropic` or
`openai_compatible` (not allowed with `ENVIRONMENT=production`): each answer is saved there as a
small JSON "cassette", including answers that failed the schema, so a repair plays back too. Then run with `LLM_PROVIDER=replay` and
`LLM_CASSETTE_DIR` pointing at that folder; no model is called. A cassette only matches the exact
same prompt, schema, facts and token limit, so changing a prompt (or a prompt that includes today's date)
needs a new recording, and a missing one fails the run with an error saying how to record it.
The eval harness (`python -m app.evals`) records the same way: with a real provider it records
where `LLM_RECORD_CASSETTES` says, or where `--record <dir>` says, which wins.
Cassettes keep the model's answers, so only record with synthetic data. The repository ships no
recordings, and git ignores any `cassettes/` folder.

Before relying on a real model, run the eval harness (`uv run python -m app.evals --provider
anthropic --yes` from `backend/`): fixed synthetic cases for every LLM task, including KYB
documents written to mislead the model, run through the agents' own checks with no database, and
scored into `backend/evals-out/scorecard.md`. Without `--yes` it only says how many calls it would
make. [docs/real-models.md](docs/real-models.md) has the setup per provider and how to read the
scorecard. With `--provider mock` every case passes by construction, which shows the pieces fit
together and says nothing about a real model. Without `--provider` the harness uses the
configured `LLM_PROVIDER`.

Re-seeding with `uv run python -m app.db.seed` (from `backend/`) keeps the records you created but
rewrites the seeded ones, which can undo your edits to them. On an older database with a single RM,
it adds Yusuf Darwish (`rm2@demo.local`) and moves seven of Layla's accounts to him. He can then
work their open deals and Layla's tasks on them, and a follow-up approved after the move becomes
his task.

## Synthetic portfolio

15 invented companies across Bahrain, Saudi Arabia, the UAE, Kuwait, Oman and Qatar, in local
currencies, with conventional and Islamic facilities (Murabaha, Ijara), six months of financials,
26 weeks of utilisation, owners, documents, interactions and a pipeline. Five anomalies are planted
for the agents to find: an expiring trade licence, a sharp balance drop, sustained high utilisation,
bounced cheques, and a UBO declaration that disagrees with the record. For the credit workflows
there are also a flagged account, a possible screening match, a deal waiting for its credit
decision, a stale property valuation, a covenant breach, an account on the watchlist and a few
reviews and renewals coming due. A fresh scan on Layla's accounts finds 6 alerts, 4 reviews and 1
watchlist proposal.

## Development

```bash
# backend
uv run ruff check . && uv run ruff format --check . && uv run mypy app && uv run pytest
uv run python -m app.evals --provider mock  # eval smoke check, not model evidence
# frontend
npm run typecheck && npm run lint && npm run test
npm run generate:api        # regenerate openapi.json and the TypeScript types after an API change
npm run check:api           # CI: fail if src/api/schema.d.ts is out of date
npm run e2e                 # Playwright: real backend + frontend on a fresh crm_e2e database
```

The end-to-end suite resets its own database, starts the API (mock LLM) on port 8100 and Vite on
5180, and drives Chromium through each agent's flow: scan → approve outreach and an escalation →
resolve; draft a credit memo → credit officer edits and submits; KYB check → compliance updates the
register, plus an upload with hidden instructions; briefing → audit chain; error states; and the
development demo helpers (one-click sign-in, tour card, reviewer hand-off, outbox, new deal, new
task, reset); and the governance controls (agent register, kill switch, the model call in the
inspection drawer, Governance metrics after an edit-and-approve); then clearing a KYB flag and a
screening decision under four-eyes, a covenant waiver, taking an account off the watchlist, the
Portfolio page, and a credit decision through booking. Run
`npx playwright install chromium` once first.

API reference: http://localhost:8000/api/docs (Swagger UI) while the backend runs, or
http://localhost:8080/api/docs in the demo. The same OpenAPI document is committed as
[`frontend/openapi.json`](frontend/openapi.json); CI fails if it or the TypeScript types drift from
the code. `/api/health` says the process is up; `/api/ready` checks the database, the checkpointer
and the migrations (503 if one fails). The version comes from `backend/pyproject.toml`;
an optional `GIT_SHA` adds the commit to `/api/info`.

Logs go to stderr as text or JSON (`LOG_FORMAT`, `LOG_LEVEL`), each request with an
`X-Request-ID`. Failed sign-ins are limited per email and per client address (`LOGIN_*`
settings; 429 once locked). Defaults are in [`.env.example`](.env.example) and
[SPEC 8.1](SPEC.md#81-operations).

Backend tests run against a real Postgres database (`crm_test`, created by Docker Compose): they
apply the real migrations and seed, and check that the schema matches the models. CI keeps
`financial_math.py` at 100% coverage and shows whole-app coverage in each run's summary
(locally: `uv run pytest --cov=app --cov-report=`, then
`uv run coverage report --include=app/services/financial_math.py --fail-under=100` for the gate
and `uv run coverage report --skip-empty` for the table). It also audits the
locked dependencies (pip-audit, npm audit) and runs CodeQL; Dependabot proposes updates weekly.
Changes are listed in [`CHANGELOG.md`](CHANGELOG.md); a version tag publishes a release.

After changing an agent's card, prompt, data policy or approval rules, regenerate the agent
register with `uv run python -m app.agents.register_doc` (from `backend/`) and commit
[`docs/AGENT_REGISTER.md`](docs/AGENT_REGISTER.md); CI runs it with `--check`.

[`SPEC.md`](SPEC.md) is the full specification. [`CLAUDE.md`](CLAUDE.md) holds the working rules
for AI coding assistants (and humans) contributing to the repo.

**Docs:** [contributing](CONTRIBUTING.md) · [security policy](SECURITY.md) ·
[architecture](docs/architecture.md) · [decision records](docs/adr/README.md) ·
[changelog](CHANGELOG.md) · [agent register](docs/AGENT_REGISTER.md) ·
[running with a real model](docs/real-models.md).

## Roadmap

- [x] **Phase 1 — Foundation:** schema and migrations, seed, auth and roles, audit chain, app shell.
- [x] **Phase 2 — Core CRM:** account 360°, pipeline, financial charts, documents, interactions, tasks, tested financial maths.
- [x] **Phase 3 — Agent infrastructure:** checkpointer, LLM providers (mock, Anthropic, OpenAI-compatible), tracing, approvals with four-eyes, live run stream, inspection drawer, audit trail page, demo agent.
- [x] **Phase 4 — The four agents:** briefing co-pilot, KYB intake, early-warning scan with one thread per flagged company, credit memo with four-eyes submission; Risk radar page.
- [x] **Phase 5 — Polish:** Playwright end-to-end flows in CI, error and not-found pages, database reset command, screenshots.
- [x] **Banking depth:** proposal agent for people's requests, owner screening, credit decisions and booking, collateral, covenant testing and waivers, watchlist, reviews and renewals, portfolio view.
- [x] **Engineering hygiene:** structured logs with request ids, sign-in limits, security headers, health and readiness probes, dependency audits, CodeQL, Dependabot, accessibility checks, API docs, contributor and security docs, architecture and decision records, changelog and release workflow.

## Non-goals

- Not production banking software: no SSO, no core-banking integration, no real email, no
  regulatory certification, and no claim of compliance with any regulator's rules.
- No real customer data, ever. If you point it at an external model, don't send it real data.
  Each LLM call sends only an allowlist of fields, with people's names swapped for tokens
  (`app/agents/minimise.py`); that reduces what leaves, it doesn't make real data safe to send.
- Credit decisions are always made by people. The system drafts and routes; it never approves.
- The screening list, name matching, collateral haircuts, FX rates and concentration thresholds
  are invented for the demo. Not a screening product, a collateral policy, market data or limits.
- Not a hardened deployment: the sign-in limits live in memory in one API process, there is no
  WAF or distributed rate limiting, and the demo is plain HTTP. Report security issues as
  [`SECURITY.md`](SECURITY.md) explains.

## License

[Apache 2.0](LICENSE).
