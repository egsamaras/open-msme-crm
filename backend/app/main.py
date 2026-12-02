import asyncio
import contextlib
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
from app.core.config import get_settings
from app.db.session import dispose_engine
from app.services.agent_controls import AgentPaused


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
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # First, before any connection: a misconfigured LLM stops the app here, with a message naming
    # the setting or package, rather than failing the first agent run.
    check_llm_at_boot()
    await open_checkpointer(get_settings().checkpoint_database_url)
    await fail_orphaned_runs()
    sweeper = asyncio.create_task(sweep_periodically())
    try:
        yield
    finally:
        sweeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sweeper
        await close_checkpointer()
        await dispose_engine()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="Open MSME CRM",
        version="0.1.0",
        lifespan=lifespan,
        generate_unique_id_function=_operation_id,
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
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
