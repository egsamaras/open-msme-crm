import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.agents import checkpointer, runtime
from app.agents.llm import public_model_name
from app.api.deps import OptionalUser, SessionDep, require_roles
from app.core.config import get_settings
from app.core.logging import log_event
from app.core.version import app_version
from app.db import migrations_state
from app.db.session import get_engine
from app.models import User
from app.models.enums import Role
from app.schemas.common import (
    AgentPauseNotice,
    AgentPauseState,
    AppInfo,
    AuditChainOut,
    ReadyCheck,
    ReadyOut,
)
from app.services import agent_controls, audit
from app.services.agent_controls import GLOBAL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["system"])

# Each readiness check gives up after this many seconds.
READY_TIMEOUT_SECONDS = 2.0


@router.get("/health", summary="Liveness: the process answers")
async def health() -> dict[str, str]:
    """Touches nothing else, the database included, so a database outage doesn't get the
    process restarted. Use `/api/ready` to know whether it can serve requests."""
    return {"status": "ok"}


async def _database() -> str | None:
    async with get_engine().connect() as conn:
        await conn.execute(text("SELECT 1"))
    return None


async def _checkpointer() -> str | None:
    await checkpointer.ping(wait_seconds=READY_TIMEOUT_SECONDS)
    return None


# Alembic's table of applied revisions.
VERSION_TABLE = "alembic_version"
UNDEFINED_TABLE = "42P01"  # Postgres's SQLSTATE for a missing table


def _undefined_table(e: ProgrammingError) -> bool:
    return getattr(e.orig, "sqlstate", None) == UNDEFINED_TABLE


async def _migrations() -> str | None:
    """None when the database is at the code's migration heads. A database never migrated (no
    revision table) is reported like an empty one, as having no revision."""
    try:
        async with get_engine().connect() as conn:
            found = frozenset(
                (await conn.scalars(text(f"SELECT version_num FROM {VERSION_TABLE}"))).all()
            )
    except ProgrammingError as e:
        if not _undefined_table(e):
            raise
        found = frozenset()
    expected = migrations_state.expected_heads()
    if found == expected:
        return None
    return (
        f"database at {'+'.join(sorted(found)) or 'no revision'}, "
        f"code expects {'+'.join(sorted(expected))}"
    )


async def _check(probe: Callable[[], Awaitable[str | None]]) -> ReadyCheck:
    """One check, timed. A failure is described by a fixed phrase or the exception's class name,
    never its message: a connection error's text can hold the database address and user."""
    started = time.perf_counter()
    detail: str | None
    try:
        detail = await asyncio.wait_for(probe(), READY_TIMEOUT_SECONDS)
    except TimeoutError:
        detail = "timed out"
    except checkpointer.CheckpointerNotOpened:
        detail = "not opened"
    except Exception as e:  # any failure means not ready
        detail = f"unreachable ({type(e).__name__})"
    ms = round((time.perf_counter() - started) * 1000)
    return ReadyCheck(ok=detail is None, ms=ms, detail=detail)


READY_CHECKS: dict[str, Callable[[], Awaitable[str | None]]] = {
    "database": _database,
    "checkpointer": _checkpointer,
    "migrations": _migrations,
}


@router.get(
    "/ready",
    response_model=ReadyOut,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ReadyOut}},
    summary="Readiness: database, checkpointer and migrations",
)
async def ready() -> ReadyOut | JSONResponse:
    """Readiness, for health checks and load balancers: the database answers, the LangGraph
    checkpointer's pool answers and the database is at the migrations this code expects. The
    checks run at once, each limited to 2 seconds. 503 with the same body when one fails. No
    sign-in."""
    results = await asyncio.gather(*(_check(probe) for probe in READY_CHECKS.values()))
    checks = dict(zip(READY_CHECKS, results, strict=True))
    if all(c.ok for c in results):
        return ReadyOut(status="ready", checks=checks)
    body = ReadyOut(status="not_ready", checks=checks)
    # Health checks and probe events keep only the status code, so the reason goes in the logs
    # too. Each detail is a fixed phrase or an exception's class name: safe to log.
    log_event(
        logger,
        logging.WARNING,
        "ready.failed",
        failed={name: c.detail for name, c in checks.items() if not c.ok},
    )
    return JSONResponse(body.model_dump(), status_code=status.HTTP_503_SERVICE_UNAVAILABLE)


def _model_shown(provider: str, model: str, signed_in: bool) -> str | None:
    """The model name /api/info reports: none in mock and replay mode (no model is called) or
    to a signed-out caller, and never a local path (a vLLM model is named by the path it was
    loaded from, with a home folder and the OS user name in it), only its last part."""
    if not signed_in or provider in ("mock", "replay"):
        return None
    return public_model_name(model)


@router.get("/info", response_model=AppInfo)
async def info(session: SessionDep, user: OptionalUser) -> AppInfo:
    """Public (the sign-in page reads it), so the pause notices carry no names of staff, and the
    admins' free-text reasons only go to signed-in users: a reason may name a customer or a
    colleague. Signed out, each pause is its scope, title and time, and `blocked` says only what
    is paused; the model name goes to signed-in users only, and never as a local path."""
    s = get_settings()
    signed_in = user is not None
    paused = await agent_controls.active(session)
    return AppInfo(
        version=app_version(),
        git_sha=s.git_sha[:12] if s.git_sha else None,
        environment=s.environment,
        llm_provider=s.llm_provider,
        llm_model=_model_shown(s.llm_provider, s.llm_model, signed_in),
        dev_persona_switch=s.is_dev,
        default_currency=s.default_currency,
        agents=AgentPauseState(
            paused=[
                AgentPauseNotice(
                    agent_name=None if c.scope == GLOBAL else c.scope,
                    title=agent_controls.title(c.scope),
                    reason=c.reason if signed_in else None,
                    paused_at=c.changed_at,
                )
                for c in sorted(paused.values(), key=lambda c: (c.scope != GLOBAL, c.scope))
            ],
            blocked=await runtime.start_blockers(session, with_reason=signed_in),
        ),
    )


@router.get("/audit/verify", response_model=AuditChainOut)
async def verify_audit_chain(
    session: SessionDep,
    _: Annotated[User, Depends(require_roles(Role.COMPLIANCE))],
) -> AuditChainOut:
    result = await audit.verify_chain(session)
    return AuditChainOut(
        ok=result.ok, events_checked=result.events_checked, first_bad_seq=result.first_bad_seq
    )
