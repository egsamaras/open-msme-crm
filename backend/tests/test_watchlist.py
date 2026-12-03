"""Credit watchlist entry and removal (banking depth, step F).

The portfolio scan proposes PLACE_ON_WATCHLIST for an account with a breached covenant test or a
high alert open for WATCHLIST_PERSIST_DAYS, through a `proposal` child run; a person may ask too.
A credit officer other than the initiator approves (four-eyes). Removal goes through the same
proposal graph and is refused, at the start and at approve, while anything serious is open.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.core.config import get_settings
from app.db.seed import WATCHLIST_PLAN, WATCHLIST_PLANT, WATCHLIST_REVIEW_TASK, sid
from app.main import create_app
from app.models import AgentRun, AuditEvent, Company, EarlyWarningSignal, Facility, Task
from app.models.base import utcnow
from app.models.enums import (
    AgentRunStatus,
    EwsStatus,
    EwsTrigger,
    Severity,
    TaskSource,
    TaskStatus,
    WatchStatus,
)
from app.schemas.agents import WatchlistIn
from app.services import proposals, watchlist
from app.services.watchlist import Reason
from tests.conftest import assert_guards_passed, login
from tests.test_agent_controls import _pause, _resume, lift_pauses  # noqa: F401

PEARL = sid("company", "pearl-bay")  # breached covenant test: the scan proposes WATCH
NAKHEEL = sid("company", WATCHLIST_PLANT)  # seeded on WATCH, nothing open
FALCON = sid("company", "falcon-steel")
YUSUF_ACCOUNT = sid("company", "tide-print")  # not Layla's
NOTE = "Two missed covenant tests in a row; the client asked for a payment holiday."
TODAY = date(2026, 12, 2)


# ---------- the rule (pure) ----------


def _company(level: WatchStatus = WatchStatus.STANDARD, review: date | None = None) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), watch_status=level, watch_review_date=review)


def _signal(company: Any, severity: Severity, age_days: int, status: EwsStatus) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company.id,
        trigger=EwsTrigger.CASHFLOW_DROP,
        severity=severity,
        status=status,
        detected_at=datetime.combine(TODAY - timedelta(days=age_days), datetime.min.time(), UTC),
    )


def _reason(company: Any, severity: Severity = Severity.HIGH) -> Reason:
    return Reason(company.id, uuid.uuid4(), "covenant_test", severity, "Covenant test", "x", TODAY)


def test_an_alert_counts_once_it_has_been_open_long_enough() -> None:
    c = _company()
    days = get_settings().watchlist_persist_days
    young = _signal(c, Severity.HIGH, days - 1, EwsStatus.OPEN)
    old = _signal(c, Severity.HIGH, days, EwsStatus.INVESTIGATING)
    medium = _signal(c, Severity.MEDIUM, days * 3, EwsStatus.OPEN)
    resolved = _signal(c, Severity.CRITICAL, days * 3, EwsStatus.RESOLVED)
    found = watchlist.signal_reasons([young, old, medium, resolved], TODAY, days)
    assert [r.id for r in found] == [old.id]
    # Any age blocks a removal.
    assert {r.id for r in watchlist.signal_reasons([young, old], TODAY, None)} == {
        young.id,
        old.id,
    }


def test_levels_follow_the_worst_reason_and_the_review_date() -> None:
    standard, critical, watched, overdue, remedial, quiet = (
        _company(),
        _company(),
        _company(WatchStatus.WATCH, TODAY + timedelta(days=5)),
        _company(WatchStatus.WATCH, TODAY - timedelta(days=1)),
        _company(WatchStatus.REMEDIAL, TODAY - timedelta(days=1)),
        _company(),
    )
    reasons = [
        _reason(standard),
        _reason(critical, Severity.CRITICAL),
        _reason(watched),
        _reason(overdue),
        _reason(remedial),
    ]
    picked = watchlist.candidates(
        [standard, critical, watched, overdue, remedial, quiet], reasons, set(), TODAY
    )
    levels = {c.company_id: (c.from_level, c.level) for c in picked}
    assert levels == {
        standard.id: (WatchStatus.STANDARD, WatchStatus.WATCH),
        critical.id: (WatchStatus.STANDARD, WatchStatus.REMEDIAL),
        overdue.id: (WatchStatus.WATCH, WatchStatus.REMEDIAL),
    }
    # The same account and level proposed within the window is not proposed again.
    recent = {watchlist.subject_key(standard.id, WatchStatus.WATCH)}
    again = watchlist.candidates([standard, critical], reasons, recent, TODAY)
    assert [c.company_id for c in again] == [critical.id]


def test_governance_counts_scan_entries_as_the_agents_work() -> None:
    from app.models.enums import ActionType
    from app.services.approvals import human_initiated

    # The scan proposes entries on its own rule, so their approval rates measure the agent.
    assert human_initiated(ActionType.PLACE_ON_WATCHLIST) is False
    # Only people ask for a removal or a waiver.
    assert human_initiated(ActionType.REMOVE_FROM_WATCHLIST) is True
    assert human_initiated(ActionType.REQUEST_COVENANT_WAIVER) is True


def test_decided_watchlist_changes_say_what_they_did() -> None:
    from app.models.enums import ActionType, ApprovalStatus
    from app.services import outcomes

    task = uuid.uuid4()

    def say(action: ActionType, result: dict[str, Any]) -> str | None:
        return outcomes.describe(
            action,
            ApprovalStatus.APPROVED,
            result,
            reviewer_name=None,
            holders={task: "Layla Rahman"},
        )

    placed = {"watch_status": "REMEDIAL", "from": "WATCH", "task_id": str(task)}
    assert say(ActionType.PLACE_ON_WATCHLIST, placed) == (
        "Placed on Remedial (from Watch); review task for Layla Rahman"
    )
    assert say(ActionType.PLACE_ON_WATCHLIST, {"skipped": "The account is on WATCH already"}) == (
        "Nothing changed: the account is on WATCH already"
    )
    assert say(
        ActionType.REMOVE_FROM_WATCHLIST, {"watch_status": "STANDARD", "from": "REMEDIAL"}
    ) == ("Taken off the watchlist (was Remedial)")
    assert say(
        ActionType.REMOVE_FROM_WATCHLIST, {"skipped": "The account is off the watchlist already"}
    ) == ("Nothing changed: the account is off the watchlist already")


# ---------- the flow ----------


@pytest.fixture
async def other() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


@pytest.fixture
async def admin() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        await login(c, "admin@demo.local")
        yield c


async def _reset(session: AsyncSession) -> None:
    today = utcnow().date()
    await session.execute(
        delete(AgentRun).where(AgentRun.agent_name.in_([proposals.AGENT, "ews_scan", "ews_review"]))
    )
    await session.execute(delete(EarlyWarningSignal))
    await session.execute(delete(Task).where(Task.title.startswith("Watchlist review:")))
    await session.execute(
        update(Company).values(
            watch_status=WatchStatus.STANDARD,
            watch_since=None,
            watch_review_date=None,
            watch_plan=None,
        )
    )
    await session.execute(
        update(Company)
        .where(Company.id == NAKHEEL)
        .values(
            watch_status=WatchStatus.WATCH,
            watch_since=today - timedelta(days=120),
            watch_review_date=today + timedelta(days=10),
            watch_plan=WATCHLIST_PLAN,
        )
    )
    # The seeded entry's open review task (`seed.plant_watchlist`).
    nakheel = await session.get(Company, NAKHEEL)
    assert nakheel is not None
    await session.merge(
        Task(
            id=WATCHLIST_REVIEW_TASK,
            company_id=NAKHEEL,
            assignee_id=nakheel.rm_id,
            title=watchlist.review_task_title(nakheel, WatchStatus.WATCH),
            due_date=today + timedelta(days=10),
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )
    await session.commit()


@pytest.fixture(autouse=True)
async def clean(session: AsyncSession) -> AsyncIterator[None]:
    """Each flow test starts and ends with the seeded watch levels and no alerts or runs."""
    await _reset(session)
    yield
    await _reset(session)


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    assert run["status"] == "AWAITING_APPROVAL", run
    [approval_id] = run["approval_ids"]
    return dict((await client.get(f"/api/approvals/{approval_id}")).json())


def _ask(level: str = "WATCH", days: int = 30, note: str = NOTE) -> dict[str, Any]:
    return {
        "level": level,
        "action_plan": "Monthly call; weekly cash report",
        "review_date": (utcnow().date() + timedelta(days=days)).isoformat(),
        "note": note,
    }


async def _high_alert(session: AsyncSession, company: uuid.UUID, age_days: int = 0) -> uuid.UUID:
    signal = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=company,
        trigger=EwsTrigger.CASHFLOW_DROP,
        severity=Severity.HIGH,
        status=EwsStatus.OPEN,
        metrics={"source_record_ids": [str(company)]},
        detected_at=utcnow() - timedelta(days=age_days),
    )
    session.add(signal)
    await session.commit()
    return signal.id


async def test_the_scan_proposes_pearl_bay_once_and_a_credit_officer_approves(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert scan["status"] == "COMPLETED"
    [entry] = scan["result"]["watchlist_proposals"]
    assert entry["company_id"] == str(PEARL)
    assert (entry["from_level"], entry["level"]) == ("STANDARD", "WATCH")
    review_date = utcnow().date() + timedelta(days=get_settings().watchlist_review_days)
    assert entry["request"]["review_date"] == review_date.isoformat()
    assert entry["request"]["action_plan"] == watchlist.PLAN_TEMPLATE

    child = (await client.get(f"/api/agent-runs/{entry['child_run_id']}")).json()
    assert child["parent_run_id"] == scan["id"] and child["agent_name"] == "proposal"
    assert_guards_passed(child, "pseudonymisation", "number_grounding")
    item = await _approval(client, child["id"])
    assert item["action_type"] == "PLACE_ON_WATCHLIST" and item["four_eyes"] is True
    assert item["origin"] == "SYSTEM" and item["approve_blocker"] is None
    payload = item["proposed_payload"]
    assert payload["note"] == watchlist.SCAN_NOTE and payload["level"] == "WATCH"
    assert len(payload["reason_ids"]) == 1  # the breached covenant test
    assert payload["rationale"].startswith(
        "Request to place the account on the watchlist for Pearl Bay Foods."
    )
    assert "approve" not in payload["rationale"].lower()
    # The person who ran the scan is the initiator, so they can't approve it.
    resolve = f"/api/approvals/{item['id']}/resolve"
    assert (await client.post(resolve, json={"decision": "APPROVE"})).status_code == 403

    # A second scan does not propose it again while it waits (nor for the re-propose window).
    r = await client.post("/api/agents/ews-scan")
    again = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert again["result"]["watchlist_proposals"] == []

    # Omar approves with a shorter review date; a date in the past is refused.
    await login(other, "credit@demo.local")
    past = {**payload, "review_date": (utcnow().date() - timedelta(days=1)).isoformat()}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": past})
    assert r.status_code == 422 and "after today" in r.json()["detail"]
    locked = {**payload, "reason_ids": []}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": locked})
    assert r.status_code == 422
    soon = utcnow().date() + timedelta(days=14)
    edited = {**payload, "review_date": soon.isoformat(), "action_plan": "Fortnightly call"}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "Placed on Watch (from Standard); review task for Layla Rahman"

    session.expire_all()
    pearl = await session.get(Company, PEARL)
    assert pearl is not None and pearl.watch_status == WatchStatus.WATCH
    assert pearl.watch_since == utcnow().date() and pearl.watch_review_date == soon
    assert pearl.watch_plan == "Fortnightly call"
    task = await session.scalar(select(Task).where(Task.company_id == PEARL, Task.due_date == soon))
    assert task is not None and task.title == "Watchlist review: Pearl Bay Foods (Watch)"
    assert task.assignee_id == sid("user", "rm")
    event = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "company.watch_status", AuditEvent.entity_id == str(PEARL)
        )
    )
    assert event is not None and event.payload["from"] == "STANDARD"
    assert event.payload["to"] == "WATCH" and event.payload["approval_item_id"] == item["id"]

    # The filters show it.
    listed = (await other.get("/api/accounts?watch=LISTED")).json()
    assert {a["id"] for a in listed} == {str(PEARL), str(NAKHEEL)}
    assert [a["id"] for a in (await other.get("/api/accounts?watch=REMEDIAL")).json()] == []
    radar = (await other.get("/api/ews?watch_only=true")).json()
    assert radar and {s["company_id"] for s in radar} == {str(PEARL)}
    assert {s["company_watch_status"] for s in radar} == {"WATCH"}
    detail = (await other.get(f"/api/accounts/{PEARL}")).json()
    assert detail["watch_status"] == "WATCH" and detail["watch_plan"] == "Fortnightly call"
    # The covenant breach is still open, so it can't come off.
    assert detail["watch_exit_blockers"]


async def test_pausing_the_proposal_drafter_blocks_the_scan(
    client: AsyncClient, admin: AsyncClient
) -> None:
    await _pause(admin, "proposal", "Wording review")
    await login(client, "rm@demo.local")
    assert (await client.post("/api/agents/ews-scan")).status_code == 503
    await _resume(admin, "proposal")
    assert (await client.post("/api/agents/ews-scan")).status_code == 202


async def test_a_person_asks_and_the_request_is_checked(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    url = f"/api/accounts/{FALCON}/proposals/watchlist"
    await login(client, "compliance@demo.local")
    assert (await client.post(url, json=_ask())).status_code == 403
    await login(client, "rm2@demo.local")  # Yusuf: not his account
    assert (await client.post(url, json=_ask())).status_code == 404
    await login(client, "rm@demo.local")
    assert (await client.post(url, json=_ask(days=0))).status_code == 422
    assert (await client.post(url, json=_ask(days=400))).status_code == 422
    nakheel = f"/api/accounts/{NAKHEEL}/proposals/watchlist"
    r = await client.post(nakheel, json=_ask("WATCH"))
    assert r.status_code == 409 and "already" in r.json()["detail"]

    r = await client.post(url, json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    assert item["origin"] == "PERSON" and item["proposed_payload"]["level"] == "REMEDIAL"
    labels = [e["label"] for e in item["proposed_payload"]["evidence"]]
    assert "Reasons on record" in labels  # nothing serious on file: credit judges
    assert (await client.post(url, json=_ask("REMEDIAL"))).status_code == 409  # in flight
    detail = (await client.get(f"/api/accounts/{FALCON}")).json()
    assert [p["action"] for p in detail["open_proposals"]] == ["PLACE_ON_WATCHLIST"]

    # The reviewer may lower the level.
    await login(other, "credit@demo.local")
    resolve = f"/api/approvals/{item['id']}/resolve"
    edited = {**item["proposed_payload"], "level": "WATCH"}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 200 and r.json()["status"] == "EDITED_AND_APPROVED"
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.WATCH


async def test_the_reviewer_cannot_edit_the_level_to_the_one_the_account_has(
    client: AsyncClient, other: AsyncClient
) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{NAKHEEL}/proposals/watchlist", json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    assert item["proposed_payload"]["from_level"] == "WATCH"

    await login(other, "credit@demo.local")
    resolve = f"/api/approvals/{item['id']}/resolve"
    same = {**item["proposed_payload"], "level": "WATCH"}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": same})
    assert r.status_code == 422 and "at that level already" in r.json()["detail"]


async def test_removal_is_four_eyes_and_blocked_while_a_high_alert_is_open(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    exit_url = f"/api/accounts/{NAKHEEL}/proposals/watchlist-exit"
    body = {"note": "Two quarters of accounts back on plan; stock levels normal."}
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist-exit", json=body)
    assert r.status_code == 409 and "not on the watchlist" in r.json()["detail"]

    # Blocked at the start while a high alert is open, whatever its age.
    signal_id = await _high_alert(session, NAKHEEL)
    r = await client.post(exit_url, json=body)
    assert r.status_code == 409 and "high or critical alert" in r.json()["detail"]
    detail = (await client.get(f"/api/accounts/{NAKHEEL}")).json()
    assert detail["watch_exit_blockers"] and detail["watch_status"] == "WATCH"
    await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id == signal_id))
    await session.commit()

    r = await client.post(exit_url, json=body)
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    assert item["action_type"] == "REMOVE_FROM_WATCHLIST" and item["approve_blocker"] is None
    assert item["proposed_payload"]["from_level"] == "WATCH"
    resolve = f"/api/approvals/{item['id']}/resolve"
    assert (await client.post(resolve, json={"decision": "APPROVE"})).status_code == 403

    # A high alert arriving while it waits blocks approval (409), not rejection.
    signal_id = await _high_alert(session, NAKHEEL)
    await login(other, "credit@demo.local")
    blocked = dict((await other.get(f"/api/approvals/{item['id']}")).json())
    assert blocked["approve_blocker"] and "high or critical" in blocked["approve_blocker"]
    assert (await other.post(resolve, json={"decision": "APPROVE"})).status_code == 409
    await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id == signal_id))
    await session.commit()

    # The seeded entry's open review task is closed with it.
    seeded_task = WATCHLIST_REVIEW_TASK
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "Taken off the watchlist (was Watch)"
    session.expire_all()
    task = await session.get(Task, seeded_task)
    assert task is not None and task.status != TaskStatus.OPEN
    nakheel = await session.get(Company, NAKHEEL)
    assert nakheel is not None and nakheel.watch_status == WatchStatus.STANDARD
    assert nakheel.watch_since is None and nakheel.watch_plan is None
    assert nakheel.watch_review_date is None
    events = list(
        await session.scalars(
            select(AuditEvent.payload).where(
                AuditEvent.action == "company.watch_status",
                AuditEvent.entity_id == str(NAKHEEL),
            )
        )
    )
    assert {
        "from": "WATCH",
        "to": "STANDARD",
        "closed_task_ids": [str(seeded_task)],
        "approval_item_id": item["id"],
    } in events


async def test_the_rm_cannot_close_the_high_alert_that_blocks_a_removal(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """Open high and critical alerts gate the watchlist's four-eyes decisions, so the account's
    RM can't resolve one alone; a credit officer can, and the removal card says who did."""
    signal_id = await _high_alert(session, NAKHEEL)
    await login(client, "rm@demo.local")
    note = {"status": "RESOLVED", "note": "Receivables collected; cash flow back on plan."}
    r = await client.patch(f"/api/ews/{signal_id}", json=note)
    assert r.status_code == 403 and "credit officer" in r.json()["detail"]
    body = {"note": "Two quarters of accounts back on plan; stock levels normal."}
    exit_url = f"/api/accounts/{NAKHEEL}/proposals/watchlist-exit"
    assert (await client.post(exit_url, json=body)).status_code == 409

    await login(other, "credit@demo.local")
    r = await other.patch(f"/api/ews/{signal_id}", json=note)
    assert r.status_code == 200 and r.json()["resolved_by_name"] == "Omar Faris"
    r = await client.post(exit_url, json=body)
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    evidence = {e["label"]: e["value"] for e in item["proposed_payload"]["evidence"]}
    assert evidence["High or critical alerts open"] == "none"
    today = utcnow().date().isoformat()
    assert evidence["High or critical alerts resolved while on the watchlist"] == (
        f"Cash-flow drop (high) on {today} by Omar Faris"
    )


def test_the_resolved_alerts_list_fits_an_evidence_value() -> None:
    from app.services.proposals import _listed

    assert _listed(["a", "b"]) == "a; b"
    many = [f"Cash-flow drop (high) on 2026-11-{d:02d} by Omar Faris" for d in range(1, 30)]
    out = _listed(many)
    assert len(out) <= 500 and out.endswith("more") and out.startswith(many[0])
    kept = out.count("Omar Faris")
    assert out.endswith(f"; and {len(many) - kept} more")


async def test_a_credit_officer_records_a_watchlist_review_and_it_moves_the_date(
    client: AsyncClient, session: AsyncSession
) -> None:
    today = utcnow().date()
    url = f"/api/accounts/{NAKHEEL}/watchlist-review"
    body = {
        "review_date": (today + timedelta(days=60)).isoformat(),
        "action_plan": "Monthly call; quarterly stock count",
        "note": "Plan on track; the client sent the October accounts on time.",
    }
    await login(client, "rm@demo.local")
    assert (await client.post(url, json=body)).status_code == 403
    await login(client, "credit@demo.local")
    past = {**body, "review_date": today.isoformat()}
    r = await client.post(url, json=past)
    assert r.status_code == 409 and "after today" in r.json()["detail"]
    far = {**body, "review_date": (today + timedelta(days=400)).isoformat()}
    assert (await client.post(url, json=far)).status_code == 409
    r = await client.post(f"/api/accounts/{FALCON}/watchlist-review", json=body)
    assert r.status_code == 409 and "not on the watchlist" in r.json()["detail"]
    missing = f"/api/accounts/{uuid.uuid4()}/watchlist-review"
    assert (await client.post(missing, json=body)).status_code == 404

    # Overdue with a reason, the scan would propose REMEDIAL; a review held moves the date on.
    overdue = today - timedelta(days=1)
    reason = [_reason(SimpleNamespace(id=NAKHEEL))]
    assert watchlist.proposed_level(WatchStatus.WATCH, overdue, reason, today) == (
        WatchStatus.REMEDIAL
    )
    r = await client.post(url, json=body)
    assert r.status_code == 200, r.text
    assert r.json()["watch_review_date"] == body["review_date"]
    assert r.json()["watch_status"] == "WATCH"
    assert r.json()["watch_plan"] == body["action_plan"]
    session.expire_all()
    nakheel = await session.get(Company, NAKHEEL)
    assert nakheel is not None and nakheel.watch_review_date is not None
    assert (
        watchlist.proposed_level(nakheel.watch_status, nakheel.watch_review_date, reason, today)
        is None
    )
    event = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "company.watch_review", AuditEvent.entity_id == str(NAKHEEL)
        )
    )
    assert event is not None and event.actor_user_id == sid("user", "credit")
    assert event.payload["from"]["action_plan"] == WATCHLIST_PLAN
    assert event.payload["to"]["review_date"] == body["review_date"]
    # Leaving the plan out keeps it.
    keep = {k: v for k, v in body.items() if k != "action_plan"}
    r = await client.post(url, json=keep)
    assert r.status_code == 200 and r.json()["watch_plan"] == body["action_plan"]


async def test_an_old_high_alert_puts_an_account_forward(session: AsyncSession) -> None:
    days = get_settings().watchlist_persist_days
    await _high_alert(session, FALCON, age_days=days + 1)
    await _high_alert(session, sid("company", "dunes-logistics"), age_days=days - 1)
    found = await watchlist.reasons(session, get_settings(), utcnow().date())
    by_company = {r.company_id for r in found}
    assert FALCON in by_company and sid("company", "dunes-logistics") not in by_company
    assert PEARL in by_company  # its breached covenant test


async def test_a_breach_from_terms_a_renewal_replaced_no_longer_counts(
    session: AsyncSession,
) -> None:
    pearl_tl = sid("facility", "pearl-bay", "second")
    facility = await session.get(Facility, pearl_tl)
    assert facility is not None
    seeded = list(facility.covenants or [])
    assert [t for c, t in await watchlist.breached_latest_tests(session, PEARL)]
    try:
        # A renewal kept DSCR>=1.25 but made it ANNUAL from today: the quarterly breach on
        # record is history, so it is no watchlist reason and does not block removal.
        facility.covenants = [
            {**c, "frequency": "ANNUAL", "effective_from": utcnow().date().isoformat()}
            for c in seeded
        ]
        await session.commit()
        assert await watchlist.breached_latest_tests(session, PEARL) == []
        found = await watchlist.reasons(session, get_settings(), utcnow().date(), PEARL)
        assert not [r for r in found if r.kind == "covenant_test"]
    finally:
        facility.covenants = seeded
        await session.commit()


async def test_an_older_proposal_for_another_level_goes_stale_once_one_is_approved(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    url = f"/api/accounts/{FALCON}/proposals/watchlist"
    await login(client, "rm@demo.local")
    r = await client.post(url, json=_ask("WATCH"))
    assert r.status_code == 202, r.text
    watch = await _approval(client, r.json()["id"])
    # Another level is another subject, so both can wait side by side.
    r = await client.post(url, json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    remedial = await _approval(client, r.json()["id"])
    assert watch["proposed_payload"]["from_level"] == "STANDARD"
    assert remedial["proposed_payload"]["from_level"] == "STANDARD"

    await login(other, "credit@demo.local")
    r = await other.post(f"/api/approvals/{remedial['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text

    # The WATCH proposal was made against Standard: approving it now would lower the account.
    card = (await other.get(f"/api/approvals/{watch['id']}")).json()
    assert card["approve_blocker"] == (
        "The account moved to Remedial while this waited (it was proposed from Standard). "
        "You can reject this."
    )
    resolve = f"/api/approvals/{watch['id']}/resolve"
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]

    # Straight to the applier (a race the approve check didn't see): it changes nothing.
    schema, apply = ACTIONS[ActionType.PLACE_ON_WATCHLIST]
    approval = await session.get(ApprovalItem, uuid.UUID(watch["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(watch["proposed_payload"]))
    assert out["skipped"].startswith("The account moved to Remedial")
    await session.rollback()
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.REMEDIAL

    r = await other.post(resolve, json={"decision": "REJECT", "note": "Superseded"})
    assert r.status_code == 200, r.text


async def test_an_older_proposal_goes_stale_when_the_level_moved_and_came_back(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """A-B-A: REMEDIAL asked from Standard waits while WATCH is approved and then a removal
    (which judged the account's alerts and breaches cleared). The account is Standard again, but
    the REMEDIAL request rested on what the removal cleared: it can't be approved and the
    applier skips it."""
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    url = f"/api/accounts/{FALCON}/proposals/watchlist"
    await login(client, "rm@demo.local")
    await login(other, "credit@demo.local")
    r = await client.post(url, json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    remedial = await _approval(client, r.json()["id"])
    assert remedial["proposed_payload"]["from_level"] == "STANDARD"
    assert "level_change_seq" in remedial["proposed_payload"]
    r = await client.post(url, json=_ask("WATCH"))
    assert r.status_code == 202, r.text
    await _approve(client, other, r.json()["id"])
    exit_body = {"note": "Two quarters of accounts back on plan; stock levels normal."}
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist-exit", json=exit_body)
    assert r.status_code == 202, r.text
    await _approve(client, other, r.json()["id"])
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.STANDARD

    card = (await other.get(f"/api/approvals/{remedial['id']}")).json()
    assert card["approve_blocker"] == f"{watchlist.LEVEL_CHANGED}. You can reject this."
    resolve = f"/api/approvals/{remedial['id']}/resolve"
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]

    # Straight to the applier (a race the approve check didn't see): it changes nothing.
    schema, apply = ACTIONS[ActionType.PLACE_ON_WATCHLIST]
    approval = await session.get(ApprovalItem, uuid.UUID(remedial["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(remedial["proposed_payload"]))
    assert out["skipped"] == watchlist.LEVEL_CHANGED
    await session.rollback()
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.STANDARD

    # A request asked now records the latest change and goes through.
    r = await other.post(resolve, json={"decision": "REJECT", "note": "Superseded"})
    assert r.status_code == 200, r.text
    r = await client.post(url, json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    fresh = await _approval(client, r.json()["id"])
    assert fresh["proposed_payload"]["level_change_seq"] == await watchlist.last_level_change(
        session, FALCON
    )
    assert fresh["approve_blocker"] is None


def test_a_level_change_is_compared_only_when_recorded() -> None:
    assert watchlist.level_changed_since({}, 7) is None  # drafted before the field existed
    assert watchlist.level_changed_since({"level_change_seq": None}, None) is None
    assert watchlist.level_changed_since({"level_change_seq": 7}, 7) is None
    assert watchlist.level_changed_since({"level_change_seq": None}, 7) == watchlist.LEVEL_CHANGED
    assert watchlist.level_changed_since({"level_change_seq": 6}, 7) == watchlist.LEVEL_CHANGED


async def test_an_entry_whose_review_date_passed_needs_a_new_date(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    from app.models import ApprovalItem

    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist", json=_ask("WATCH"))
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    # It waited past its review date (set when it was proposed).
    yesterday = (utcnow().date() - timedelta(days=1)).isoformat()
    stale = {**item["proposed_payload"], "review_date": yesterday}
    await session.execute(
        update(ApprovalItem)
        .where(ApprovalItem.id == uuid.UUID(item["id"]))
        .values(proposed_payload=stale)
    )
    await session.commit()

    await login(other, "credit@demo.local")
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == (
        f"The proposed review date ({yesterday}) has passed. Change it to a later date, or "
        "reject this."
    )
    resolve = f"/api/approvals/{item['id']}/resolve"
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.STANDARD

    # Approving with a later date goes through.
    later = utcnow().date() + timedelta(days=21)
    edited = {**stale, "review_date": later.isoformat()}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 200, r.text
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.WATCH
    assert falcon.watch_review_date == later


async def test_a_removal_goes_stale_when_the_level_changed_while_it_waited(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(
        f"/api/accounts/{NAKHEEL}/proposals/watchlist-exit",
        json={"note": "Two quarters of accounts back on plan; stock levels normal."},
    )
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    assert item["proposed_payload"]["from_level"] == "WATCH"
    await session.execute(
        update(Company).where(Company.id == NAKHEEL).values(watch_status=WatchStatus.REMEDIAL)
    )
    await session.commit()

    await login(other, "credit@demo.local")
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == (
        "The account moved to Remedial while this waited (it was proposed from Watch). "
        "You can reject this."
    )
    r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 409
    session.expire_all()
    nakheel = await session.get(Company, NAKHEEL)
    assert nakheel is not None and nakheel.watch_status == WatchStatus.REMEDIAL


async def _review_tasks(session: AsyncSession, company: uuid.UUID) -> list[Task]:
    session.expire_all()
    return list(
        await session.scalars(
            select(Task)
            .where(Task.company_id == company, Task.title.startswith("Watchlist review:"))
            .order_by(Task.created_at, Task.id)
        )
    )


async def _approve(client: AsyncClient, other: AsyncClient, run_id: str) -> None:
    item = await _approval(client, run_id)
    r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text


async def test_the_review_task_follows_the_entry(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """One open review task at a time, due on the entry's review date: a recorded review moves
    it to the new date, a level change replaces it, and removal closes it."""
    today = utcnow().date()
    await login(client, "rm@demo.local")
    await login(other, "credit@demo.local")
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist", json=_ask(days=30))
    assert r.status_code == 202, r.text
    await _approve(client, other, r.json()["id"])
    [first] = await _review_tasks(session, FALCON)
    assert first.status == TaskStatus.OPEN and first.due_date == today + timedelta(days=30)

    # A credit officer records the review: the old date's task closes, one opens for the new date.
    later = today + timedelta(days=90)
    body = {"review_date": later.isoformat(), "note": "Plan on track; accounts in on time."}
    r = await other.post(f"/api/accounts/{FALCON}/watchlist-review", json=body)
    assert r.status_code == 200, r.text
    tasks = await _review_tasks(session, FALCON)
    assert [(t.id, t.status) for t in tasks if t.status == TaskStatus.DONE] == [
        (first.id, TaskStatus.DONE)
    ]
    [moved] = [t for t in tasks if t.status == TaskStatus.OPEN]
    assert moved.due_date == later and moved.assignee_id == sid("user", "rm")
    assert moved.title == first.title
    event = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "company.watch_review", AuditEvent.entity_id == str(FALCON)
        )
    )
    assert event is not None and event.payload["task_id"] == str(moved.id)
    assert event.payload["closed_task_ids"] == [str(first.id)]
    # Recording the same date again keeps a single open task.
    r = await other.post(f"/api/accounts/{FALCON}/watchlist-review", json=body)
    assert r.status_code == 200, r.text
    tasks = await _review_tasks(session, FALCON)
    assert [t.id for t in tasks if t.status == TaskStatus.OPEN] == [moved.id]

    # Moving to REMEDIAL replaces the Watch task with a Remedial one.
    r = await client.post(
        f"/api/accounts/{FALCON}/proposals/watchlist", json=_ask("REMEDIAL", days=20)
    )
    assert r.status_code == 202, r.text
    await _approve(client, other, r.json()["id"])
    tasks = await _review_tasks(session, FALCON)
    [remedial] = [t for t in tasks if t.status == TaskStatus.OPEN]
    assert remedial.title.endswith("(Remedial)")
    assert remedial.due_date == today + timedelta(days=20)
    assert {t.id for t in tasks if t.status == TaskStatus.DONE} == {first.id, moved.id}

    # Off the list: no review task stays open.
    exit_body = {"note": "Two quarters of accounts back on plan; stock levels normal."}
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist-exit", json=exit_body)
    assert r.status_code == 202, r.text
    await _approve(client, other, r.json()["id"])
    tasks = await _review_tasks(session, FALCON)
    assert tasks and all(t.status == TaskStatus.DONE for t in tasks)
    events = list(
        await session.scalars(
            select(AuditEvent.payload)
            .where(
                AuditEvent.action == "company.watch_status",
                AuditEvent.entity_id == str(FALCON),
            )
            # Newest first: the audit log is append-only, so earlier tests' events are there too.
            .order_by(AuditEvent.seq.desc())
        )
    )
    removal = next(e for e in events if e["to"] == "STANDARD")
    assert removal["closed_task_ids"] == [str(remedial.id)]


@pytest.mark.usefixtures("server_errors_answer_500")
async def test_an_approval_whose_resume_never_started_frees_its_subject_after_the_sweep(
    client: AsyncClient,
    other: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decision and the run's move off AWAITING_APPROVAL commit together, so a resume that
    never starts leaves a RUNNING orphan the sweep ends, not a subject locked for good."""
    url = f"/api/accounts/{FALCON}/proposals/watchlist"
    await login(client, "rm@demo.local")
    r = await client.post(url, json=_ask())
    assert r.status_code == 202, r.text
    run_id = uuid.UUID(r.json()["id"])
    item = await _approval(client, str(run_id))

    async def lost(*args: Any, **kwargs: Any) -> AgentRunStatus:
        raise ConnectionError("the database connection dropped")

    monkeypatch.setattr(runtime, "resume", lost)
    await login(other, "credit@demo.local")
    r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 500  # logged with its traceback by `RequestContextMiddleware`
    monkeypatch.undo()

    session.expire_all()
    run = await session.get(AgentRun, run_id)
    assert run is not None and run.status == AgentRunStatus.RUNNING
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.STANDARD
    # While the run might still be resuming, the subject stays held.
    assert (await client.post(url, json=_ask())).status_code == 409

    stale = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    await session.execute(update(AgentRun).where(AgentRun.id == run_id).values(updated_at=stale))
    await session.commit()
    r = await client.post(url, json=_ask())
    assert r.status_code == 202, r.text
    session.expire_all()
    run = await session.get(AgentRun, run_id)
    assert run is not None and run.status == AgentRunStatus.FAILED


async def test_an_orphaned_run_no_longer_hides_its_subject(
    client: AsyncClient, session: AsyncSession
) -> None:
    """A run a stopped process left RUNNING (a killed cron scan's watchlist child, say) is only
    failed when something starts a proposal for its subject. Until it is stale it holds the
    subject; once stale the scan's candidates and the account page no longer count it, so the
    scan proposes again and the page shows the Ask button (either start then sweeps it)."""
    from sqlalchemy import true

    key = watchlist.subject_key(YUSUF_ACCOUNT, WatchStatus.REMEDIAL)
    orphan = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        company_id=YUSUF_ACCOUNT,
        status=AgentRunStatus.RUNNING,
        trace=[],
        subject_key=key,
    )
    orphan_id = orphan.id  # read before `expire_all`: an expired attribute would load lazily
    session.add(orphan)
    await session.commit()

    async def shown() -> tuple[bool, bool]:
        recent = key in await watchlist.recent_subjects(session, get_settings(), TODAY)
        listed = await proposals.open_proposals(session, true(), YUSUF_ACCOUNT)
        return recent, any(p["run_id"] == orphan_id for p in listed)

    try:
        assert await shown() == (True, True)  # it may still be running
        await login(client, "rm2@demo.local")  # Yusuf's account
        page = (await client.get(f"/api/accounts/{YUSUF_ACCOUNT}")).json()
        assert any(p["subject_key"] == key for p in page["open_proposals"])

        stale = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
        await session.execute(
            update(AgentRun).where(AgentRun.id == orphan_id).values(updated_at=stale)
        )
        await session.commit()
        session.expire_all()
        assert await shown() == (False, False)
        page = (await client.get(f"/api/accounts/{YUSUF_ACCOUNT}")).json()
        assert all(p["subject_key"] != key for p in page["open_proposals"])
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == orphan_id))
        await session.commit()


def test_the_seeded_watch_entry_has_its_rm_review_task() -> None:
    """Nakheel Dates is seeded on WATCH like an entry the app placed: one open agent review
    task for its RM, due on the review date."""
    from app.db.seed import build
    from app.models import Company as CompanyRow

    rows = build(TODAY, "fixed-hash")
    nakheel = next(r for r in rows if isinstance(r, CompanyRow) and r.id == NAKHEEL)
    tasks = [
        r
        for r in rows
        if isinstance(r, Task) and r.company_id == NAKHEEL and r.title.startswith("Watchlist")
    ]
    [task] = tasks
    assert task.id == WATCHLIST_REVIEW_TASK
    assert task.due_date == nakheel.watch_review_date == TODAY + timedelta(days=10)
    assert task.title == "Watchlist review: Nakheel Dates (Watch)"
    assert task.assignee_id == nakheel.rm_id and task.status == TaskStatus.OPEN
    assert task.source == TaskSource.AGENT


async def test_a_reviewer_cannot_push_the_review_date_more_than_a_year_ahead(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist", json=_ask("WATCH"))
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    payload = item["proposed_payload"]
    today = utcnow().date()

    await login(other, "credit@demo.local")
    resolve = f"/api/approvals/{item['id']}/resolve"
    far = today + timedelta(days=watchlist.REVIEW_MAX_DAYS + 1)
    r = await other.post(
        resolve,
        json={"decision": "APPROVE", "payload": {**payload, "review_date": far.isoformat()}},
    )
    assert r.status_code == 422 and "within a year" in r.json()["detail"]
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.STANDARD

    # The applier keeps the same bound (a payload that got past the route).
    schema, apply = ACTIONS[ActionType.PLACE_ON_WATCHLIST]
    approval = await session.get(ApprovalItem, uuid.UUID(item["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate({**payload, "review_date": far}))
    assert out == {"skipped": "The next review must be within a year"}
    await session.rollback()

    # A proposed date beyond the bound (unedited) can't be approved as drafted either.
    await session.execute(
        update(ApprovalItem)
        .where(ApprovalItem.id == uuid.UUID(item["id"]))
        .values(proposed_payload={**payload, "review_date": far.isoformat()})
    )
    await session.commit()
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == "The next review must be within a year"

    # A year ahead exactly is fine.
    edge = today + timedelta(days=watchlist.REVIEW_MAX_DAYS)
    r = await other.post(
        resolve,
        json={"decision": "APPROVE", "payload": {**payload, "review_date": edge.isoformat()}},
    )
    assert r.status_code == 200, r.text
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_review_date == edge


async def test_a_scan_escalation_goes_stale_once_a_watchlist_review_is_recorded(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """The scan proposes REMEDIAL for a WATCH account only because its review date passed; a
    review recorded while that waits moves the date, so the escalation can't be approved."""
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    today = utcnow().date()
    overdue = today - timedelta(days=1)
    await session.execute(
        update(Company).where(Company.id == NAKHEEL).values(watch_review_date=overdue)
    )
    await session.commit()
    await _high_alert(session, NAKHEEL, age_days=get_settings().watchlist_persist_days + 1)

    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    [entry] = [e for e in scan["result"]["watchlist_proposals"] if e["company_id"] == str(NAKHEEL)]
    assert (entry["from_level"], entry["level"]) == ("WATCH", "REMEDIAL")
    item = await _approval(client, entry["child_run_id"])
    payload = item["proposed_payload"]
    assert payload["scan"] is True and payload["premise_review_date"] == overdue.isoformat()
    assert item["approve_blocker"] is None

    # Omar holds the review the next morning and records it.
    await login(other, "credit@demo.local")
    body = {
        "review_date": (today + timedelta(days=60)).isoformat(),
        "note": "Review held; the client is back on plan.",
    }
    r = await other.post(f"/api/accounts/{NAKHEEL}/watchlist-review", json=body)
    assert r.status_code == 200, r.text

    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == (
        "A watchlist review was recorded since this escalation was proposed. You can reject this."
    )
    resolve = f"/api/approvals/{item['id']}/resolve"
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]
    # The premise is locked for the reviewer.
    edited = {**payload, "premise_review_date": body["review_date"]}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code in (409, 422)

    # The applier skips too (a race the approve check didn't see).
    schema, apply = ACTIONS[ActionType.PLACE_ON_WATCHLIST]
    approval = await session.get(ApprovalItem, uuid.UUID(item["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(payload))
    assert out["skipped"] == "A watchlist review was recorded since this escalation was proposed"
    await session.rollback()
    session.expire_all()
    nakheel = await session.get(Company, NAKHEEL)
    assert nakheel is not None and nakheel.watch_status == WatchStatus.WATCH


async def test_a_scan_entry_goes_stale_once_none_of_its_reasons_is_left(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    alert = await _high_alert(session, FALCON, age_days=get_settings().watchlist_persist_days + 1)
    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    [entry] = [e for e in scan["result"]["watchlist_proposals"] if e["company_id"] == str(FALCON)]
    assert entry["reason_ids"] == [str(alert)]
    item = await _approval(client, entry["child_run_id"])
    assert item["approve_blocker"] is None

    # The alert is resolved while the entry waits.
    await session.execute(
        update(EarlyWarningSignal)
        .where(EarlyWarningSignal.id == alert)
        .values(status=EwsStatus.RESOLVED, resolved_at=utcnow())
    )
    await session.commit()
    await login(other, "credit@demo.local")
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == (
        "None of the reasons the scan found is still there (resolved or waived since). "
        "You can reject this."
    )
    r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 409


async def test_a_scan_remedial_entry_goes_stale_once_its_critical_reason_is_gone(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """The scan sends a STANDARD account to REMEDIAL only for a CRITICAL reason. With that alert
    resolved while the entry waits and a HIGH one still open, the rule now picks WATCH: the entry
    as drafted can't be approved (or applied), though a reviewer's edit to WATCH still stands."""
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    persist = get_settings().watchlist_persist_days + 1
    high = await _high_alert(session, FALCON, age_days=persist)
    critical = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=FALCON,
        trigger=EwsTrigger.CASHFLOW_DROP,
        severity=Severity.CRITICAL,
        status=EwsStatus.OPEN,
        metrics={"source_record_ids": [str(uuid.uuid4())]},
        detected_at=utcnow() - timedelta(days=persist),
    )
    session.add(critical)
    await session.commit()

    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    [entry] = [e for e in scan["result"]["watchlist_proposals"] if e["company_id"] == str(FALCON)]
    assert (entry["from_level"], entry["level"]) == ("STANDARD", "REMEDIAL")
    assert set(entry["reason_ids"]) == {str(high), str(critical.id)}
    item = await _approval(client, entry["child_run_id"])
    assert item["approve_blocker"] is None
    payload = item["proposed_payload"]

    # A credit officer resolves the critical alert as a data error; the HIGH one stays open.
    await session.execute(
        update(EarlyWarningSignal)
        .where(EarlyWarningSignal.id == critical.id)
        .values(status=EwsStatus.RESOLVED, resolved_at=utcnow())
    )
    await session.commit()
    await login(other, "credit@demo.local")
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"] == (
        "The scan's rule now picks Watch, not Remedial. You can reject this."
    )
    resolve = f"/api/approvals/{item['id']}/resolve"
    r = await other.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]

    # The applier skips the drafted level too (a race the approve check didn't see) ...
    schema, apply = ACTIONS[ActionType.PLACE_ON_WATCHLIST]
    approval = await session.get(ApprovalItem, uuid.UUID(item["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(payload))
    assert out["skipped"] == "The scan's rule now picks Watch, not Remedial"
    await session.rollback()
    session.expire_all()

    # ... but a reviewer who edits the level to Watch decides that themselves.
    r = await other.post(
        resolve, json={"decision": "APPROVE", "payload": {**payload, "level": "WATCH"}}
    )
    assert r.status_code == 200, r.text
    session.expire_all()
    falcon = await session.get(Company, FALCON)
    assert falcon is not None and falcon.watch_status == WatchStatus.WATCH


def _scan_ask(level: str) -> WatchlistIn:
    """The request the scan queues its child run with (`graphs.ews._propose_watchlist`)."""
    return WatchlistIn(
        level=level,
        action_plan=watchlist.PLAN_TEMPLATE,
        review_date=utcnow().date() + timedelta(days=30),
        note=watchlist.SCAN_NOTE,
    )


async def test_a_queued_scan_escalation_is_refused_once_a_review_is_recorded(
    session: AsyncSession,
) -> None:
    """The scan queues its child run behind every early-warning review, and the child reloads the
    account: a review recorded in between must stop the escalation there, because the premise the
    payload carries is read then (and would match the new date)."""
    today = utcnow().date()
    overdue = today - timedelta(days=1)
    await session.execute(
        update(Company).where(Company.id == NAKHEEL).values(watch_review_date=overdue)
    )
    await session.commit()
    session.expire_all()
    await _high_alert(session, NAKHEEL, age_days=get_settings().watchlist_persist_days + 1)
    loaded = await proposals._load_watch(session, NAKHEEL, _scan_ask("REMEDIAL"), today)
    assert loaded.decided["premise_review_date"] == overdue.isoformat()

    # A credit officer records a review before the queued child run starts.
    await session.execute(
        update(Company)
        .where(Company.id == NAKHEEL)
        .values(watch_review_date=today + timedelta(days=60))
    )
    await session.commit()
    session.expire_all()
    with pytest.raises(proposals.ProposalRefused, match=r"next review .* has not passed"):
        await proposals._load_watch(session, NAKHEEL, _scan_ask("REMEDIAL"), today)
    # A person may still ask for it, on their own judgement.
    person = WatchlistIn.model_validate({**_scan_ask("REMEDIAL").model_dump(), "note": NOTE})
    assert (await proposals._load_watch(session, NAKHEEL, person, today)).decided["level"] == (
        "REMEDIAL"
    )


async def test_a_queued_scan_entry_is_refused_once_the_rule_no_longer_picks_it(
    session: AsyncSession,
) -> None:
    today = utcnow().date()
    alert = await _high_alert(session, FALCON, age_days=get_settings().watchlist_persist_days + 1)
    loaded = await proposals._load_watch(session, FALCON, _scan_ask("WATCH"), today)
    assert loaded.decided["reason_ids"] == [str(alert)]

    # A person's REMEDIAL entry is approved before the child runs: the rule never moves a
    # REMEDIAL account, so no scan-labelled downgrade.
    await session.execute(
        update(Company)
        .where(Company.id == FALCON)
        .values(watch_status=WatchStatus.REMEDIAL, watch_review_date=today + timedelta(days=30))
    )
    await session.commit()
    session.expire_all()
    with pytest.raises(proposals.ProposalRefused, match="does not move an account on Remedial"):
        await proposals._load_watch(session, FALCON, _scan_ask("WATCH"), today)

    # Back on Standard with the alert resolved: nothing is left to place it for.
    await session.execute(
        update(Company)
        .where(Company.id == FALCON)
        .values(watch_status=WatchStatus.STANDARD, watch_review_date=None)
    )
    await session.execute(
        update(EarlyWarningSignal)
        .where(EarlyWarningSignal.id == alert)
        .values(status=EwsStatus.RESOLVED, resolved_at=utcnow())
    )
    await session.commit()
    session.expire_all()
    with pytest.raises(proposals.ProposalRefused, match="nothing the scan found is still there"):
        await proposals._load_watch(session, FALCON, _scan_ask("WATCH"), today)


async def test_a_scan_entry_with_no_reasons_is_stale(session: AsyncSession) -> None:
    falcon = await session.get(Company, FALCON)
    assert falcon is not None
    payload = {"scan": True, "from_level": "STANDARD", "level": "WATCH", "reason_ids": []}
    assert await watchlist.scan_entry_stale(session, falcon, payload, utcnow().date()) == (
        "None of the reasons the scan found is still there (resolved or waived since)"
    )


async def test_a_breach_rolled_into_the_next_quarter_is_still_the_scans_reason(
    session: AsyncSession,
) -> None:
    """The entry names the breached test the scan saw; the next quarter's figures add a new test
    row, also breached, for the same covenant. The covenant is still in breach, so the entry is
    not stale."""
    from app.models import CovenantTest
    from app.models.enums import CovenantTestStatus

    today = utcnow().date()
    tests = await watchlist.breached_latest_tests(session, PEARL)
    assert tests, "Pearl Bay's seeded breach"
    latest = tests[0][1]
    # The test the scan saw is now the earlier one; `latest` stands for the next quarter's.
    seen = CovenantTest(
        id=uuid.uuid4(),
        facility_id=latest.facility_id,
        covenant_key=latest.covenant_key,
        test_date=latest.test_date - timedelta(days=3650),
        metric=latest.metric,
        operator=latest.operator,
        threshold=latest.threshold,
        value=latest.value,
        status=CovenantTestStatus.BREACHED,
        tested_at=utcnow(),
    )
    session.add(seen)
    await session.commit()
    try:
        pearl = await session.get(Company, PEARL)
        assert pearl is not None
        payload = {"scan": True, "from_level": "STANDARD", "reason_ids": [str(seen.id)]}
        assert await watchlist.scan_entry_stale(session, pearl, payload, today) is None
        # A reason the account has nothing of now is still gone.
        payload["reason_ids"] = [str(uuid.uuid4())]
        assert await watchlist.scan_entry_stale(session, pearl, payload, today) is not None
    finally:
        await session.execute(delete(CovenantTest).where(CovenantTest.id == seen.id))
        await session.commit()


async def test_a_persons_request_keeps_no_scan_premise(client: AsyncClient) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{NAKHEEL}/proposals/watchlist", json=_ask("REMEDIAL"))
    assert r.status_code == 202, r.text
    payload = (await _approval(client, r.json()["id"]))["proposed_payload"]
    assert payload.get("scan") is False and payload.get("premise_review_date") is None


async def test_many_reasons_still_make_a_proposal_with_bounded_evidence(
    client: AsyncClient, session: AsyncSession
) -> None:
    days = get_settings().watchlist_persist_days
    alerts = [await _high_alert(session, FALCON, age_days=days + 1 + n) for n in range(25)]
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{FALCON}/proposals/watchlist", json=_ask("WATCH"))
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    payload = item["proposed_payload"]
    assert len(payload["evidence"]) <= 20
    assert sorted(payload["reason_ids"]) == sorted(str(a) for a in alerts)
    listed = [e for e in payload["evidence"] if e["kind"] == "signal"]
    assert len(listed) == proposals.WATCH_LIST_MAX - 1
    summary = next(e for e in payload["evidence"] if e["label"] == "More reasons")
    assert summary["value"] == f"and {25 - (proposals.WATCH_LIST_MAX - 1)} more"


async def test_many_open_alerts_still_make_a_removal_proposal(
    client: AsyncClient, session: AsyncSession
) -> None:
    for n in range(25):
        session.add(
            EarlyWarningSignal(
                id=uuid.uuid4(),
                company_id=NAKHEEL,
                trigger=EwsTrigger.CASHFLOW_DROP,
                severity=Severity.MEDIUM if n % 2 else Severity.LOW,
                status=EwsStatus.OPEN,
                metrics={"source_record_ids": [str(uuid.uuid4())]},
                detected_at=utcnow() - timedelta(days=n),
            )
        )
    await session.commit()
    await login(client, "rm@demo.local")
    body = {"note": "Two quarters of accounts back on plan; stock levels normal."}
    r = await client.post(f"/api/accounts/{NAKHEEL}/proposals/watchlist-exit", json=body)
    assert r.status_code == 202, r.text
    payload = (await _approval(client, r.json()["id"]))["proposed_payload"]
    assert len(payload["evidence"]) <= 20 and len(payload["open_items"]) <= 20
    shown = payload["open_items"][:-1]
    assert len(shown) == proposals.WATCH_LIST_MAX - 1
    # The most severe first.
    assert all(i["value"].startswith("medium") for i in shown[:12])
    assert payload["open_items"][-1]["value"] == f"and {25 - len(shown)} more"


async def test_a_scan_entry_skipped_before_review_does_not_hold_its_subject(
    session: AsyncSession,
) -> None:
    """A scan's watchlist child whose evidence reload is refused (a review recorded after the scan
    queued it, so the rule no longer picks the account) ends COMPLETED with nothing proposed. It
    must not keep the scan from proposing that account and level again once the new review date
    passes: no reviewer ever saw it. Nakheel is seeded on WATCH with its review ahead, so the
    rule doesn't escalate it now."""
    from sqlalchemy import func

    from app.models import ApprovalItem
    from app.models.enums import ActionType

    today = proposals.today()
    request = WatchlistIn(
        level=WatchStatus.REMEDIAL.value,
        action_plan=watchlist.PLAN_TEMPLATE,
        review_date=today + timedelta(days=30),
        note=watchlist.SCAN_NOTE,
    )
    key = watchlist.subject_key(NAKHEEL, WatchStatus.REMEDIAL)
    run = await runtime.create_run(
        session, agent_name=proposals.AGENT, user_id=None, company_id=NAKHEEL, subject_key=key
    )
    run_id = run.id
    await session.commit()
    try:
        status = await runtime.execute(
            run_id,
            proposals.graph_input(ActionType.PLACE_ON_WATCHLIST, NAKHEEL, NAKHEEL, request),
        )
        assert status == AgentRunStatus.COMPLETED
        session.expire_all()
        done = await session.get(AgentRun, run_id)
        assert done is not None and (done.result or {}).get("outcome") == watchlist.SKIPPED
        items = await session.scalar(
            select(func.count())
            .select_from(ApprovalItem)
            .where(ApprovalItem.agent_run_id == run_id)
        )
        assert items == 0
        assert key not in await watchlist.recent_subjects(session, get_settings(), today)

        # A run that did propose (and was rejected) still holds the subject for the window.
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(result={"action": "PLACE_ON_WATCHLIST", "outcome": "rejected"})
        )
        await session.commit()
        assert key in await watchlist.recent_subjects(session, get_settings(), today)
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()
