"""Development-only demo helpers: start the demo over, and see how far the README tour got.

The routes in `app/api/routes/dev.py` answer 404 outside development; nothing here checks that.
"""

import uuid

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.checkpointer import clear_checkpoints
from app.agents.graphs import briefing, ews
from app.db.seed import seed
from app.db.session import get_sessionmaker
from app.models import AgentRun, ApprovalItem, User
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus
from app.schemas.common import TourStatus
from app.services import audit

APPROVED = (ApprovalStatus.APPROVED, ApprovalStatus.EDITED_AND_APPROVED)


class ResetBusy(Exception):
    """An agent run is still going, or another transaction held a table lock for too long."""


async def wipe_public_tables(session: AsyncSession) -> None:
    """Empty every application table, keeping the schema and `alembic_version`.

    The audit trail blocks TRUNCATE with a trigger. It is switched off and back on inside this
    one transaction, under the ACCESS EXCLUSIVE lock TRUNCATE takes anyway, so no other
    transaction ever sees it disabled and normal UPDATE/DELETE/TRUNCATE stay blocked.
    """
    await session.execute(text("SET LOCAL lock_timeout = '10s'"))
    names = (
        await session.scalars(
            text(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                " AND tablename <> 'alembic_version' ORDER BY tablename"
            )
        )
    ).all()
    tables = ", ".join(f'public."{n}"' for n in names)
    try:
        await session.execute(
            text("ALTER TABLE public.audit_events DISABLE TRIGGER audit_events_no_truncate")
        )
        await session.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
        await session.execute(
            text("ALTER TABLE public.audit_events ENABLE TRIGGER audit_events_no_truncate")
        )
    except Exception as e:
        await session.rollback()
        if "lock timeout" in str(e).lower():
            raise ResetBusy from e
        raise
    await session.commit()


async def reset_demo(session: AsyncSession, user_id: uuid.UUID) -> User:
    """Wipe all data and agent threads, then seed again, without migrations. Seed users have
    fixed ids, so the caller's session cookie stays valid; returns the caller, freshly loaded.

    Refuses (ResetBusy) while any run is still RUNNING: wiping under it would crash it midway
    and leave its LangGraph thread behind. Runs waiting for approval are idle and safe to wipe.
    """
    if await session.scalar(select(exists().where(AgentRun.status == AgentRunStatus.RUNNING))):
        raise ResetBusy
    await wipe_public_tables(session)
    await clear_checkpoints()
    async with get_sessionmaker()() as fresh:
        await seed(fresh)
        user = await fresh.get(User, user_id)
        if user is None:  # the caller was not a seed user; the reset itself still happened
            raise LookupError("You are not a seeded user; sign in again")
        # The new trail starts by saying who started it over.
        await audit.record(fresh, action="dev.reset", entity_type="system", actor_user_id=user_id)
        await fresh.commit()
    return user


async def tour_status(session: AsyncSession) -> TourStatus:
    """Which steps of the README's five-minute tour have happened, across all personas."""

    async def run_exists(agent: str) -> bool:
        return bool(await session.scalar(select(exists().where(AgentRun.agent_name == agent))))

    async def approval_exists(action: ActionType, statuses: tuple[ApprovalStatus, ...]) -> bool:
        return bool(
            await session.scalar(
                select(
                    exists().where(
                        ApprovalItem.action_type == action, ApprovalItem.status.in_(statuses)
                    )
                )
            )
        )

    # Step 2 is done once an escalation was approved and none still waits.
    escalations = await approval_exists(
        ActionType.ESCALATE_EWS, APPROVED
    ) and not await approval_exists(ActionType.ESCALATE_EWS, (ApprovalStatus.PENDING,))
    return TourStatus(
        scan_run=await run_exists(ews.SCAN),
        escalations_resolved=escalations,
        cam_approved=await approval_exists(ActionType.SUBMIT_CAM, APPROVED),
        kyb_approved=await approval_exists(ActionType.UPDATE_KYB_RECORD, APPROVED),
        briefing_run=await run_exists(briefing.AGENT),
    )
