from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text

from app.agents import runtime
from app.api.deps import OptionalUser, SessionDep, require_roles
from app.core.config import get_settings
from app.models import User
from app.models.enums import Role
from app.schemas.common import AgentPauseNotice, AgentPauseState, AppInfo, AuditChainOut
from app.services import agent_controls, audit
from app.services.agent_controls import GLOBAL

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/health")
async def health(session: SessionDep) -> dict[str, str]:
    await session.execute(text("SELECT 1"))
    return {"status": "ok"}


@router.get("/info", response_model=AppInfo)
async def info(session: SessionDep, user: OptionalUser) -> AppInfo:
    """Public (the sign-in page reads it), so the pause notices carry no names of staff, and the
    admins' free-text reasons only go to signed-in users: a reason may name a customer or a
    colleague. Signed out, each pause is its scope, title and time, and `blocked` says only what
    is paused."""
    s = get_settings()
    signed_in = user is not None
    paused = await agent_controls.active(session)
    return AppInfo(
        environment=s.environment,
        llm_provider=s.llm_provider,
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
