from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from app.agents import graphs  # noqa: F401  (importing registers the agent graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer
from app.agents.llm import check_llm_at_boot
from app.api.routes import (
    accounts,
    agents,
    auth,
    copilot,
    deals,
    dev,
    documents,
    ews,
    governance,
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


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    # First, before any connection: a misconfigured LLM stops the app here, with a message naming
    # the setting or package, rather than failing the first agent run.
    check_llm_at_boot()
    await open_checkpointer(get_settings().checkpoint_database_url)
    try:
        yield
    finally:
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
        dev,
    ):
        app.include_router(module.router)
    return app


app = create_app()
