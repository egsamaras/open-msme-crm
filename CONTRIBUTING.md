# Contributing

Thanks for helping. Open MSME CRM is a reference implementation of an agentic CRM for MSME
banking, built on synthetic data. It is not software for any particular bank, and it is not
production banking software (see [SPEC section 9](SPEC.md#9-non-goals)).

## Before you start

- [`SPEC.md`](SPEC.md) is the source of truth for features and rules. Read the section you are
  changing first.
- [`CLAUDE.md`](CLAUDE.md) holds the working rules. Its "Rules that are easy to get wrong" apply
  to people as much as to coding assistants.
- [`docs/architecture.md`](docs/architecture.md) shows how a request, an agent run and an approval
  move through the code. [`docs/adr/`](docs/adr/README.md) records why the big choices were made.

## Set up

Follow the [quick start in the README](README.md#quick-start): Postgres in Docker, the backend
with [uv](https://docs.astral.sh/uv/), the frontend with npm. Use `uv` only for Python, and keep
`LLM_PROVIDER=mock` (the default) for development and tests. You never need an API key.

## Checks

Run the checks for whatever you changed before you open a pull request. CI runs them all (not the screenshots).

Backend (from `backend/`):

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy app
uv run python -m app.agents.register_doc --check
uv run pytest --cov=app --cov-report=      # whole app, measured once (as CI)
uv run coverage report --include=app/services/financial_math.py --fail-under=100   # the gate
uv run python -m app.evals --provider mock
```

Frontend (from `frontend/`):

```bash
npm run typecheck && npm run lint && npm run test && npm run build
npm run check:api
npm run e2e            # Playwright on its own crm_e2e database; run `npx playwright install chromium` once
npm run screenshots    # only when the UI in a README screenshot changed
```

## Conventions

- **A new route that takes an id** gets an entry in `backend/tests/test_access.py`, so the review
  of who may see it is written down.
- **End-to-end tests** find elements by role and name, never by CSS class or test id.
- **A new setting** goes into `.env.example`, `CLAUDE.md`, the README and SPEC section 8 in the
  same change.
- **An agent change** (card, prompt, data policy, approvals) means regenerating
  `docs/AGENT_REGISTER.md` with `uv run python -m app.agents.register_doc`.
- **An API change** means running `npm run generate:api` and committing both generated files.
- **Logs hold ids and counts only.** Never log document text, prompts, answers, emails typed at
  sign-in, passwords or tokens (CLAUDE.md, "Logging").
- **Synthetic data only.** No real bank, customer or person names anywhere: seed data, tests,
  screenshots, docs or commit messages.
- **A decision that changes how the system works** gets a new record in `docs/adr/`.
- **User-visible changes** get a line under `## [Unreleased]` in [`CHANGELOG.md`](CHANGELOG.md).

## Pull requests

- Keep each one focused on one change.
- All checks green. Never weaken a test or a control to make a check pass.
- Add before and after screenshots for UI changes.
- Say in the description what you ran.

Dependabot opens update PRs every week. The maintainer reviews and merges them by hand.

## Security scans

CI audits the locked dependencies on every pull request and on each push to `main`: pip-audit on
the Python runtime set and `npm audit --omit=dev --audit-level=high`. Either one failing fails the
`security` job and turns the pull request red; the audits of dev tools only report. A red check
does not stop the merge button by itself (no check is marked required), so treat it as blocking:
see "All checks green" above.
If a Python advisory has no fix yet, add `--ignore-vuln <ID>` in `.github/workflows/ci.yml` with
the reason and a date to look at it again. For npm, upgrade or add an `overrides` entry when a fixed
version exists; if none does, add a line to `.github/npm-audit-waivers.txt` (the GHSA id, a review
date and the reason). A waiver past its date fails the check. Never remove the step. CI also runs
every week, so a new advisory against an unchanged lockfile still turns up. CodeQL also runs on pull requests, on pushes to `main` and weekly.

## Releases (maintainer)

1. Move the `## [Unreleased]` lines of `CHANGELOG.md` under a new version heading and bump the
   version in `backend/pyproject.toml` and `frontend/package.json`. Three generated files carry
   the version too, so regenerate them in the same change: run `uv lock` in `backend/` (updates
   `uv.lock`, or `uv sync --locked` fails in CI and the release), `npm install --package-lock-only`
   in `frontend/` (updates `package-lock.json`), and `npm run generate:api` in `frontend/`
   (updates `openapi.json`, whose `info.version` comes from pyproject). All five files must show
   the same version; run the full check line before you merge.
2. Merge that to `main` and wait for CI to pass on the merge commit. If Dependabot has moved
   an action that `release.yml` uses since the last release, do a dry run first: Actions,
   Release, "Run workflow" on `main` (it refuses other branches). It runs every job, including
   the GHCR login and both image builds, but publishes nothing.
3. Tag that commit `vX.Y.Z` and push the tag. `release.yml` refuses a commit that is not on
   `main` or whose CI is not green.
4. After the first release only: make the `open-msme-crm-api` and `open-msme-crm-web` packages
   public on GHCR (a first push is private).

## Reporting a vulnerability

To report a vulnerability, do not open an issue. See [`SECURITY.md`](SECURITY.md).

## License

By contributing you agree that your work is released under the [Apache 2.0 license](LICENSE).
