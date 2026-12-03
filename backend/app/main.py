import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.agents import graphs  # noqa: F401  (importing registers the agent graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer
from app.agents.llm import check_llm_at_boot
from app.agents.runtime import ProposalInFlight, sweep_orphaned_runs, sweep_periodically
from app.api.routes import (
    accounts,
    agents,
    auth,
    collateral,
    copilot,
    covenants,
    deals,
    dev,
    documents,
    ews,
    governance,
    portfolio,
    proposals,
    renewals,
    screening,
    system,
    tasks,
)
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, log_event
from app.core.middleware import RequestContextMiddleware, SecurityHeadersMiddleware
from app.core.version import app_version
from app.db.session import dispose_engine
from app.services.agent_controls import AgentPaused
from app.services.login_throttle import LoginThrottle

logger = logging.getLogger("app.main")

# Under /api, so the docs work through the Vite proxy and the demo's nginx as well as on :8000.
DOCS_URL = "/api/docs"
REDOC_URL = "/api/redoc"
OPENAPI_URL = "/api/openapi.json"
OAUTH2_REDIRECT_URL = f"{DOCS_URL}/oauth2-redirect"

DESCRIPTION = """\
An agentic CRM for MSME corporate banking. Agents draft and propose; every change they propose
waits for a person to approve it.

- **Synthetic data only.** Every company, person and figure is made up.
- **Sign-in** sets an HttpOnly session cookie (`POST /api/auth/login`); send it with each call.
- **Mock LLM by default** (`LLM_PROVIDER=mock`): the real graphs run with fixed model answers.
- The full specification is `SPEC.md` in the repository.
"""

# In the order the docs show them. One plain sentence each.
OPENAPI_TAGS: list[dict[str, str]] = [
    {"name": "system", "description": "Liveness, readiness, app info and audit chain checks."},
    {"name": "auth", "description": "Sign in and out, the current session, persona switching."},
    {
        "name": "accounts",
        "description": "Account 360: companies, facilities, financials, documents, interactions.",
    },
    {"name": "deals", "description": "The pipeline: deals, stages, credit decisions and booking."},
    {"name": "documents", "description": "Upload documents and run the KYB check on them."},
    {"name": "tasks", "description": "Tasks for RMs and reviewers."},
    {
        "name": "agents",
        "description": (
            "Agent runs, their live trace stream, approvals and the kill switch. Every state "
            "change waits for a person: see `POST /api/approvals/{approval_id}/resolve`."
        ),
    },
    {"name": "risk", "description": "Early-warning signals and the portfolio scan."},
    {
        "name": "proposals",
        "description": (
            "A person asks for a change; a proposal run gathers the evidence and the change "
            "waits for approval (by someone other than the requester for four-eyes actions)."
        ),
    },
    {"name": "screening", "description": "Owner screening against a fictional test list."},
    {"name": "collateral", "description": "Collateral, valuations and loan-to-value."},
    {
        "name": "covenants",
        "description": "Covenants and their tests. A waiver is asked for as a proposal.",
    },
    {"name": "renewals", "description": "Reviews and renewals coming due, and recording a review."},
    {
        "name": "portfolio",
        "description": "Concentration by industry, country, product and obligor.",
    },
    {"name": "governance", "description": "Approval rates, guard warnings and model usage."},
    {"name": "dev", "description": "Development-mode helpers for the demo. Off in production."},
]


def _operation_id(route: APIRoute) -> str:
    # Stable, readable names in the generated TypeScript client.
    return route.name


async def agent_paused(_: Request, exc: Exception) -> JSONResponse:
    """The kill switch, raised by `runtime.create_run` from any route that starts an agent."""
    return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_503_SERVICE_UNAVAILABLE)


async def proposal_in_flight(_: Request, exc: Exception) -> JSONResponse:
    """A second proposal for a subject while one is still live (`runtime.create_run`)."""
    return JSONResponse({"detail": str(exc)}, status_code=status.HTTP_409_CONFLICT)


async def fail_orphaned_runs() -> None:
    """Runs left RUNNING by a process that stopped mid-run end FAILED, so their subjects can be
    proposed again (`runtime.fail_stale_runs`; starting a proposal also does this for its own
    subject). Only runs untouched for `STALE_RUN_AFTER`, so another worker's live runs stay.
    Repeated every `runtime.SWEEP_EVERY` while the app runs (`lifespan`), so a run orphaned by a
    crash just before this restart, too fresh to sweep now, is still ended."""
    await sweep_orphaned_runs()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # First, before any connection: a misconfigured LLM stops the app here, with a message naming
    # the setting or package, rather than failing the first agent run.
    check_llm_at_boot()
    s = get_settings()
    await open_checkpointer(s.checkpoint_database_url)
    await fail_orphaned_runs()
    sweeper = asyncio.create_task(sweep_periodically())
    log_event(
        logger,
        logging.INFO,
        "app.started",
        version=app.version,
        environment=s.environment,
        llm_provider=s.llm_provider,
    )
    try:
        yield
    finally:
        sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper
        await close_checkpointer()
        await dispose_engine()


def login_throttle(s: Settings) -> LoginThrottle | None:
    if not s.login_throttle_enabled:
        return None
    return LoginThrottle(
        max_per_email=s.login_max_failures_per_email,
        max_per_ip=s.login_max_failures_per_ip,
        window_s=s.login_failure_window_seconds,
        lockout_s=s.login_lockout_seconds,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    """The app. `settings` replaces `get_settings()` for what is built here (the logging, the
    login throttle, the headers); tests pass it. Each app has its own throttle counts."""
    s = settings or get_settings()
    configure_logging(s)
    app = FastAPI(
        title="Open MSME CRM",
        # Never the GIT_SHA: the committed frontend/openapi.json would change with the build.
        version=app_version(),
        description=DESCRIPTION,
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
        generate_unique_id_function=_operation_id,
        docs_url=DOCS_URL,
        redoc_url=REDOC_URL,
        openapi_url=OPENAPI_URL,
        swagger_ui_oauth2_redirect_url=OAUTH2_REDIRECT_URL,
    )
    app.state.login_throttle = login_throttle(s)
    # The last one added runs first. The security headers wrap everything, so every answer
    # carries them: the CORS preflight and the 500 `RequestContextMiddleware` sends for an
    # unhandled exception included. Inside them, the request id and its log line wrap the rest.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        SecurityHeadersMiddleware,
        hsts=s.cookie_secure,
        docs_paths=frozenset({DOCS_URL, OAUTH2_REDIRECT_URL, REDOC_URL}),
    )
    app.add_exception_handler(AgentPaused, agent_paused)
    app.add_exception_handler(ProposalInFlight, proposal_in_flight)
    for module in (
        system,
        auth,
        accounts,
        deals,
        documents,
        tasks,
        agents,
        copilot,
        ews,
        governance,
        proposals,
        screening,
        collateral,
        covenants,
        renewals,
        portfolio,
        dev,
    ):
        app.include_router(module.router)
    return app


app = create_app()
