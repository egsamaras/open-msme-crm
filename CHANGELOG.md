# Changelog

All notable changes to this project are written down here. The format follows
[Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The version lives in `backend/pyproject.toml` (and `frontend/package.json`, which must match;
`backend/uv.lock`, `frontend/package-lock.json` and `frontend/openapi.json` are regenerated with
it, see CONTRIBUTING "Releases").
A release is a `vX.Y.Z` tag: the release workflow takes its notes from the matching section below
and fails if there is none.

## [Unreleased]

## [0.1.1] - 2026-12-28

A security and maintenance release. Upgrading from 0.1.0 needs no database migration and no new
settings.

### Added

- A release dry run: running the Release workflow by hand (Actions, "Run workflow") builds both
  images and passes the release files between jobs, but publishes nothing.

### Changed

- Updated the backend and frontend libraries, among them FastAPI, LangGraph, LangChain and React
  Router. Frontend development now needs Node 22.22.2 or later, or 24.15 or later.

### Fixed

- Escape closes a dialog again after the server refuses what you sent: New deal, Add task, the
  annual credit review, pausing or resuming agents, and the demo reset.

### Security

- `orjson`, which has four published vulnerabilities and no fixed release, is no longer installed.
  The LangChain packages that brought it in now use `meteorjson`, a temporary stand-in.
  The 0.1.0 api image contains `orjson`, so upgrade.

## [0.1.0] - 2026-12-03

The first release. All data is synthetic; this is not production banking software.

### Added

- Phase 1, foundation: Docker Compose, FastAPI app, settings, the full data model and migrations,
  seed data, sign-in and roles, an append-only audit trail with a hash chain, and the app shell.
- Phase 2, core CRM: Account 360, pipeline, facilities, financial charts, documents,
  interactions and tasks, with fully tested financial maths.
- Phase 3, agent infrastructure: checkpointer, LLM providers (mock, Anthropic,
  OpenAI-compatible), run tracing, approvals with four-eyes rules, the live run stream, the
  inspection drawer and the audit trail page.
- Phase 4, the four agents: briefing co-pilot, KYB document intake, early-warning portfolio scan
  and credit memo drafting, plus the Risk radar page.
- Phase 5, polish: Playwright end-to-end flows in CI, error and not-found pages, a database reset
  command and README screenshots.
- Account access by role: relationship managers see only their own accounts (#5).
- Expiry alerts, the briefing, the KYB checklist and the credit memo use only documents in force;
  a verified renewal clears Pending renewal (#6, #7, #8, #9).
- The early-warning scan escalates open High alerts that were never escalated (#10).
- Refreshed README screenshots (#11).
- Clearer wording, two different contacts per company and a corrected Command centre section in
  the spec (#12).
- One-command Docker demo, a demo tour, reviewer hand-off, a demo outbox and a data reset (#13).
- AI governance: versioned prompts, output guards, data minimisation, the agent register, a kill
  switch per agent and governance metrics (#14).
- Real-model readiness: boot checks, bounded repair, record and replay of model answers, and an
  eval harness (#15).
- Banking depth: credit decisions and booking, owner screening, collateral, covenant tests and
  waivers, the watchlist, renewals and reviews, and a Portfolio page (#16).
- Structured logs (text or JSON) with a request ID on every response and in agent run events.
- `/api/ready` checks the database, the checkpointer and the migrations; `/api/health` is
  liveness only. `/api/info` shows the version and the commit.
- API docs at `/api/docs`, with a description and summary for every tag and key route; CI checks
  that the committed OpenAPI file and the TypeScript types match the code.
- Accessibility checks (axe, WCAG 2.1 AA) on the main pages in the end-to-end suite, and contrast
  and keyboard fixes they found.
- Dependabot updates, CodeQL analysis, dependency audits (pip-audit, npm audit) and a whole-app
  coverage summary in CI.
- Contributor docs: CONTRIBUTING, SECURITY, an architecture overview and decision records.
- README screenshots refreshed, with new Pipeline and account Security shots.
- `CHECKPOINT_DATABASE_URL` is optional: it defaults to `DATABASE_URL` as a plain
  `postgresql://` URL, so one database setting is enough.
- This changelog and a release workflow that publishes the api and web images to GHCR and creates
  the GitHub release from a version tag.

### Security

- Sign-in limits per email and per address (IPv6 clients counted per /64): 429 with
  `Retry-After`, and every failure and lock is audited without the typed email or password, and
  with only a keyed hash of the client's network, never its address.
- Security headers (CSP, nosniff, frame and referrer rules) on API responses and the web app.
- Logs never carry SQL parameters, query strings or secrets.
- Released images start in production mode: they refuse to start without a 32-character
  `JWT_SECRET`, never seed the demo users and create no database unless `CREATE_DATABASE=true`.
  Base images and workflow actions are pinned by digest and commit. They send the session cookie over HTTPS only (with
  HSTS) and trust `X-Forwarded-For` only from `FORWARDED_ALLOW_IPS`.
- A burst of simultaneous sign-ins is refused rather than checked past the limit, and an
  unhandled error answers a JSON 500 with the request ID and the security headers.
- nginx's access log drops query strings and shares the request ID with the API's log line,
  and its error log writes no request errors (those lines carry the query string).
- The release runs only for a green commit on `main`, with its actions pinned to commit SHAs; CI
  runs weekly so the audits see new advisories, and npm advisories with no fix are waived per
  advisory with a review date.

[Unreleased]: https://github.com/egsamaras/open-msme-crm/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/egsamaras/open-msme-crm/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/egsamaras/open-msme-crm/releases/tag/v0.1.0
