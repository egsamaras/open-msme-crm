"""The agent kill switch: admin-only pause and resume, audited, enforced at `runtime.create_run`
(503 on every start route, the cron job exits), approvals of a paused agent blocked (409) while
rejecting stays allowed, and /api/info reporting the state (SPEC 4.1, rule 12)."""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm, runtime
from app.agents.graphs import ews
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.jobs import ews_scan as ews_job
from app.main import create_app
from app.models import (
    AgentControl,
    AgentRun,
    AuditEvent,
    Deal,
    Document,
    EarlyWarningSignal,
    User,
)
from app.models.enums import AgentRunStatus, DealStage, DocumentType, EwsStatus, Product
from app.services import agent_controls
from app.services.agent_controls import AgentPaused
from app.services.wording import count
from tests.conftest import login

FALCON = sid("company", "falcon-steel")  # one of the RM's accounts


@pytest.fixture(autouse=True)
async def lift_pauses() -> AsyncIterator[None]:
    """Never leave an agent paused for the tests that follow, whatever happens here."""
    yield
    async with get_sessionmaker()() as s:
        await s.execute(update(AgentControl).values(paused=False))
        await s.commit()


@pytest.fixture
async def admin() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        await login(c, "admin@demo.local")
        yield c


async def _pause(admin: AsyncClient, agent: str | None, reason: str = "Model under review") -> Any:
    r = await admin.post("/api/agents/controls/pause", json={"agent_name": agent, "reason": reason})
    assert r.status_code == 200, r.text
    return r.json()


async def _resume(admin: AsyncClient, agent: str | None, reason: str = "Review done") -> Any:
    r = await admin.post(
        "/api/agents/controls/resume", json={"agent_name": agent, "reason": reason}
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _runs(session: AsyncSession, agent: str) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(AgentRun).where(AgentRun.agent_name == agent)
        )
        or 0
    )


# ---------- who may pull the switch ----------


@pytest.mark.parametrize("email", ["rm@demo.local", "credit@demo.local", "compliance@demo.local"])
@pytest.mark.parametrize("action", ["pause", "resume"])
async def test_only_an_admin_may_pause_or_resume(
    client: AsyncClient, email: str, action: str
) -> None:
    await login(client, email)
    body = {"agent_name": None, "reason": "Not my call"}
    assert (await client.post(f"/api/agents/controls/{action}", json=body)).status_code == 403


async def test_signed_out_callers_cannot_pause(client: AsyncClient) -> None:
    body = {"agent_name": None, "reason": "Anyone?"}
    assert (await client.post("/api/agents/controls/pause", json=body)).status_code == 401


@pytest.mark.parametrize("reason", ["", "  ", "no"])
async def test_a_pause_needs_a_reason(admin: AsyncClient, reason: str) -> None:
    r = await admin.post("/api/agents/controls/pause", json={"agent_name": None, "reason": reason})
    assert r.status_code == 422


async def test_unknown_agents_and_resuming_what_isnt_paused_are_refused(admin: AsyncClient) -> None:
    r = await admin.post(
        "/api/agents/controls/pause", json={"agent_name": "nope", "reason": "Typo test"}
    )
    assert r.status_code == 404
    r = await admin.post(
        "/api/agents/controls/resume", json={"agent_name": "briefing", "reason": "Was never on"}
    )
    assert r.status_code == 409 and r.json()["detail"] == "Pre-meeting briefing is not paused"
    r = await admin.post(
        "/api/agents/controls/resume", json={"agent_name": None, "reason": "Was never on"}
    )
    assert r.status_code == 409 and r.json()["detail"] == "The global pause is not on"


# ---------- audit and state ----------


async def test_pause_and_resume_are_audited_and_listed(
    admin: AsyncClient, session: AsyncSession
) -> None:
    out = await _pause(admin, "briefing", "  Prompt change pending sign-off  ")
    assert out["paused"] is True and out["agent_name"] == "briefing"
    assert out["reason"] == "Prompt change pending sign-off"
    assert out["changed_by_name"] == "Demo Admin" and out["title"] == "Pre-meeting briefing"
    await _resume(admin, "briefing", "Signed off")

    events = list(
        await session.scalars(
            select(AuditEvent)
            .where(AuditEvent.entity_type == "agent_control", AuditEvent.entity_id == "briefing")
            .order_by(AuditEvent.seq.desc())
            .limit(2)
        )
    )
    assert [(e.action, e.payload) for e in events] == [
        ("agent.resumed", {"scope": "briefing", "reason": "Signed off"}),
        ("agent.paused", {"scope": "briefing", "reason": "Prompt change pending sign-off"}),
    ]
    assert all(e.actor_user_id is not None for e in events)
    verify = await admin.get("/api/audit/verify")
    assert verify.json()["ok"] is True

    listed = (await admin.get("/api/agents/controls")).json()
    row = next(c for c in listed if c["agent_name"] == "briefing")
    assert row["paused"] is False and row["reason"] == "Signed off"


async def test_info_reports_the_pause_state_without_names(
    client: AsyncClient, admin: AsyncClient
) -> None:
    info = (await client.get("/api/info")).json()
    assert info["agents"] == {"paused": [], "blocked": {}}

    reason = "Outreach to Falcon Steel under review."  # free text may name a customer
    await _pause(admin, "ews_review", reason)
    await _pause(admin, None, "Incident 42")

    # Signed out (the sign-in page reads it): what is paused and when, never the reasons.
    info = (await client.get("/api/info")).json()
    paused = info["agents"]["paused"]
    assert [(p["agent_name"], p["title"], p["reason"]) for p in paused] == [
        (None, "All agents", None),
        ("ews_review", "Early-warning review", None),
    ]
    assert all(p["paused_at"] for p in paused)
    assert set(info["agents"]["blocked"]) == set(runtime.registry())
    assert info["agents"]["blocked"]["briefing"] == "All agents are paused"
    assert "Incident 42" not in str(info) and "Falcon" not in str(info)
    assert "Demo Admin" not in str(info)

    # Signed in: the reasons too, in the notices and in why each agent can't start.
    await login(client, "rm@demo.local")
    info = (await client.get("/api/info")).json()
    assert [p["reason"] for p in info["agents"]["paused"]] == ["Incident 42", reason]
    assert info["agents"]["blocked"]["briefing"] == "All agents are paused: Incident 42"
    assert "Demo Admin" not in str(info)

    await _resume(admin, None)
    blocked = (await client.get("/api/info")).json()["agents"]["blocked"]
    # The scan starts reviews, so pausing reviews blocks the scan too.
    assert blocked == {
        "ews_review": "Early-warning review is paused: Outreach to Falcon Steel under review",
        "ews_scan": (
            "Early-warning review is paused, and Portfolio scan starts it: "
            "Outreach to Falcon Steel under review"
        ),
    }
    assert (await client.post("/api/auth/logout")).status_code == 204
    client.cookies.clear()
    assert (await client.get("/api/info")).json()["agents"]["blocked"] == {
        "ews_review": "Early-warning review is paused",
        "ews_scan": "Early-warning review is paused, and Portfolio scan starts it",
    }


async def test_a_first_pause_of_a_scope_by_two_admins_at_once_both_succeed(
    session: AsyncSession,
) -> None:
    """The second waits for the first's row and updates it, instead of failing on the key."""
    admin_id = await session.scalar(select(User.id).where(User.email == "admin@demo.local"))
    assert admin_id is not None
    await session.execute(delete(AgentControl).where(AgentControl.scope == "*"))
    await session.commit()
    maker = get_sessionmaker()
    async with maker() as first, maker() as second:
        await agent_controls.set_paused(
            first, scope="*", paused=True, reason="Incident 42", user_id=admin_id
        )

        async def pause_again() -> AgentControl:
            control = await agent_controls.set_paused(
                second, scope="*", paused=True, reason="Incident 42, again", user_id=admin_id
            )
            await second.commit()
            return control

        racer = asyncio.create_task(pause_again())
        await asyncio.sleep(0.3)  # the second admin is now waiting on the first's new row
        assert not racer.done()
        await first.commit()
        control = await racer
    assert control.paused and control.reason == "Incident 42, again"
    session.expire_all()
    rows = list(await session.scalars(select(AgentControl).where(AgentControl.scope == "*")))
    assert [(r.paused, r.reason) for r in rows] == [(True, "Incident 42, again")]


async def test_resuming_a_scope_never_paused_inserts_nothing(admin: AsyncClient) -> None:
    async with get_sessionmaker()() as s:
        await s.execute(delete(AgentControl).where(AgentControl.scope == "kyb_intake"))
        await s.commit()
    r = await admin.post(
        "/api/agents/controls/resume", json={"agent_name": "kyb_intake", "reason": "Review done"}
    )
    assert r.status_code == 409
    async with get_sessionmaker()() as s:
        assert await s.get(AgentControl, "kyb_intake") is None


# ---------- every start route answers 503 ----------


async def test_every_start_route_answers_503_while_all_agents_are_paused(
    client: AsyncClient, admin: AsyncClient, session: AsyncSession
) -> None:
    deal = Deal(
        company_id=FALCON,
        title="Kill-switch test deal",
        product=Product.TERM_LOAN,
        stage=DealStage.CREDIT_UNDERWRITING,
        requested_amount=Decimal("100000.00"),
        probability_pct=50,
    )
    doc = Document(
        company_id=FALCON,
        doc_type=DocumentType.UBO_DECLARATION,
        file_name="ubo.txt",
        content_text="Beneficial owner declaration",
    )
    session.add_all([deal, doc])
    await session.commit()
    deal_id, doc_id = deal.id, doc.id
    before = int(await session.scalar(select(func.count()).select_from(AgentRun)) or 0)
    documents = int(await session.scalar(select(func.count()).select_from(Document)) or 0)
    try:
        await _pause(admin, None, "Incident 42")
        await login(client, "rm@demo.local")
        responses = [
            await client.post("/api/agents/ews-scan"),
            await client.post(f"/api/agents/briefing/{FALCON}"),
            await client.post(f"/api/agents/cam/{deal_id}"),
            await client.post(f"/api/documents/{doc_id}/check"),
            await client.post(
                "/api/documents/upload",
                data={"company_id": str(FALCON), "doc_type": "UBO_DECLARATION"},
                files={"file": ("ubo.txt", b"Beneficial owner declaration", "text/plain")},
            ),
            await client.post(f"/api/dev/agents/demo-followup/{FALCON}"),
        ]
        assert [r.status_code for r in responses] == [503] * 6
        assert {r.json()["detail"] for r in responses} == {"All agents are paused: Incident 42"}
        session.expire_all()
        assert int(await session.scalar(select(func.count()).select_from(AgentRun)) or 0) == before
        # The upload is rolled back with the refused start: no document left pending a check.
        assert (
            int(await session.scalar(select(func.count()).select_from(Document)) or 0) == documents
        )

        await _resume(admin, None)
        assert (await client.post(f"/api/agents/briefing/{FALCON}")).status_code == 202
    finally:
        await session.execute(delete(Document).where(Document.id == doc_id))
        await session.execute(delete(Deal).where(Deal.id == deal_id))
        await session.commit()


async def test_pausing_one_agent_blocks_only_it(client: AsyncClient, admin: AsyncClient) -> None:
    await _pause(admin, "briefing", "Prompt change pending sign-off")
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/agents/briefing/{FALCON}")
    assert r.status_code == 503
    assert r.json()["detail"] == "Pre-meeting briefing is paused: Prompt change pending sign-off"
    assert (await client.post(f"/api/dev/agents/demo-followup/{FALCON}")).status_code == 202


async def test_a_paused_review_blocks_the_scan(
    client: AsyncClient, admin: AsyncClient, session: AsyncSession
) -> None:
    scans = await _runs(session, "ews_scan")
    await _pause(admin, "ews_review", "Outreach wording under review")
    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    assert r.status_code == 503
    assert "Portfolio scan starts it" in r.json()["detail"]
    assert await _runs(session, "ews_scan") == scans


async def test_a_pause_landing_mid_scan_fails_it_before_it_writes(
    admin: AsyncClient, session: AsyncSession
) -> None:
    """Started before the pause, run after it: the scan fails at its first write."""
    run_id = (await runtime.create_run(session, agent_name="ews_scan", user_id=None)).id
    await session.commit()
    await _pause(admin, "ews_review", "Outreach wording under review")
    assert await runtime.execute(run_id, {}) == AgentRunStatus.FAILED
    session.expire_all()
    failed = await session.get(AgentRun, run_id)
    assert failed is not None
    nodes = [e.get("node") for e in failed.trace if e["type"] == "node"]
    assert nodes == ["scan_portfolio"]
    assert failed.trace[-1]["error"] == "AgentPaused"
    children = await session.scalar(
        select(func.count()).select_from(AgentRun).where(AgentRun.parent_run_id == run_id)
    )
    assert children == 0


async def test_a_pause_landing_after_the_scans_check_lets_it_start_every_review(
    admin: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past create_ews_records' pause check the scan is a run under way: a pause of the review
    that lands then doesn't fail fan_out, so no signal it wrote is left without its review. The
    reviews stop at approvals, which can't be applied while the review is paused."""
    open_before = {
        sig.id: sig.status
        for sig in await session.scalars(
            select(EarlyWarningSignal).where(EarlyWarningSignal.status != EwsStatus.RESOLVED)
        )
    }
    # Start from no open signals, so this scan writes new ones and flags their companies.
    if open_before:
        await session.execute(
            update(EarlyWarningSignal)
            .where(EarlyWarningSignal.id.in_(open_before))
            .values(status=EwsStatus.RESOLVED)
        )
    await session.commit()
    real_check = runtime.ensure_can_start
    checks: list[str] = []

    async def check_then_pause(s: AsyncSession, name: str) -> None:
        await real_check(s, name)
        checks.append(name)
        if name == "ews_scan" and len(checks) == 1:  # create_ews_records' check just passed
            await _pause(admin, "ews_review", "Outreach wording under review")

    run_id = (await runtime.create_run(session, agent_name="ews_scan", user_id=None)).id
    await session.commit()
    monkeypatch.setattr(runtime, "ensure_can_start", check_then_pause)
    try:
        assert await runtime.execute(run_id, {}) == AgentRunStatus.COMPLETED
        assert checks == ["ews_scan"]
        session.expire_all()
        done = await session.get(AgentRun, run_id)
        assert done is not None and done.result is not None
        new_signals = list(
            await session.scalars(
                select(EarlyWarningSignal).where(EarlyWarningSignal.id.not_in(open_before))
            )
        )
        assert new_signals and done.result["new_signals"] == len(new_signals)
        children = list(
            await session.scalars(select(AgentRun).where(AgentRun.parent_run_id == run_id))
        )
        reviews = [c for c in children if c.agent_name == "ews_review"]
        assert {c.company_id for c in reviews} == {sig.company_id for sig in new_signals}
        # Any watchlist proposal starts too (the check covered `proposal` as well).
        assert {c.agent_name for c in children} - {"proposal"} == {"ews_review"}
        # Still paused for everything new: neither the scan nor a review can start.
        with pytest.raises(AgentPaused):
            await real_check(session, "ews_scan")
    finally:
        session.expire_all()
        await session.execute(delete(AgentRun).where(AgentRun.parent_run_id == run_id))
        await session.execute(
            delete(EarlyWarningSignal).where(EarlyWarningSignal.id.not_in(open_before))
        )
        for sig_id, status in open_before.items():
            await session.execute(
                update(EarlyWarningSignal)
                .where(EarlyWarningSignal.id == sig_id)
                .values(status=status)
            )
        await session.commit()


async def test_a_child_run_skips_the_check_only_with_its_parent(session: AsyncSession) -> None:
    with pytest.raises(ValueError, match="parent run"):
        await runtime.create_run(
            session, agent_name="ews_review", user_id=None, parent_checked=True
        )


# ---------- the cron job ----------


@pytest.mark.parametrize("agent", [None, "ews_scan", "ews_review"])
async def test_the_cron_scan_exits_with_the_reason_while_paused(
    admin: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    job_log: pytest.LogCaptureFixture,
    agent: str | None,
) -> None:
    async def nothing(*_: Any) -> None:
        return None

    # Keep the test session's checkpointer and engine open: main() closes them on its way out.
    for name in ("open_checkpointer", "close_checkpointer", "dispose_engine"):
        monkeypatch.setattr(ews_job, name, nothing)
    scans = await _runs(session, "ews_scan")
    await _pause(admin, agent, "Quarter-end freeze")
    with pytest.raises(SystemExit) as exit_:
        await ews_job.main()
    assert exit_.value.code == 1
    [err] = _job_lines(job_log, logging.ERROR)
    assert err.startswith("Scan not started.") and "Quarter-end freeze" in err
    assert _job_lines(job_log, logging.INFO) == []
    assert await _runs(session, "ews_scan") == scans


async def test_the_cron_scan_exits_1_when_a_pause_fails_it_mid_scan(
    admin: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    job_log: pytest.LogCaptureFixture,
) -> None:
    """Started, then paused before its first write: the run ends FAILED and the job says why."""

    async def nothing(*_: Any) -> None:
        return None

    for name in ("open_checkpointer", "close_checkpointer", "dispose_engine"):
        monkeypatch.setattr(ews_job, name, nothing)
    real_drive = ews_job.drive_scan

    async def pause_then_drive(run_id: Any) -> None:
        await _pause(admin, None, "Quarter-end freeze")
        await real_drive(run_id)

    monkeypatch.setattr(ews_job, "drive_scan", pause_then_drive)
    with pytest.raises(SystemExit) as exit_:
        await ews_job.main()
    assert exit_.value.code == 1
    assert _job_lines(job_log, logging.ERROR) == [
        "Scan FAILED. All agents are paused: Quarter-end freeze."
    ]
    assert _job_lines(job_log, logging.INFO) == []
    latest = await session.scalar(
        select(AgentRun)
        .where(AgentRun.agent_name == "ews_scan")
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    assert latest is not None and latest.status == AgentRunStatus.FAILED


@pytest.fixture
def job_log(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO, logger=ews_job.__name__)
    return caplog


def _job_lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    """What the cron job logged at exactly this level (its stderr lines before it logged)."""
    return [
        r.getMessage() for r in caplog.records if r.name == ews_job.__name__ and r.levelno == level
    ]


@contextlib.asynccontextmanager
async def _cron_scan(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, failing_task: str
) -> AsyncIterator[tuple[AgentRun, list[AgentRun]]]:
    """Run the cron scan from no open signals with the first mock call of `failing_task` raising;
    yields the scan and its child runs, then cleans up."""

    async def nothing(*_: Any) -> None:
        return None

    for name in ("open_checkpointer", "close_checkpointer", "dispose_engine"):
        monkeypatch.setattr(ews_job, name, nothing)
    open_before = {
        sig.id: sig.status
        for sig in await session.scalars(
            select(EarlyWarningSignal).where(EarlyWarningSignal.status != EwsStatus.RESOLVED)
        )
    }
    # Start from no open signals, so this scan writes new ones and starts reviews.
    if open_before:
        await session.execute(
            update(EarlyWarningSignal)
            .where(EarlyWarningSignal.id.in_(open_before))
            .values(status=EwsStatus.RESOLVED)
        )
    await session.commit()
    real = llm._MOCK_HANDLERS[failing_task]
    calls: list[int] = []

    def first_one_fails(facts: dict[str, Any]) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Provider unavailable")
        return real(facts)

    monkeypatch.setitem(llm._MOCK_HANDLERS, failing_task, first_one_fails)
    scan_id = None
    try:
        with pytest.raises(SystemExit) as exit_:
            await ews_job.main()
        assert exit_.value.code == 1
        scan = await session.scalar(
            select(AgentRun)
            .where(AgentRun.agent_name == "ews_scan")
            .order_by(AgentRun.created_at.desc())
            .limit(1)
        )
        assert scan is not None and scan.status == AgentRunStatus.COMPLETED
        scan_id = scan.id
        children = list(
            await session.scalars(select(AgentRun).where(AgentRun.parent_run_id == scan.id))
        )
        yield scan, children
    finally:
        session.expire_all()
        if scan_id is not None:
            await session.execute(delete(AgentRun).where(AgentRun.parent_run_id == scan_id))
        await session.execute(
            delete(EarlyWarningSignal).where(EarlyWarningSignal.id.not_in(open_before))
        )
        for sig_id, status in open_before.items():
            await session.execute(
                update(EarlyWarningSignal)
                .where(EarlyWarningSignal.id == sig_id)
                .values(status=status)
            )
        await session.commit()


def _summary(scan: AgentRun, watch: str, reviews: int, failed: int) -> str:
    """The cron summary line exactly, from the scan's own counts."""
    r = scan.result or {}
    return (
        f"Scan COMPLETED: {count(r.get('signals_found', 0), 'signal')} found, "
        f"{r.get('new_signals', 0)} new, {r.get('raised_to_high', 0)} raised to high, "
        f"{watch}{count(reviews, 'review')} waiting for approval, {failed} failed."
    )


async def test_the_cron_scan_reports_failed_reviews_and_exits_1(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, job_log: pytest.LogCaptureFixture
) -> None:
    """A child review that fails is not counted as waiting: it is listed on stderr with its error,
    and the job exits 1 so the scheduler shows a flagged company without a review. The watchlist
    proposal the seed's breach brings (Pearl Bay) is counted apart."""
    async with _cron_scan(session, monkeypatch, f"{ews.REVIEW}.root_cause") as (scan, children):
        reviews = [c for c in children if c.agent_name == ews.REVIEW]
        watch = [c for c in children if c.agent_name == ews.WATCH_AGENT]
        failed = [c for c in reviews if c.status == AgentRunStatus.FAILED]
        waiting = [c for c in reviews if c.status == AgentRunStatus.AWAITING_APPROVAL]
        assert len(failed) == 1 and len(waiting) == len(reviews) - 1
        assert [c.status for c in watch] == [AgentRunStatus.AWAITING_APPROVAL]
        assert _job_lines(job_log, logging.INFO) == [
            _summary(scan, "1 watchlist proposal and ", len(waiting), 1)
        ]
        assert _job_lines(job_log, logging.ERROR) == [
            f"Review {failed[0].id} (company {failed[0].company_id}) FAILED. Provider unavailable."
        ]


async def test_the_cron_scan_reports_a_failed_watchlist_proposal_and_exits_1(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, job_log: pytest.LogCaptureFixture
) -> None:
    from app.agents.graphs import proposal

    async with _cron_scan(session, monkeypatch, proposal.TASK) as (scan, children):
        reviews = [c for c in children if c.agent_name == ews.REVIEW]
        watch = [c for c in children if c.agent_name == ews.WATCH_AGENT]
        assert [c.status for c in watch] == [AgentRunStatus.FAILED]
        waiting = [c for c in reviews if c.status == AgentRunStatus.AWAITING_APPROVAL]
        assert reviews and len(waiting) == len(reviews)
        assert _job_lines(job_log, logging.INFO) == [
            _summary(scan, "0 watchlist proposals and ", len(waiting), 1)
        ]
        assert _job_lines(job_log, logging.ERROR) == [
            f"Watchlist proposal {watch[0].id} (company {watch[0].company_id}) FAILED. "
            "Provider unavailable."
        ]


# ---------- approvals of a paused agent ----------


async def _pending_demo_item(client: AsyncClient) -> dict[str, Any]:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
    assert r.status_code == 202, r.text
    items = (await client.get("/api/approvals")).json()
    return dict(next(i for i in items if i["run"]["id"] == r.json()["id"]))


@pytest.mark.parametrize("scope", [None, "demo_followup"])
async def test_approving_a_paused_agents_item_is_refused_but_rejecting_is_allowed(
    client: AsyncClient, admin: AsyncClient, scope: str | None
) -> None:
    item = await _pending_demo_item(client)
    await _pause(admin, scope, "Suggestions under review")
    url = f"/api/approvals/{item['id']}/resolve"

    approve = await client.post(url, json={"decision": "APPROVE"})
    assert approve.status_code == 409
    assert approve.json()["detail"].startswith("Agent paused.")
    assert "Suggestions under review" in approve.json()["detail"]
    edited = {**item["proposed_payload"], "title": "Call the client this week"}
    r = await client.post(url, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 409
    assert (await client.get(f"/api/approvals/{item['id']}")).json()["status"] == "PENDING"

    r = await client.post(url, json={"decision": "REJECT", "note": "Not now"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "REJECTED" and r.json()["run"]["status"] == "REJECTED"


async def test_another_agents_pause_leaves_approvals_alone(
    client: AsyncClient, admin: AsyncClient
) -> None:
    item = await _pending_demo_item(client)
    await _pause(admin, "briefing", "Prompt change pending sign-off")
    r = await client.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text


async def test_a_pause_after_another_resume_still_holds(
    client: AsyncClient, admin: AsyncClient
) -> None:
    """Resuming one agent doesn't lift the global pause."""
    await _pause(admin, "briefing", "Prompt change pending sign-off")
    await _pause(admin, None, "Incident 42")
    await _resume(admin, "briefing")
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/agents/briefing/{FALCON}")
    assert r.status_code == 503 and r.json()["detail"] == "All agents are paused: Incident 42"
    await _resume(admin, None)
    assert (await client.post(f"/api/agents/briefing/{FALCON}")).status_code == 202


def test_pause_scopes_name_the_global_switch_first() -> None:
    assert runtime.pause_scopes("briefing") == ("*", "briefing")
    assert runtime.pause_scopes("ews_scan") == ("*", "ews_scan", "ews_review", "proposal")
