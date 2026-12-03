"""An early-warning escalation whose alerts were resolved while it waited (an approved covenant
waiver resolves the breach alerts it covers) escalates nothing: approving is refused, the applier
skips and opens no tasks, and an escalation applied at the same moment as a waiver never writes a
resolved alert back to INVESTIGATING."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.actions import ACTIONS
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.models import ApprovalItem, EarlyWarningSignal, Task
from app.models.base import utcnow
from app.models.enums import ActionType, ApprovalStatus, EwsStatus, EwsTrigger, Severity
from app.services import covenants
from app.services.outcomes import describe
from app.services.preconditions import approve_blockers

COMPANY = sid("company", "tide-print")
CREDIT_OFFICER = sid("user", "credit")


@pytest.fixture
async def breach_alerts(session: AsyncSession) -> AsyncIterator[list[uuid.UUID]]:
    """Two open HIGH covenant breach alerts on one account."""
    rows = [
        EarlyWarningSignal(
            id=uuid.uuid4(),
            company_id=COMPANY,
            trigger=EwsTrigger.COVENANT_BREACH,
            severity=Severity.HIGH,
            status=EwsStatus.OPEN,
            metrics={"source_record_ids": [str(uuid.uuid4())]},
            detected_at=utcnow() - timedelta(days=n + 1),
        )
        for n in range(2)
    ]
    ids = [r.id for r in rows]
    session.add_all(rows)
    await session.commit()
    try:
        yield ids
    finally:
        await session.rollback()
        await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id.in_(ids)))
        await session.commit()


def _item(signal_ids: list[uuid.UUID]) -> ApprovalItem:
    return ApprovalItem(
        id=uuid.uuid4(),
        action_type=ActionType.ESCALATE_EWS,
        status=ApprovalStatus.PENDING,
        proposed_payload={
            "company_id": str(COMPANY),
            "signal_ids": [str(s) for s in signal_ids],
            "summary": "Covenant breached at the latest test; refer to credit.",
            "rm_task_title": "Call the client about the covenant breach",
        },
        reviewer_id=CREDIT_OFFICER,
    )


async def _resolve(session: AsyncSession, ids: list[uuid.UUID]) -> None:
    await session.execute(
        update(EarlyWarningSignal)
        .where(EarlyWarningSignal.id.in_(ids))
        .values(status=EwsStatus.RESOLVED, resolved_at=utcnow())
    )


async def _tasks(session: AsyncSession) -> set[str]:
    return set(await session.scalars(select(Task.title).where(Task.company_id == COMPANY)))


async def test_an_escalation_of_resolved_alerts_cannot_be_approved_and_applies_nothing(
    session: AsyncSession, breach_alerts: list[uuid.UUID]
) -> None:
    schema, apply = ACTIONS[ActionType.ESCALATE_EWS]
    item = _item(breach_alerts)
    assert (await approve_blockers(session, [item]))[item.id] is None

    # One resolved, one still open: it still escalates the open one.
    await _resolve(session, breach_alerts[:1])
    await session.commit()
    assert (await approve_blockers(session, [item]))[item.id] is None
    before = await _tasks(session)
    out = await apply(session, item, schema.model_validate(item.proposed_payload))
    assert out["signals_moved"] == [str(breach_alerts[1])]
    assert out["signals_investigating"] == [str(breach_alerts[1])]
    await session.rollback()

    # Both resolved (the waiver approved): nothing left to escalate.
    await _resolve(session, breach_alerts)
    await session.commit()
    reason = (await approve_blockers(session, [item]))[item.id]
    assert reason is not None and "resolved since" in reason and "reject" in reason
    out = await apply(session, item, schema.model_validate(item.proposed_payload))
    assert "skipped" in out and "resolved since" in out["skipped"]
    await session.flush()
    assert await _tasks(session) == before
    statuses = set(
        await session.scalars(
            select(EarlyWarningSignal.status).where(EarlyWarningSignal.id.in_(breach_alerts))
        )
    )
    assert statuses == {EwsStatus.RESOLVED}
    await session.rollback()
    line = describe(
        ActionType.ESCALATE_EWS,
        ApprovalStatus.APPROVED,
        out,
        reviewer_name=None,
        holders={},
    )
    assert line is not None and line.startswith("Nothing changed")


async def test_an_escalation_racing_a_waiver_does_not_reopen_a_waived_alert(
    breach_alerts: list[uuid.UUID],
) -> None:
    """The waiver applier holds the scan lock and resolves the alerts; the escalation applied at
    the same moment waits for it, then sees them resolved and skips."""
    schema, apply = ACTIONS[ActionType.ESCALATE_EWS]
    item = _item(breach_alerts)
    async with get_sessionmaker()() as waiver, get_sessionmaker()() as escalation:
        await covenants.lock_scan(waiver)
        # The escalation's session has seen the alerts OPEN before the waiver commits.
        seen = list(
            await escalation.scalars(
                select(EarlyWarningSignal).where(EarlyWarningSignal.id.in_(breach_alerts))
            )
        )
        assert {s.status for s in seen} == {EwsStatus.OPEN}

        async def escalate() -> dict[str, Any]:
            return await apply(escalation, item, schema.model_validate(item.proposed_payload))

        task = asyncio.create_task(escalate())
        await asyncio.sleep(0.3)
        assert not task.done()  # waiting on the scan lock
        await _resolve(waiver, breach_alerts)
        await waiver.commit()
        out = await asyncio.wait_for(task, timeout=10)
        assert "skipped" in out
        await escalation.commit()
    async with get_sessionmaker()() as check:
        statuses = set(
            await check.scalars(
                select(EarlyWarningSignal.status).where(EarlyWarningSignal.id.in_(breach_alerts))
            )
        )
        assert statuses == {EwsStatus.RESOLVED}
