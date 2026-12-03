"""A credit memo run a stopped process left RUNNING (killed between the approval and its applier)
doesn't hold its deal: the amount can change, a new memo can start (which sweeps the orphan and
records its approved item as never applied), and the app sweeps orphans while it runs, not only
when it starts."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.agents.graphs import cam
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.main import create_app
from app.models import AgentControl, AgentRun, ApprovalItem, AuditEvent, Deal
from app.models.base import utcnow
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus, DealStage, Product
from tests.conftest import login

FALCON = sid("company", "falcon-steel")  # one of the RM's accounts
RM = sid("user", "rm")
CREDIT_OFFICER = sid("user", "credit")


@pytest.fixture(autouse=True)
async def lift_pauses() -> AsyncIterator[None]:
    yield
    async with get_sessionmaker()() as s:
        await s.execute(update(AgentControl).values(paused=False))
        await s.commit()


@pytest.fixture
async def deal_with_memo_run(
    session: AsyncSession,
) -> AsyncIterator[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
    """A deal in underwriting whose memo run was approved and then left RUNNING, untouched for
    longer than STALE_RUN_AFTER. Yields (deal, run, approved item)."""
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=5)
    deal = Deal(
        id=uuid.uuid4(),
        company_id=FALCON,
        owner_id=RM,
        title="Orphaned memo deal",
        product=Product.TERM_LOAN,
        stage=DealStage.CREDIT_UNDERWRITING,
        requested_amount=Decimal("1000.00"),
        probability_pct=40,
    )
    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"{cam.AGENT}:{uuid.uuid4()}",
        agent_name=cam.AGENT,
        triggered_by_id=RM,
        company_id=FALCON,
        deal_id=deal.id,
        status=AgentRunStatus.RUNNING,
        trace=[],
        created_at=old,
        updated_at=old,
    )
    item = ApprovalItem(
        id=uuid.uuid4(),
        agent_run_id=run.id,
        thread_id=run.thread_id,
        idempotency_key=f"{run.thread_id}:SUBMIT_CAM",
        action_type=ActionType.SUBMIT_CAM,
        proposed_payload={"deal_id": str(deal.id)},
        status=ApprovalStatus.APPROVED,
        initiator_id=RM,
        reviewer_id=CREDIT_OFFICER,
        resolved_at=old,
    )
    ids = (deal.id, run.id, item.id)
    session.add(deal)
    await session.flush()
    session.add(run)
    await session.flush()
    session.add(item)
    await session.commit()
    try:
        yield ids
    finally:
        await session.rollback()
        await session.execute(delete(AgentRun).where(AgentRun.deal_id == ids[0]))
        await session.execute(delete(Deal).where(Deal.id == ids[0]))
        await session.commit()


async def test_an_orphaned_memo_run_does_not_lock_the_amount(
    client: AsyncClient,
    session: AsyncSession,
    deal_with_memo_run: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    deal_id, run_id, _ = deal_with_memo_run
    await login(client, "rm@demo.local")
    r = await client.patch(f"/api/deals/{deal_id}", json={"requested_amount": "2000.00"})
    assert r.status_code == 200, r.text
    assert Decimal(str(r.json()["requested_amount"])) == Decimal("2000")

    # A live memo run (touched just now) still locks it.
    await session.execute(update(AgentRun).where(AgentRun.id == run_id).values(updated_at=utcnow()))
    await session.commit()
    r = await client.patch(f"/api/deals/{deal_id}", json={"requested_amount": "3000.00"})
    assert r.status_code == 409 and "being drafted" in r.json()["detail"]


async def test_starting_a_memo_sweeps_the_deals_orphaned_run(
    client: AsyncClient,
    session: AsyncSession,
    deal_with_memo_run: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    deal_id, run_id, item_id = deal_with_memo_run
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as a:
        await login(a, "admin@demo.local")
        r = await a.post(
            "/api/agents/controls/pause", json={"agent_name": cam.AGENT, "reason": "Hold"}
        )
        assert r.status_code == 200, r.text
    await login(client, "rm@demo.local")
    # The orphan no longer counts as a memo in progress: the start gets past the busy check and
    # stops only at the kill switch (paused here so no real memo run starts).
    r = await client.post(f"/api/agents/cam/{deal_id}")
    assert r.status_code == 503, r.text
    # The sweep was committed though the start was refused.
    session.expire_all()
    run = await session.get(AgentRun, run_id)
    assert run is not None and run.status == AgentRunStatus.FAILED
    assert run.trace[-1]["error"] == runtime.ORPHANED
    failed = await session.scalar(
        select(AuditEvent.seq).where(
            AuditEvent.action == runtime.APPLY_FAILED_EVENT,
            AuditEvent.entity_type == "approval_item",
            AuditEvent.entity_id == str(item_id),
        )
    )
    assert failed is not None


async def test_the_sweep_runs_while_the_app_runs(
    session: AsyncSession,
    deal_with_memo_run: tuple[uuid.UUID, uuid.UUID, uuid.UUID],
) -> None:
    _, run_id, item_id = deal_with_memo_run
    task = asyncio.create_task(runtime.sweep_periodically(timedelta(milliseconds=50)))
    status = None
    try:
        for _ in range(100):
            await asyncio.sleep(0.05)
            session.expire_all()
            status = await session.scalar(select(AgentRun.status).where(AgentRun.id == run_id))
            if status == AgentRunStatus.FAILED:
                break
        assert status == AgentRunStatus.FAILED
        await session.commit()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    failed = await session.scalar(
        select(AuditEvent.seq).where(
            AuditEvent.action == runtime.APPLY_FAILED_EVENT,
            AuditEvent.entity_id == str(item_id),
        )
    )
    assert failed is not None
