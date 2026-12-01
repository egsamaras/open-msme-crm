"""Development-only demo controls: mock pacing, reset, tour status."""

import uuid

import pytest
from httpx import AsyncClient
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm, runtime
from app.agents.graphs import briefing, ews
from app.core.config import get_settings
from app.db.seed import seed, sid
from app.models import (
    AgentControl,
    AgentRun,
    ApprovalItem,
    AuditEvent,
    Company,
    FacilityUtilization,
    Task,
    User,
)
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus, Role
from tests.conftest import login

FALCON = sid("company", "falcon-steel")
SEED_MODELS = (Company, User, FacilityUtilization, Task)


class _Answer(BaseModel):
    text: str


@llm.mock_handler("test.paced")
def _paced(_: dict[str, object]) -> _Answer:
    return _Answer(text="ok")


async def _structured(provider: llm.MockProvider) -> llm.LLMResult:
    return await provider.structured(
        task="test.paced", system="", prompt="hi", schema=_Answer, context={}
    )


async def test_mock_waits_when_latency_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(llm.asyncio, "sleep", fake_sleep)
    result = await _structured(llm.MockProvider(latency_ms=700))
    assert waits == [0.7]
    assert result.output == _Answer(text="ok")

    waits.clear()
    await _structured(llm.MockProvider())
    assert waits == []  # the default answers at once


def test_latency_defaults_to_zero_and_reaches_the_mock() -> None:
    assert get_settings().mock_llm_latency_ms == 0
    s = get_settings().model_copy(update={"mock_llm_latency_ms": 250})
    provider = llm.build_provider(s)
    assert isinstance(provider, llm.MockProvider) and provider._latency_ms == 250


@pytest.mark.parametrize(("method", "url"), [("POST", "/api/dev/reset"), ("GET", "/api/dev/tour")])
async def test_dev_routes_are_hidden_outside_development(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, method: str, url: str
) -> None:
    await login(client, "rm@demo.local")
    monkeypatch.setattr(get_settings(), "environment", "test")
    assert (await client.request(method, url)).status_code == 404
    # Signed out too: the check runs before authentication, so nothing hints the route exists.
    client.cookies.clear()
    assert (await client.request(method, url)).status_code == 404


@pytest.mark.parametrize(("method", "url"), [("POST", "/api/dev/reset"), ("GET", "/api/dev/tour")])
async def test_dev_routes_need_a_signed_in_user(client: AsyncClient, method: str, url: str) -> None:
    assert (await client.request(method, url)).status_code == 401


async def _count(session: AsyncSession, model: type) -> int:
    return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _make_run(
    session: AsyncSession, agent: str, status: AgentRunStatus = AgentRunStatus.COMPLETED
) -> AgentRun:
    run = await runtime.create_run(session, agent_name=agent, user_id=None)
    run.status = status
    await session.commit()
    return run


async def _make_approval(
    session: AsyncSession, run: AgentRun, action: ActionType, status: ApprovalStatus
) -> None:
    session.add(
        ApprovalItem(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            thread_id=run.thread_id,
            idempotency_key=f"test-tour:{uuid.uuid4()}",
            action_type=action,
            proposed_payload={},
            status=status,
        )
    )
    await session.commit()


async def test_reset_wipes_activity_and_reseeds(client: AsyncClient, session: AsyncSession) -> None:
    await login(client, "rm@demo.local")
    started = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
    assert started.status_code == 202, started.text
    assert await _count(session, AgentRun) > 0
    assert await _count(session, ApprovalItem) > 0
    assert await _count(session, AuditEvent) > 0
    # A reset leaves agents running: it clears any pause (agent_controls is a public table).
    await session.merge(AgentControl(scope="*", paused=True, reason="Paused before the reset"))
    await session.commit()
    await session.rollback()  # an open transaction here would hold the reset's table locks

    r = await client.post("/api/dev/reset")
    assert r.status_code == 200, r.text
    assert r.json()["email"] == "rm@demo.local"

    session.expire_all()
    assert await _count(session, AgentRun) == 0
    assert await _count(session, ApprovalItem) == 0
    assert await _count(session, AgentControl) == 0
    assert (await client.get("/api/info")).json()["agents"]["paused"] == []
    # The new trail holds one event: who started the demo over. The chain verifies from there.
    events = list(await session.scalars(select(AuditEvent)))
    assert [(e.seq, e.action) for e in events] == [(1, "dev.reset")]

    after = [await _count(session, m) for m in SEED_MODELS]
    assert after[0] == 15
    await seed(session)  # idempotent: re-seeding finds exactly the seed's rows already there
    assert [await _count(session, m) for m in SEED_MODELS] == after

    # Seed users keep their ids, so the session cookie still works.
    me = await client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["email"] == "rm@demo.local"
    # And the cleared checkpointer accepts new threads.
    again = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
    assert again.status_code == 202, again.text
    run = (await client.get(f"/api/agent-runs/{again.json()['id']}")).json()
    assert run["status"] == "AWAITING_APPROVAL"


async def test_tour_status_follows_the_readme_steps(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    assert (await client.post("/api/dev/reset")).status_code == 200
    steps = ["scan_run", "escalations_resolved", "cam_approved", "kyb_approved", "briefing_run"]

    async def done() -> list[str]:
        r = await client.get("/api/dev/tour")
        assert r.status_code == 200, r.text
        body = r.json()
        assert list(body) == steps
        return [k for k, v in body.items() if v]

    assert await done() == []

    scan = await _make_run(session, ews.SCAN)
    assert await done() == ["scan_run"]

    # Escalations: one approved and none still waiting. A rejection alone doesn't count.
    await _make_approval(session, scan, ActionType.ESCALATE_EWS, ApprovalStatus.REJECTED)
    assert await done() == ["scan_run"]
    await _make_approval(session, scan, ActionType.ESCALATE_EWS, ApprovalStatus.APPROVED)
    await _make_approval(session, scan, ActionType.ESCALATE_EWS, ApprovalStatus.PENDING)
    assert await done() == ["scan_run"]  # the second one still waits
    pending = await session.scalar(
        select(ApprovalItem).where(ApprovalItem.status == ApprovalStatus.PENDING)
    )
    assert pending is not None
    pending.status = ApprovalStatus.REJECTED
    await session.commit()
    assert await done() == ["scan_run", "escalations_resolved"]

    # The credit memo has to be approved, not just decided.
    cam = await _make_run(session, "cam_draft")
    await _make_approval(session, cam, ActionType.SUBMIT_CAM, ApprovalStatus.REJECTED)
    assert "cam_approved" not in await done()
    await _make_approval(session, cam, ActionType.SUBMIT_CAM, ApprovalStatus.EDITED_AND_APPROVED)
    assert "cam_approved" in await done()

    kyb = await _make_run(session, "kyb_intake")
    await _make_approval(session, kyb, ActionType.UPDATE_KYB_RECORD, ApprovalStatus.REJECTED)
    assert "kyb_approved" not in await done()  # approved, not just decided
    await _make_approval(session, kyb, ActionType.UPDATE_KYB_RECORD, ApprovalStatus.APPROVED)
    await _make_run(session, briefing.AGENT)
    assert await done() == steps

    # Start over for the test files that follow.
    assert (await client.post("/api/dev/reset")).status_code == 200
    assert await done() == []


async def test_reset_refuses_while_a_run_is_still_running(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    run = await _make_run(session, "briefing", AgentRunStatus.RUNNING)
    r = await client.post("/api/dev/reset")
    assert r.status_code == 409 and "still running" in r.json()["detail"]
    assert await session.get(AgentRun, run.id) is not None  # nothing was wiped

    run.status = AgentRunStatus.FAILED
    await session.commit()
    await session.rollback()  # release locks before the reset truncates
    assert (await client.post("/api/dev/reset")).status_code == 200


async def test_reset_by_a_user_the_seed_does_not_know_answers_401(
    client: AsyncClient, session: AsyncSession
) -> None:
    from app.core.security import hash_password

    stranger = User(
        id=uuid.uuid4(),
        email="stranger@demo.local",
        full_name="Test Stranger",
        role=Role.ADMIN,
        password_hash=hash_password("pw-for-test"),
        is_active=True,
    )
    stranger_id = stranger.id
    session.add(stranger)
    await session.commit()
    await session.rollback()
    r = await client.post(
        "/api/auth/login", json={"email": "stranger@demo.local", "password": "pw-for-test"}
    )
    assert r.status_code == 200, r.text
    r = await client.post("/api/dev/reset")
    assert r.status_code == 401, r.text
    # The reset itself happened: the seed is back and the stranger is gone.
    session.expire_all()
    assert await session.get(User, stranger_id) is None
    assert await _count(session, Company) == 15
