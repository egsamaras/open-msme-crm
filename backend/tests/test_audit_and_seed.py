import pytest
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.seed import seed
from app.models import AuditEvent, Company, Contact, FacilityUtilization, FinancialSnapshot
from app.services import audit


async def test_chain_verifies_after_appends(session: AsyncSession) -> None:
    for i in range(3):
        await audit.record(
            session,
            action="test.event",
            entity_type="test",
            entity_id=str(i),
            payload={"n": i, "amount": "12.50"},
        )
    await session.commit()
    result = await audit.verify_chain(session)
    assert result.ok
    assert result.events_checked >= 3


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE audit_events SET action = 'x'",
        "DELETE FROM audit_events",
        "TRUNCATE audit_events",
    ],
)
async def test_audit_events_are_append_only(session: AsyncSession, statement: str) -> None:
    await audit.record(session, action="test.event", entity_type="test")
    await session.commit()
    with pytest.raises(DBAPIError, match="append-only"):
        await session.execute(text(statement))
    await session.rollback()


async def test_verify_detects_tampering(session: AsyncSession) -> None:
    """Bypass the trigger (as the table owner would have to) and check the chain catches it."""
    await audit.record(session, action="test.event", entity_type="test", payload={"v": 1})
    await session.commit()
    try:
        await session.execute(text("ALTER TABLE audit_events DISABLE TRIGGER USER"))
        await session.execute(
            text(
                "UPDATE audit_events SET payload = '{\"v\": 2}' "
                "WHERE seq = (SELECT max(seq) FROM audit_events)"
            )
        )
        result = await audit.verify_chain(session)
        assert not result.ok
        assert result.first_bad_seq is not None
    finally:
        await session.rollback()  # undoes the tamper and re-enables the trigger
    assert (await audit.verify_chain(session)).ok


async def test_seed_is_idempotent(session: AsyncSession) -> None:
    async def counts() -> tuple[int | None, ...]:
        return tuple(
            [
                await session.scalar(select(func.count()).select_from(model))
                for model in (Company, FinancialSnapshot, FacilityUtilization, AuditEvent)
            ]
        )

    before = await counts()
    await seed(session)
    assert await counts() == before


async def test_a_reseed_leaves_one_open_watchlist_review_task(session: AsyncSession) -> None:
    """Re-seeding on a later day moves Nakheel Dates' review date; the seeded review task has a
    fixed id (its due date moves with it), and any other open review task on the account (an
    earlier seed's, under the old date-derived id, or one a recorded review opened) is closed."""
    import uuid
    from datetime import UTC, datetime, timedelta

    from app.db.seed import WATCHLIST_PLANT, WATCHLIST_REVIEW_TASK, sid
    from app.models import Task
    from app.models.enums import TaskSource, TaskStatus

    nakheel = sid("company", WATCHLIST_PLANT)
    today = datetime.now(UTC).date()
    stale = Task(
        id=uuid.uuid4(),
        company_id=nakheel,
        title="Watchlist review: Nakheel Dates (Watch)",
        due_date=today - timedelta(days=3),
        status=TaskStatus.OPEN,
        source=TaskSource.AGENT,
    )
    stale_id = stale.id
    session.add(stale)
    await session.commit()
    try:
        await seed(session)
        session.expire_all()
        open_ids = list(
            await session.scalars(
                select(Task.id).where(
                    Task.company_id == nakheel,
                    Task.status == TaskStatus.OPEN,
                    Task.title.startswith("Watchlist review:"),
                )
            )
        )
        assert open_ids == [WATCHLIST_REVIEW_TASK]
        seeded = await session.get(Task, WATCHLIST_REVIEW_TASK)
        assert seeded is not None and seeded.due_date == today + timedelta(days=10)
    finally:
        await session.execute(delete(Task).where(Task.id == stale_id))
        await session.commit()


async def test_each_company_has_two_different_contacts(session: AsyncSession) -> None:
    rows = (await session.execute(select(Contact.company_id, Contact.full_name))).all()
    by_company: dict[object, list[str]] = {}
    for company_id, name in rows:
        by_company.setdefault(company_id, []).append(name)
    assert by_company and all(len(set(names)) == len(names) == 2 for names in by_company.values())
