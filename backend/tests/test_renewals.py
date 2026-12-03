"""Reviews and renewals due (banking depth, step G). Nothing renews by itself.

Seeded: Falcon Steel's second facility matures in 45 days, Dunes Freight's annual credit review
falls in 20 days and Pearl Bay's is 10 days overdue, all on Layla's book; nothing else is due.
People ask for a preparation task (CREATE_TASK through the proposal graph, once per item, routine
approval), open a renewal deal, or record the annual review; the renewals job asks for every item
nobody asked for. Booking a renewal deal updates the facility in place.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.seed import (
    RENEWAL_MATURITY_DAYS,
    RENEWAL_PLANT,
    REVIEW_DUE_DAYS,
    REVIEW_DUE_PLANT,
    REVIEW_OVERDUE_DAYS,
    REVIEW_OVERDUE_PLANT,
    build,
    sid,
)
from app.jobs import renewals as job
from app.main import create_app
from app.models import (
    AgentRun,
    AuditEvent,
    Company,
    CovenantTest,
    CreditDecision,
    Deal,
    EarlyWarningSignal,
    Facility,
    FacilityUtilization,
    Task,
)
from app.models.base import utcnow
from app.models.enums import (
    CovenantTestStatus,
    DealStage,
    EwsStatus,
    EwsTrigger,
    Product,
    Role,
    Severity,
    TaskStatus,
)
from app.services import covenants, ews_rules, proposals, renewals
from app.services import financial_math as fm
from app.services.agent_controls import AgentPaused
from tests.conftest import assert_guards_passed, login
from tests.test_agent_controls import _pause, lift_pauses  # noqa: F401

FALCON = sid("company", RENEWAL_PLANT)
FALCON_FACILITY = sid("facility", RENEWAL_PLANT, "second")
DUNES = sid("company", REVIEW_DUE_PLANT)
PEARL = sid("company", REVIEW_OVERDUE_PLANT)
SADAF = sid("company", "sadaf-build")
SADAF_FACILITY = sid("facility", "sadaf-build", "wc")
NOTE = "Year-end accounts are in; start the pack before the holidays."
TODAY = date(2026, 12, 2)
TASK_PREFIXES = ("Prepare renewal pack:", "Annual credit review:")


# ---------- the rule (pure) ----------


def _company(review: date | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        trading_name=None,
        legal_name=f"Co {uuid.uuid4().hex[:4]}",
        rm_id=None,
        currency="BHD",
        next_credit_review=review,
    )


def _facility(company: Any, maturity: date | None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        company_id=company.id,
        maturity_date=maturity,
        product=Product.TERM_LOAN,
        sanctioned_limit=Decimal("100000.00"),
    )


def test_the_windows_include_their_last_day_and_anything_overdue() -> None:
    s = get_settings()
    c = _company(TODAY + timedelta(days=s.credit_review_window_days))
    late = _company(TODAY - timedelta(days=3))
    early = _company(TODAY + timedelta(days=s.credit_review_window_days + 1))
    unset = _company(None)
    edge = _facility(c, TODAY + timedelta(days=s.renewal_window_days))
    past = _facility(c, TODAY - timedelta(days=1))
    far = _facility(c, TODAY + timedelta(days=s.renewal_window_days + 1))
    open_ended = _facility(c, None)
    deal = uuid.uuid4()
    items = renewals.reviews_due(
        [c, late, early, unset], [edge, past, far, open_ended], {edge.id: deal}, TODAY, s
    )
    assert [(i.kind, i.target_id) for i in items] == [
        ("ANNUAL_REVIEW", late.id),
        ("MATURITY", past.id),
        ("ANNUAL_REVIEW", c.id),
        ("MATURITY", edge.id),
    ]
    assert [i.days_left for i in items] == [-3, -1, s.credit_review_window_days, 90]
    by_target = {i.target_id: i for i in items}
    assert by_target[edge.id].open_renewal_deal_id == deal
    assert by_target[past.id].open_renewal_deal_id is None
    assert by_target[edge.id].subject_key == f"renewal:{edge.id}:{edge.maturity_date:%Y-%m-%d}"
    assert by_target[late.id].subject_key == f"review:{late.id}:2026-11-29"
    # A facility of an account not given is not listed.
    assert renewals.reviews_due([], [edge], {}, TODAY, s) == []


def test_the_task_is_due_two_weeks_ahead_but_never_in_the_past() -> None:
    c = _company(TODAY + timedelta(days=20))
    f = _facility(c, TODAY + timedelta(days=45))
    review, maturity = renewals.reviews_due([c], [f], {}, TODAY, get_settings())
    assert renewals.task_due(maturity, TODAY) == TODAY + timedelta(days=31)
    assert renewals.task_due(review, TODAY) == TODAY + timedelta(days=6)
    overdue = renewals.reviews_due(
        [_company(TODAY - timedelta(days=9))], [], {}, TODAY, get_settings()
    )
    assert renewals.task_due(overdue[0], TODAY) == TODAY
    assert renewals.task_title(maturity) == (
        f"Prepare renewal pack: Term loan for {c.legal_name}, matures 2027-01-16"
    )
    assert renewals.task_title(review) == f"Annual credit review: {c.legal_name}, due 2026-12-22"
    assert renewals.when_text(TODAY - timedelta(days=1), TODAY) == "2026-12-01, overdue by 1 day"
    assert renewals.when_text(TODAY, TODAY) == "2026-12-02, today"


def test_the_seed_plants_one_renewal_and_two_reviews() -> None:
    rows = build(TODAY, "x")
    companies = [r for r in rows if isinstance(r, Company)]
    facilities = [r for r in rows if isinstance(r, Facility)]
    items = renewals.reviews_due(companies, facilities, {}, TODAY, get_settings())
    assert [(i.kind, i.target_id, i.days_left) for i in items] == [
        ("ANNUAL_REVIEW", PEARL, -REVIEW_OVERDUE_DAYS),
        ("ANNUAL_REVIEW", DUNES, REVIEW_DUE_DAYS),
        ("MATURITY", FALCON_FACILITY, RENEWAL_MATURITY_DAYS),
    ]


# ---------- the flow ----------


@pytest.fixture
async def other() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


async def _restore(session: AsyncSession) -> None:
    rows = build(utcnow().date(), "x")
    seeded = {r.id: r for r in rows if isinstance(r, Company | Facility)}
    renewal_deals = list(
        await session.scalars(select(Deal.id).where(Deal.renews_facility_id.is_not(None)))
    )
    if renewal_deals:
        await session.execute(
            delete(CreditDecision).where(CreditDecision.deal_id.in_(renewal_deals))
        )
        await session.execute(delete(Deal).where(Deal.id.in_(renewal_deals)))
    await session.execute(delete(AgentRun).where(AgentRun.agent_name == proposals.AGENT))
    for prefix in TASK_PREFIXES:
        await session.execute(delete(Task).where(Task.title.startswith(prefix)))
    # A booked renewal adds a utilisation point on the booking day: back to the seeded series.
    renewed = (FALCON_FACILITY, SADAF_FACILITY)
    points = [r for r in rows if isinstance(r, FacilityUtilization) and r.facility_id in renewed]
    await session.execute(
        delete(FacilityUtilization).where(
            FacilityUtilization.facility_id.in_(renewed),
            FacilityUtilization.id.not_in([p.id for p in points]),
        )
    )
    for p in points:
        await session.merge(p)
    for fid in renewed:
        f = seeded[fid]
        await session.execute(
            update(Facility)
            .where(Facility.id == fid)
            .values(
                sanctioned_limit=f.sanctioned_limit,
                utilized_amount=f.utilized_amount,
                rate_pct=f.rate_pct,
                maturity_date=f.maturity_date,
                covenants=f.covenants,
            )
        )
    for cid in (FALCON, DUNES, PEARL, SADAF):
        await session.execute(
            update(Company)
            .where(Company.id == cid)
            .values(
                next_credit_review=seeded[cid].next_credit_review,
                kyb_status=seeded[cid].kyb_status,
            )
        )
    await session.commit()


@pytest.fixture(autouse=True)
async def clean(session: AsyncSession) -> AsyncIterator[None]:
    await _restore(session)
    yield
    await _restore(session)


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    assert run["status"] == "AWAITING_APPROVAL", run
    assert_guards_passed(run, *_guards(run))
    [approval_id] = run["approval_ids"]
    return dict((await client.get(f"/api/approvals/{approval_id}")).json())


def _guards(run: dict[str, Any]) -> set[str]:
    return {e["guard"] for e in run["trace"] if e["type"] == "guard"}


async def test_the_due_list_is_scoped_and_says_who_may_do_what(
    client: AsyncClient,
) -> None:
    await login(client, "rm@demo.local")
    items = (await client.get("/api/renewals")).json()
    assert [(i["kind"], i["company_id"], i["days_left"]) for i in items] == [
        ("ANNUAL_REVIEW", str(PEARL), -REVIEW_OVERDUE_DAYS),
        ("ANNUAL_REVIEW", str(DUNES), REVIEW_DUE_DAYS),
        ("MATURITY", str(FALCON), RENEWAL_MATURITY_DAYS),
    ]
    falcon = items[2]
    assert falcon["facility_id"] == str(FALCON_FACILITY) and falcon["product"] == "IJARA"
    assert falcon["proposal_state"] == "NOT_PROPOSED"
    assert falcon["can_propose_task"] and falcon["can_start_renewal_deal"]
    assert not any(i["can_record_review"] for i in items)
    detail = (await client.get(f"/api/accounts/{PEARL}")).json()
    assert [i["kind"] for i in detail["reviews_due"]] == ["ANNUAL_REVIEW"]
    assert detail["next_credit_review"] == (utcnow().date() - timedelta(days=10)).isoformat()

    await login(client, "credit@demo.local")
    items = (await client.get("/api/renewals")).json()
    assert len(items) == 3
    assert [i["can_record_review"] for i in items] == [True, True, False]
    assert not any(i["can_start_renewal_deal"] for i in items)
    assert all(i["can_propose_task"] for i in items)

    await login(client, "rm2@demo.local")  # Yusuf: none of these accounts
    assert (await client.get("/api/renewals")).json() == []
    assert (await client.get(f"/api/renewals?company_id={FALCON}")).status_code == 404


def test_id_lists_are_split_under_the_driver_argument_limit() -> None:
    assert list(renewals.batches([])) == []
    assert list(renewals.batches(range(5), 2)) == [[0, 1], [2, 3], [4]]
    assert renewals.IN_BATCH * 3 < 32767  # a query's IN lists stay under asyncpg's limit


async def test_the_due_list_is_the_same_however_the_ids_are_split(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every account goes in, as the job and an admin's list do; batching changes nothing."""
    companies = list(await session.scalars(select(Company).order_by(Company.legal_name)))
    today = utcnow().date()
    whole = await renewals.due_items(session, companies, today)
    info = await renewals.proposal_info(session, (i.subject_key for i in whole))
    monkeypatch.setattr(renewals, "IN_BATCH", 2)
    assert await renewals.due_items(session, companies, today) == whole
    assert await renewals.proposal_info(session, (i.subject_key for i in whole)) == info
    assert {(i.kind, i.company_id) for i in whole} >= {
        ("MATURITY", FALCON),
        ("ANNUAL_REVIEW", DUNES),
        ("ANNUAL_REVIEW", PEARL),
    }


async def test_a_renewal_task_is_asked_for_once_and_the_rm_approves_it(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    url = f"/api/facilities/{FALCON_FACILITY}/proposals/renewal-task"
    await login(client, "compliance@demo.local")
    assert (await client.post(url, json={"note": NOTE})).status_code == 403
    await login(client, "rm2@demo.local")
    assert (await client.post(url, json={"note": NOTE})).status_code == 404
    await login(client, "rm@demo.local")
    assert (await client.post(url, json={"note": "short"})).status_code == 422
    not_due = await client.post(
        f"/api/accounts/{FALCON}/proposals/review-task", json={"note": NOTE}
    )
    assert not_due.status_code == 409 and "not due" in not_due.json()["detail"]

    # Layla asks; Omar (credit) may ask too, but one request per item is enough.
    await login(other, "credit@demo.local")
    r = await other.post(url, json={"note": NOTE})
    assert r.status_code == 202, r.text
    item = await _approval(other, r.json()["id"])
    assert item["action_type"] == "CREATE_TASK" and item["origin"] == "PERSON"
    assert item["four_eyes"] is False
    p = item["proposed_payload"]
    today = utcnow().date()
    maturity = today + timedelta(days=RENEWAL_MATURITY_DAYS)
    assert p["kind"] == "MATURITY" and p["facility_id"] == str(FALCON_FACILITY)
    assert p["title"] == f"Prepare renewal pack: Ijara for Falcon Steel, matures {maturity}"
    assert p["due_date"] == (maturity - timedelta(days=14)).isoformat()
    assert p["due_on"] == maturity.isoformat()
    assert p["assignee_id"] == str(sid("user", "rm")) and p["note"] == NOTE
    labels = [e["label"] for e in p["evidence"]]
    assert labels[:2] == ["Facility", "Matures"] and "Task to open" in labels
    assert "recommend" not in p["rationale"].lower()

    again = await client.post(url, json={"note": NOTE})
    assert again.status_code == 409 and "Already proposed" in again.json()["detail"]
    [due] = [i for i in (await client.get("/api/renewals")).json() if i["kind"] == "MATURITY"]
    assert due["proposal_state"] == "WAITING" and due["approval_id"] == item["id"]
    assert due["can_propose_task"] is False

    # The evidence is locked; the RM of the account approves (routine, not four-eyes).
    resolve = f"/api/approvals/{item['id']}/resolve"
    tampered = {**p, "evidence": []}
    r = await client.post(resolve, json={"decision": "APPROVE", "payload": tampered})
    assert r.status_code == 422
    r = await client.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    session.expire_all()
    task = await session.scalar(select(Task).where(Task.title == p["title"]))
    assert task is not None and task.assignee_id == sid("user", "rm")
    assert task.due_date == maturity - timedelta(days=14)
    [due] = [i for i in (await client.get("/api/renewals")).json() if i["kind"] == "MATURITY"]
    assert due["proposal_state"] == "PROPOSED" and due["proposed_on"] == today.isoformat()
    again = await client.post(url, json={"note": NOTE})
    assert again.status_code == 409 and "Already proposed" in again.json()["detail"]
    # Nothing renewed.
    facility = await session.get(Facility, FALCON_FACILITY)
    assert facility is not None and facility.maturity_date == maturity


async def test_an_annual_review_task_for_an_overdue_review(client: AsyncClient) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/accounts/{PEARL}/proposals/review-task", json={"note": NOTE})
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    p = item["proposed_payload"]
    today = utcnow().date()
    due = today - timedelta(days=REVIEW_OVERDUE_DAYS)
    assert p["kind"] == "ANNUAL_REVIEW" and p["facility_id"] is None
    assert p["title"] == f"Annual credit review: Pearl Bay Foods, due {due}"
    assert p["due_date"] == today.isoformat()  # not in the past
    assert "overdue by 10 days" in p["evidence"][0]["value"]
    detail = (await client.get(f"/api/accounts/{PEARL}")).json()
    assert [o["action"] for o in detail["open_proposals"]] == ["CREATE_TASK"]


async def test_the_job_asks_for_each_item_once(session: AsyncSession, client: AsyncClient) -> None:
    waiting, skipped, failed = await job.run_job()
    assert (waiting, skipped, failed) == (3, 0, [])
    runs = list(
        await session.scalars(select(AgentRun).where(AgentRun.agent_name == proposals.AGENT))
    )
    assert sorted((r.subject_key or "").split(":")[0] for r in runs) == [
        "renewal",
        "review",
        "review",
    ]
    assert all(r.triggered_by_id is None for r in runs)
    await login(client, "rm@demo.local")
    approvals = (await client.get("/api/approvals?state=pending")).json()
    tasks = [
        a
        for a in approvals
        if a["action_type"] == "CREATE_TASK" and a["proposed_payload"].get("kind")
    ]
    assert len(tasks) == 3 and {a["origin"] for a in tasks} == {"SYSTEM"}
    assert {a["proposed_payload"]["note"] for a in tasks} == {renewals.JOB_NOTE}
    assert all(a["can_review"] for a in tasks)  # no initiator; the account's RM may approve

    assert await job.run_job() == (0, 3, [])
    events = await session.scalar(
        select(func.count()).where(
            AuditEvent.action == "proposal.requested", AuditEvent.actor_agent == job.ACTOR
        )
    )
    assert events == 3


async def test_the_job_starts_nothing_while_the_drafter_is_paused(
    session: AsyncSession,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        await login(c, "admin@demo.local")
        await _pause(c, proposals.AGENT)
    with pytest.raises(AgentPaused):
        await job.run_job()
    count = await session.scalar(select(func.count()).where(AgentRun.agent_name == proposals.AGENT))
    assert count == 0


async def test_a_renewal_deal_is_opened_once_by_the_rm(
    client: AsyncClient, session: AsyncSession
) -> None:
    url = f"/api/facilities/{FALCON_FACILITY}/renewal-deal"
    for email in ("credit@demo.local", "compliance@demo.local"):
        await login(client, email)
        assert (await client.post(url)).status_code == 403
    await login(client, "rm2@demo.local")
    assert (await client.post(url)).status_code == 404
    await login(client, "rm@demo.local")
    assert (await client.post(f"/api/facilities/{uuid.uuid4()}/renewal-deal")).status_code == 404
    r = await client.post(url)
    assert r.status_code == 201, r.text
    deal = r.json()
    facility = await session.get(Facility, FALCON_FACILITY)
    assert facility is not None
    assert deal["stage"] == "QUALIFICATION" and deal["product"] == "IJARA"
    assert Decimal(deal["requested_amount"]) == facility.sanctioned_limit
    assert deal["renews_facility_id"] == str(FALCON_FACILITY)
    assert deal["title"] == "Renewal: Ijara for Falcon Steel"
    assert deal["owner_name"] == "Layla Rahman"
    again = await client.post(url)
    assert again.status_code == 409 and "already open" in again.json()["detail"]
    [due] = [i for i in (await client.get("/api/renewals")).json() if i["kind"] == "MATURITY"]
    assert due["open_renewal_deal_id"] == deal["id"] and due["can_start_renewal_deal"] is False
    event = await session.scalar(
        select(AuditEvent.payload).where(
            AuditEvent.action == "deal.create", AuditEvent.entity_id == deal["id"]
        )
    )
    assert event is not None and event["renews_facility_id"] == str(FALCON_FACILITY)

    # Once it is lost, another may be opened.
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal["id"])).values(stage=DealStage.LOST)
    )
    await session.commit()
    assert (await client.post(url)).status_code == 201


async def test_booking_a_renewal_updates_the_facility_in_place(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    # The memo and its approval are covered elsewhere: put the deal straight into Approval.
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    before = await session.scalar(
        select(func.count()).select_from(Facility).where(Facility.company_id == SADAF)
    )
    await login(other, "credit@demo.local")
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "450000.00",  # above the 427,742.84 drawn
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [{"metric": "DSCR", "operator": ">=", "threshold": "1.30"}],
        "note": "Renewed on the annual review; cash flow covers the debt service.",
    }
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 201, r.text
    book = f"/api/deals/{deal_id}/book"
    r = await other.post(book, json={"initial_drawdown": "1000.00"})
    assert r.status_code == 409 and "drawn amount" in r.json()["detail"]
    r = await other.post(book, json={"initial_drawdown": "0"})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "DISBURSED"
    assert r.json()["decision"]["facility_id"] == str(SADAF_FACILITY)

    session.expire_all()
    after = await session.scalar(
        select(func.count()).select_from(Facility).where(Facility.company_id == SADAF)
    )
    assert after == before  # no second facility
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None
    today = datetime.now(UTC).date()
    assert facility.sanctioned_limit == Decimal("450000.00")
    assert facility.rate_pct == Decimal("6.50")
    assert facility.maturity_date == fm.add_months(today, 24)
    # A new covenant takes effect on the booking day: no period before it is tested.
    assert facility.covenants == [
        {
            "metric": "DSCR",
            "operator": ">=",
            "threshold": "1.30",
            "frequency": "QUARTERLY",
            "effective_from": today.isoformat(),
        }
    ]
    event = await session.scalar(
        select(AuditEvent.payload).where(
            AuditEvent.action == "facility.renewed", AuditEvent.entity_id == str(SADAF_FACILITY)
        )
    )
    assert event is not None and event["deal_id"] == deal_id
    assert event["after"]["sanctioned_limit"] == "450000.00"
    assert event["before"]["sanctioned_limit"] != event["after"]["sanctioned_limit"]
    assert event["booked_on"] == today.isoformat()
    assert (await other.post(book, json={"initial_drawdown": "0"})).status_code == 409


async def test_a_renewal_to_a_lower_limit_raises_no_utilisation_spike(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """Sadaf's working-capital line has drawn 45 to 88% of its limit for six months. Renewed at
    just above the drawn amount (about 99%), the old points are still measured against the old
    limit, so the next scan raises no UTILIZATION_SPIKE for it."""
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None
    old_limit, drawn = facility.sanctioned_limit, facility.utilized_amount
    new_limit = (drawn * Decimal("1.01")).quantize(Decimal("0.01"))
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    await login(other, "credit@demo.local")
    decision = {
        "outcome": "APPROVED",
        "approved_amount": str(new_limit),
        "tenor_months": 12,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [{"metric": "DSCR", "operator": ">=", "threshold": "1.30"}],
        "note": "Renewed at current usage.",
    }
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 201, r.text
    r = await other.post(f"/api/deals/{deal_id}/book", json={"initial_drawdown": "0"})
    assert r.status_code == 200, r.text

    session.expire_all()
    today = datetime.now(UTC).date()
    # The run under the new limit starts with a point on the booking day at the drawn amount.
    point = await session.scalar(
        select(FacilityUtilization).where(
            FacilityUtilization.facility_id == SADAF_FACILITY, FacilityUtilization.as_of == today
        )
    )
    assert point is not None and point.utilized_amount == drawn
    [inp] = [i for i in await ews_rules.load_inputs(session) if i.company.id == SADAF]
    assert (today, old_limit) in inp.limit_changes[SADAF_FACILITY]
    spikes = ews_rules.utilization_spikes(inp, get_settings())
    assert [f for f in spikes if SADAF_FACILITY in f.source_record_ids] == []
    # The account page measures each point against the limit in force when it was recorded.
    body = (await client.get(f"/api/accounts/{SADAF}/facilities")).json()
    wc = next(f for f in body if f["id"] == str(SADAF_FACILITY))
    old = [Decimal(p["utilization_pct"]) for p in wc["history"] if p["as_of"] < str(today)]
    assert old and max(old) <= Decimal("90")
    assert wc["days_above_alert_threshold"] == 0


async def test_a_renewal_that_leaves_out_a_covenant_must_confirm_dropping_it(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    dscr = {"metric": "DSCR", "operator": ">=", "threshold": "1.25"}
    await session.execute(
        update(Facility).where(Facility.id == SADAF_FACILITY).values(covenants=[dscr])
    )
    await session.commit()
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    await login(other, "credit@demo.local")
    detail = (await other.get(f"/api/deals/{deal_id}")).json()
    # The form can start from the covenants the facility carries now.
    assert detail["renewed_covenants"] == [
        {"metric": "DSCR", "operator": ">=", "threshold": "1.25", "frequency": "QUARTERLY"}
    ]
    assert detail["covenants_dropped_on_booking"] == []
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "450000.00",
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [],
        "note": "Renewed on the annual review; cash flow covers the debt service.",
    }
    assert (await other.post(f"/api/deals/{deal_id}/decision", json=decision)).status_code == 201
    detail = (await other.get(f"/api/deals/{deal_id}")).json()
    assert detail["covenants_dropped_on_booking"] == ["DSCR>=1.25"]
    # Leaving the covenant out is not enough to remove it: booking says so.
    book = f"/api/deals/{deal_id}/book"
    r = await other.post(book, json={"initial_drawdown": "0"})
    assert r.status_code == 409 and "DSCR>=1.25" in r.json()["detail"], r.text
    session.expire_all()
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None and facility.covenants == [dscr]
    # Confirmed: the covenant is removed, and the audit names it.
    r = await other.post(book, json={"initial_drawdown": "0", "drop_covenants": ["DSCR>=1.25"]})
    assert r.status_code == 200, r.text
    session.expire_all()
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None and facility.covenants == []
    events = await session.scalars(
        select(AuditEvent.payload).where(
            AuditEvent.action == "facility.renewed", AuditEvent.entity_id == str(SADAF_FACILITY)
        )
    )
    [event] = [e for e in events if e["deal_id"] == deal_id]
    assert event["covenants_removed"] == ["DSCR>=1.25"]


async def test_a_renewal_that_only_changes_a_covenants_frequency_must_confirm_it(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """Same metric, operator and threshold on another frequency re-books the covenant from today,
    so its earlier tests (an open breach included) stop being in force: as good as dropping the
    breach, so it is confirmed like a removal."""
    dscr = {"metric": "DSCR", "operator": ">=", "threshold": "1.25", "frequency": "QUARTERLY"}
    await session.execute(
        update(Facility).where(Facility.id == SADAF_FACILITY).values(covenants=[dscr])
    )
    await session.commit()
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    await login(other, "credit@demo.local")
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "450000.00",
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [{**dscr, "frequency": "ANNUAL"}],
        "note": "Renewed on the annual review; covenant tested yearly from now on.",
    }
    assert (await other.post(f"/api/deals/{deal_id}/decision", json=decision)).status_code == 201
    detail = (await other.get(f"/api/deals/{deal_id}")).json()
    assert detail["covenants_dropped_on_booking"] == ["DSCR>=1.25"]
    book = f"/api/deals/{deal_id}/book"
    r = await other.post(book, json={"initial_drawdown": "0"})
    assert r.status_code == 409, r.text
    assert "DSCR>=1.25" in r.json()["detail"] and "test frequency" in r.json()["detail"]
    session.expire_all()
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None and facility.covenants == [dscr]

    r = await other.post(book, json={"initial_drawdown": "0", "drop_covenants": ["DSCR>=1.25"]})
    assert r.status_code == 200, r.text
    session.expire_all()
    facility = await session.get(Facility, SADAF_FACILITY)
    today = datetime.now(UTC).date()
    assert facility is not None
    [booked] = facility.covenants
    assert covenants.covenant_key(booked) == "DSCR>=1.25"
    assert (booked["frequency"], booked["effective_from"]) == ("ANNUAL", today.isoformat())
    events = await session.scalars(
        select(AuditEvent.payload).where(
            AuditEvent.action == "facility.renewed", AuditEvent.entity_id == str(SADAF_FACILITY)
        )
    )
    [event] = [e for e in events if e["deal_id"] == deal_id]
    assert event["covenants_removed"] == [] and event["covenants_retermed"] == ["DSCR>=1.25"]


async def test_a_renewal_resolves_the_breach_alerts_of_covenants_it_drops_or_reterms(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """A renewal that removes a breached covenant, or moves one to another test frequency, ends
    its breach: the open alert citing that test is resolved on booking (audited, named in the
    renewal's audit) so it stops blocking a watchlist exit or feeding the scan. An alert on a
    covenant the renewal keeps unchanged stays open."""
    dropped = {"metric": "DSCR", "operator": ">=", "threshold": "1.37", "frequency": "QUARTERLY"}
    retermed = {"metric": "DSCR", "operator": ">=", "threshold": "1.11", "frequency": "QUARTERLY"}
    kept = {"metric": "DEBT_TO_EBITDA", "operator": "<=", "threshold": "3.9"}
    await session.execute(
        update(Facility)
        .where(Facility.id == SADAF_FACILITY)
        .values(covenants=[dropped, retermed, kept])
    )
    await session.commit()
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None
    test_ids: list[uuid.UUID] = []
    signal_ids: dict[str, uuid.UUID] = {}
    for c in (dropped, retermed, kept):
        key = covenants.covenant_key(c)
        when = covenants.scheduled_dates(facility, c, utcnow().date())[-1]
        test = CovenantTest(
            id=uuid.uuid4(),
            facility_id=SADAF_FACILITY,
            covenant_key=key,
            test_date=when,
            metric=c["metric"],
            operator=c["operator"],
            threshold=Decimal(c["threshold"]),
            value=Decimal("0.5") if c["operator"] == ">=" else Decimal("9"),
            status=CovenantTestStatus.BREACHED,
            tested_at=utcnow(),
        )
        signal = EarlyWarningSignal(
            id=uuid.uuid4(),
            company_id=SADAF,
            trigger=EwsTrigger.COVENANT_BREACH,
            severity=Severity.HIGH,
            status=EwsStatus.OPEN,
            metrics={"source_record_ids": [str(SADAF_FACILITY), str(test.id)]},
            detected_at=utcnow(),
        )
        session.add_all([test, signal])
        test_ids.append(test.id)
        signal_ids[key] = signal.id
    await session.commit()
    try:
        await login(client, "rm@demo.local")
        r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
        assert r.status_code == 201, r.text
        deal_id = r.json()["id"]
        await session.execute(
            update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
        )
        await session.commit()
        await login(other, "credit@demo.local")
        decision = {
            "outcome": "APPROVED",
            "approved_amount": "450000.00",
            "tenor_months": 24,
            "rate_pct": "6.50",
            "conditions": [],
            "covenants": [
                {"metric": "DSCR", "operator": ">=", "threshold": "1.10"},
                {**retermed, "frequency": "ANNUAL"},
                kept,
            ],
            "note": "Renewed on the annual review with a lower cover covenant.",
        }
        r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
        assert r.status_code == 201, r.text
        confirm = ["DSCR>=1.37", "DSCR>=1.11"]
        r = await other.post(
            f"/api/deals/{deal_id}/book", json={"initial_drawdown": "0", "drop_covenants": confirm}
        )
        assert r.status_code == 200, r.text

        session.expire_all()
        gone = [signal_ids["DSCR>=1.37"], signal_ids["DSCR>=1.11"]]
        for sid_ in gone:
            sig = await session.get(EarlyWarningSignal, sid_)
            assert sig is not None and sig.status == EwsStatus.RESOLVED
            assert sig.resolved_by_id == sid("user", "credit") and sig.resolved_at is not None
            assert sig.resolution_note and deal_id in sig.resolution_note
        still = await session.get(EarlyWarningSignal, signal_ids[covenants.covenant_key(kept)])
        assert still is not None and still.status == EwsStatus.OPEN
        resolved_events = list(
            await session.scalars(
                select(AuditEvent.payload).where(
                    AuditEvent.action == "ews.resolved",
                    AuditEvent.entity_id.in_([str(s) for s in gone]),
                )
            )
        )
        assert len(resolved_events) == 2
        assert {e["via"] for e in resolved_events} == {"renewal booking"}
        assert {e["deal_id"] for e in resolved_events} == {deal_id}
        events = await session.scalars(
            select(AuditEvent.payload).where(
                AuditEvent.action == "facility.renewed",
                AuditEvent.entity_id == str(SADAF_FACILITY),
            )
        )
        [event] = [e for e in events if e["deal_id"] == deal_id]
        assert sorted(event["signals_resolved"]) == sorted(str(s) for s in gone)
    finally:
        await session.rollback()
        await session.execute(
            delete(EarlyWarningSignal).where(EarlyWarningSignal.id.in_(signal_ids.values()))
        )
        await session.execute(delete(CovenantTest).where(CovenantTest.id.in_(test_ids)))
        await session.commit()


def test_only_a_frequency_change_or_a_removal_needs_confirming() -> None:
    from app.services import credit

    Decision = CreditDecision

    q = {"metric": "DSCR", "operator": ">=", "threshold": "1.25", "frequency": "QUARTERLY"}
    lev = {"metric": "DEBT_TO_EBITDA", "operator": "<=", "threshold": "3.5"}  # quarterly
    fac = Facility(covenants=[q, lev])
    same = Decision(covenants=[{**q, "threshold": "1.250"}, {**lev, "frequency": "QUARTERLY"}])
    assert credit.dropped_covenants(same, fac) == []
    retermed = Decision(covenants=[{**q, "frequency": "ANNUAL"}, lev])
    assert credit.retermed_covenants(retermed, fac) == ["DSCR>=1.25"]
    assert credit.removed_covenants(retermed, fac) == []
    assert credit.dropped_covenants(retermed, fac) == ["DSCR>=1.25"]
    removed = Decision(covenants=[{**q, "frequency": "ANNUAL"}])
    assert credit.dropped_covenants(removed, fac) == ["DEBT_TO_EBITDA<=3.5", "DSCR>=1.25"]


async def test_the_admin_who_opened_a_renewal_deal_cant_decide_it(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """An admin-opened renewal deal is owned by the account's RM, but the admin who opened it is
    still excluded from its credit decision (and so can't book it either)."""
    await login(client, "admin@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    assert r.json()["owner_name"] == "Layla Rahman"  # the account's RM owns it
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "700000.00",
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [],
        "note": "Renewed on the annual review; cash flow covers the debt service.",
    }
    detail = (await client.get(f"/api/deals/{deal_id}")).json()
    opener = "The person who opened this deal can't record its credit decision"
    assert opener in detail["decision_blockers"]
    r = await client.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 409 and opener in r.json()["detail"]
    # Nor when the account has no RM: the opener is still excluded.
    await session.execute(update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(owner_id=None))
    await session.commit()
    r = await client.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 409 and opener in r.json()["detail"]
    # A credit officer who did not open it may.
    await login(other, "credit@demo.local")
    assert (await other.get(f"/api/deals/{deal_id}")).json()["decision_blockers"] == []
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 201, r.text


async def test_a_renewal_below_the_drawn_amount_is_refused_when_decided(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """A renewal keeps the drawn amount and the app records no paydown, so a limit below it is
    refused when the decision is recorded (a decision is recorded once): the deal never gets
    stuck in Approval with a decision that can't be booked."""
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    await login(other, "credit@demo.local")
    # The form shows the drawn amount the limit must cover.
    detail = (await other.get(f"/api/deals/{deal_id}")).json()
    assert Decimal(detail["renewed_utilized_amount"]) == Decimal("427742.84")
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "300000.00",  # below the 427,742.84 drawn
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [],
        "note": "Renewed at a lower limit.",
    }
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 409, r.text
    assert "below the facility's drawn amount (427742.84)" in r.json()["detail"]
    session.expire_all()
    assert (
        await session.scalar(
            select(func.count())
            .select_from(CreditDecision)
            .where(CreditDecision.deal_id == uuid.UUID(deal_id))
        )
        == 0
    )

    # At or above the drawn amount it is recorded; if the drawn amount grew before booking, the
    # booking says what the user can do.
    decision["approved_amount"] = "430000.00"
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 201, r.text
    await session.execute(
        update(Facility)
        .where(Facility.id == SADAF_FACILITY)
        .values(utilized_amount=Decimal("440000.00"))
    )
    await session.commit()
    r = await other.post(f"/api/deals/{deal_id}/book", json={"initial_drawdown": "0"})
    assert r.status_code == 409 and "below the drawn amount" in r.json()["detail"], r.text
    assert "Move this deal to Lost" in r.json()["detail"]
    session.expire_all()
    facility = await session.get(Facility, SADAF_FACILITY)
    assert facility is not None and facility.sanctioned_limit == Decimal("683375.00")
    deal = await session.get(Deal, uuid.UUID(deal_id))
    assert deal is not None and deal.stage == DealStage.APPROVAL


async def test_an_orphaned_run_stops_holding_its_subject(
    client: AsyncClient, session: AsyncSession
) -> None:
    from app.agents import runtime
    from app.models.enums import ActionType, AgentRunStatus

    facility = await session.get(Facility, FALCON_FACILITY)
    assert facility is not None and facility.maturity_date is not None
    key = proposals.subject_key_for(
        ActionType.CREATE_TASK,
        kind=renewals.MATURITY,
        target_id=FALCON_FACILITY,
        due_on=facility.maturity_date,
    )
    # A run committed, then the process stopped before the graph ran: it stays RUNNING.
    orphan = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        company_id=FALCON,
        status=AgentRunStatus.RUNNING,
        trace=[],
        subject_key=key,
    )
    orphan_id = orphan.id  # read before `expire_all`: an expired attribute would load lazily
    session.add(orphan)
    await session.commit()
    url = f"/api/facilities/{FALCON_FACILITY}/proposals/renewal-task"
    await login(client, "rm@demo.local")
    # Recent: it may still be running, so it holds the subject.
    r = await client.post(url, json={"note": NOTE})
    assert r.status_code == 409, r.text

    # Untouched for longer than STALE_RUN_AFTER: it failed, and the item can be asked for.
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    assert (await renewals.proposal_info(session, [key]))[key].state == "WAITING"
    await session.execute(update(AgentRun).where(AgentRun.id == orphan_id).values(updated_at=old))
    await session.commit()
    # The due list no longer shows it waiting, so the RM can ask (which sweeps it).
    after = (await renewals.proposal_info(session, [key])).get(key)
    assert after is None or after.state != "WAITING"
    r = await client.post(url, json={"note": NOTE})
    assert r.status_code == 202, r.text
    session.expire_all()
    failed = await session.get(AgentRun, orphan_id)
    assert failed is not None and failed.status == AgentRunStatus.FAILED
    assert failed.finished_at is not None
    assert failed.trace[-1]["type"] == "error" and failed.trace[-1]["error"] == runtime.ORPHANED
    new = await session.get(AgentRun, uuid.UUID(r.json()["id"]))
    assert new is not None and new.subject_key == key


async def test_an_item_left_by_a_failed_run_cant_be_approved_and_is_closed_by_the_sweep(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The item is committed before the run is marked AWAITING_APPROVAL: a process that stops in
    between leaves a PENDING item on a RUNNING run, which the sweep later fails. Approving it
    would apply nothing, so it is refused, and the sweep closes it."""
    from app.agents import runtime
    from app.models import ApprovalItem
    from app.models.enums import AgentRunStatus, ApprovalStatus
    from app.services.preconditions import RUN_NOT_WAITING

    url = f"/api/facilities/{FALCON_FACILITY}/proposals/renewal-task"
    await login(client, "rm@demo.local")
    r = await client.post(url, json={"note": NOTE})
    assert r.status_code == 202, r.text
    run_id = uuid.UUID(r.json()["id"])
    item = await _approval(client, str(run_id))
    item_id = uuid.UUID(item["id"])
    # The process stopped before the run was marked AWAITING_APPROVAL, long enough ago.
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    await session.execute(
        update(AgentRun)
        .where(AgentRun.id == run_id)
        .values(status=AgentRunStatus.RUNNING, updated_at=old)
    )
    await session.commit()
    card = (await client.get(f"/api/approvals/{item_id}")).json()
    assert card["approve_blocker"] == RUN_NOT_WAITING
    resolve = f"/api/approvals/{item_id}/resolve"
    r = await client.post(resolve, json={"decision": "APPROVE"})
    assert r.status_code == 409 and r.json()["detail"] == RUN_NOT_WAITING

    # Asking again sweeps the dead run: its item is closed, so only the new one waits.
    r = await client.post(url, json={"note": NOTE})
    assert r.status_code == 202, r.text
    session.expire_all()
    failed = await session.get(AgentRun, run_id)
    assert failed is not None and failed.status == AgentRunStatus.FAILED
    closed = await session.get(ApprovalItem, item_id)
    assert closed is not None and closed.status == ApprovalStatus.REJECTED
    assert closed.review_note == runtime.ORPHANED_ITEM_NOTE and closed.reviewer_id is None
    assert closed.resolved_at is not None
    event = await session.scalar(
        select(AuditEvent.payload).where(
            AuditEvent.action == "approval.resolved", AuditEvent.entity_id == str(item_id)
        )
    )
    assert event is not None and event["orphaned_run_id"] == str(run_id)
    assert event["decision"] == "REJECTED"
    new_items = list(
        await session.scalars(
            select(ApprovalItem.status).where(
                ApprovalItem.agent_run_id == uuid.UUID(r.json()["id"])
            )
        )
    )
    assert new_items == [ApprovalStatus.PENDING]


async def test_a_run_that_fails_after_proposing_closes_its_item(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run's end can't be recorded (`execute`'s failure path): it ends FAILED and the item it
    proposed is closed, not left waiting for an approval that would apply nothing."""
    from app.agents import runtime
    from app.agents.context import Tracer
    from app.models import ApprovalItem
    from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus

    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        status=AgentRunStatus.RUNNING,
        trace=[],
    )
    run_id = run.id
    session.add(run)
    await session.flush()
    item = ApprovalItem(
        id=uuid.uuid4(),
        agent_run_id=run_id,
        thread_id=run.thread_id,
        idempotency_key=f"{run.thread_id}:CREATE_TASK:x",
        action_type=ActionType.CREATE_TASK,
        proposed_payload={"company_id": str(FALCON), "title": "Call the client"},
        status=ApprovalStatus.PENDING,
    )
    item_id = item.id
    session.add(item)
    await session.commit()

    async def drive(*_: Any) -> tuple[AgentRunStatus, None]:
        return AgentRunStatus.AWAITING_APPROVAL, None

    real_flush = runtime._flush

    async def flush(rid: uuid.UUID, tracer: Tracer, status: Any = None, result: Any = None) -> None:
        if status == AgentRunStatus.AWAITING_APPROVAL:
            raise RuntimeError("uq_agent_runs_inflight_subject")
        await real_flush(rid, tracer, status, result)

    monkeypatch.setattr(runtime, "_drive", drive)
    monkeypatch.setattr(runtime, "_flush", flush)
    try:
        assert await runtime.execute(run_id, {}) == AgentRunStatus.FAILED
        session.expire_all()
        closed = await session.get(ApprovalItem, item_id)
        assert closed is not None and closed.status == ApprovalStatus.REJECTED
        assert closed.review_note == runtime.ORPHANED_ITEM_NOTE
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def _approved_on_a_running_run(
    session: AsyncSession, status: Any, subject_key: str | None = None
) -> tuple[uuid.UUID, uuid.UUID]:
    """A RUNNING proposal run whose item a reviewer has approved (resolve committed the decision
    and moved the run to RUNNING), with nothing applied yet. Returns (run id, item id)."""
    from app.models import ApprovalItem
    from app.models.enums import ActionType, AgentRunStatus

    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        status=AgentRunStatus.RUNNING,
        trace=[],
        subject_key=subject_key,
    )
    session.add(run)
    await session.flush()
    item = ApprovalItem(
        id=uuid.uuid4(),
        agent_run_id=run.id,
        thread_id=run.thread_id,
        idempotency_key=f"{run.thread_id}:REQUEST_COVENANT_WAIVER:x",
        action_type=ActionType.REQUEST_COVENANT_WAIVER,
        proposed_payload={"company_id": str(FALCON)},
        status=status,
        reviewer_id=sid("user", "credit"),
        resolved_at=utcnow(),
    )
    session.add(item)
    await session.commit()
    return run.id, item.id


async def _apply_failed_events(session: AsyncSession, item_id: uuid.UUID) -> list[Any]:
    return list(
        await session.scalars(
            select(AuditEvent.payload).where(
                AuditEvent.action == "approval.apply_failed",
                AuditEvent.entity_id == str(item_id),
            )
        )
    )


async def test_an_approval_whose_run_fails_before_applying_says_nothing_was_applied(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run fails after the decision and before the applier ran: the item is recorded as
    never applied (once), and the card says so instead of 'nothing applied yet'."""
    from app.agents import runtime
    from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus
    from app.services import outcomes

    run_id, item_id = await _approved_on_a_running_run(session, ApprovalStatus.APPROVED)

    async def drive(*_: Any) -> Any:
        raise RuntimeError("deadlock detected")

    monkeypatch.setattr(runtime, "_drive", drive)
    try:
        assert await runtime.execute(run_id, {}) == AgentRunStatus.FAILED
        session.expire_all()
        [event] = await _apply_failed_events(session, item_id)
        assert event["failed_run_id"] == str(run_id) and event["decision"] == "APPROVED"
        assert event["note"] == runtime.APPLY_FAILED_NOTE
        results = await outcomes.applied_results(session, [item_id])
        assert results[item_id] == {"failed": runtime.APPLY_FAILED_NOTE}
        sentence = outcomes.describe(
            ActionType.REQUEST_COVENANT_WAIVER,
            ApprovalStatus.APPROVED,
            results[item_id],
            reviewer_name=None,
            holders={},
        )
        assert sentence == "Approved, but nothing was applied: the run failed. Ask again"
        # Once: the after-execute check running again records nothing more.
        await runtime._close_items_if_failed(run_id)
        assert len(await _apply_failed_events(session, item_id)) == 1
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_the_sweep_records_an_approval_its_stale_run_never_applied(
    session: AsyncSession,
) -> None:
    """The process stopped after the decision was committed: the run stays RUNNING until the
    sweep fails it, which records the approved item as never applied."""
    from app.agents import runtime
    from app.models.enums import ApprovalStatus

    key = f"test-apply-failed:{uuid.uuid4()}"
    run_id, item_id = await _approved_on_a_running_run(
        session, ApprovalStatus.EDITED_AND_APPROVED, subject_key=key
    )
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    await session.execute(update(AgentRun).where(AgentRun.id == run_id).values(updated_at=old))
    await session.commit()
    try:
        assert await runtime.fail_stale_runs(session, subject_key=key) == [run_id]
        await session.commit()
        [event] = await _apply_failed_events(session, item_id)
        assert event["decision"] == "EDITED_AND_APPROVED"
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_a_renewal_or_review_task_goes_stale_once_its_date_moved(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """Asked for against a maturity or review date: once the facility is renewed or the review
    recorded, the task is obsolete, so it can't be approved (and the applier skips it)."""
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    await login(client, "rm@demo.local")
    r = await client.post(
        f"/api/facilities/{FALCON_FACILITY}/proposals/renewal-task", json={"note": NOTE}
    )
    assert r.status_code == 202, r.text
    renewal = await _approval(client, r.json()["id"])
    r = await client.post(f"/api/accounts/{PEARL}/proposals/review-task", json={"note": NOTE})
    assert r.status_code == 202, r.text
    review = await _approval(client, r.json()["id"])
    assert renewal["approve_blocker"] is None and review["approve_blocker"] is None

    # The facility was renewed (its maturity moved) and credit recorded Pearl Bay's review.
    renewed_to = utcnow().date() + timedelta(days=730)
    await session.execute(
        update(Facility).where(Facility.id == FALCON_FACILITY).values(maturity_date=renewed_to)
    )
    await session.commit()
    await login(other, "credit@demo.local")
    r = await other.post(
        f"/api/accounts/{PEARL}/credit-review",
        json={"note": "Reviewed the year's accounts and the covenant position."},
    )
    assert r.status_code == 200, r.text

    card = (await client.get(f"/api/approvals/{renewal['id']}")).json()
    assert card["approve_blocker"].startswith(
        f"The facility no longer matures on {renewal['proposed_payload']['due_on']}"
    )
    assert card["approve_blocker"].endswith("You can reject this.")
    card = (await client.get(f"/api/approvals/{review['id']}")).json()
    assert card["approve_blocker"].startswith(
        f"The annual review is no longer due on {review['proposed_payload']['due_on']}"
    )
    for item in (renewal, review):
        r = await client.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
        assert r.status_code == 409, r.text

    # Approved in a race with the check: the applier skips it and opens no task.
    schema, apply = ACTIONS[ActionType.CREATE_TASK]
    stored = await session.get(ApprovalItem, uuid.UUID(renewal["id"]))
    assert stored is not None
    out = await apply(session, stored, schema.model_validate(stored.proposed_payload))
    assert out["skipped"].startswith("The facility no longer matures on")
    await session.rollback()
    title = renewal["proposed_payload"]["title"]
    assert (
        await session.scalar(select(func.count()).select_from(Task).where(Task.title == title)) == 0
    )

    r = await client.post(
        f"/api/approvals/{renewal['id']}/resolve",
        json={"decision": "REJECT", "note": "Renewed already"},
    )
    assert r.status_code == 200, r.text


async def test_the_task_applier_waits_for_a_writer_moving_the_date(session: AsyncSession) -> None:
    """The applier's stale check runs under the company lock (and the facility lock for a
    renewal), so it waits for a booking or a recorded review moving the date and then skips,
    instead of reading the old date and opening a task for it."""
    from app.agents.actions import ACTIONS
    from app.db.session import get_sessionmaker
    from app.models import ApprovalItem
    from app.models.enums import ActionType
    from app.services import locks

    schema, apply = ACTIONS[ActionType.CREATE_TASK]
    sm = get_sessionmaker()

    async def race(payload: dict[str, Any], move: Any, expect: str) -> None:
        # Not stored: the applier only derives the task id from it.
        item = ApprovalItem(id=uuid.uuid4(), initiator_id=None, proposed_payload=payload)
        async with sm() as writer, sm() as applier:
            try:
                await move(writer)
                await writer.flush()
                run = asyncio.ensure_future(apply(applier, item, schema.model_validate(payload)))
                await asyncio.sleep(0.5)
                assert not run.done()  # waiting for the writer's row lock
                await writer.commit()
                out = await asyncio.wait_for(run, timeout=10)
                assert out.get("skipped", "").startswith(expect), out
                await applier.flush()
                assert (
                    await applier.scalar(
                        select(func.count()).select_from(Task).where(Task.title == payload["title"])
                    )
                    == 0
                )
            finally:
                await applier.rollback()
                await writer.rollback()

    # Recording the annual review: holds the company row and moves the next review.
    dunes = await session.get(Company, DUNES)
    assert dunes is not None and dunes.next_credit_review is not None
    review_on = dunes.next_credit_review

    async def record_review(writer: AsyncSession) -> None:
        company = await locks.lock_company(writer, DUNES)
        assert company is not None
        company.next_credit_review = review_on + timedelta(days=365)

    facility = await session.get(Facility, FALCON_FACILITY)
    assert facility is not None and facility.maturity_date is not None
    matures_on = facility.maturity_date

    # Booking the renewal: holds the facility row and moves the maturity.
    async def book_renewal(writer: AsyncSession) -> None:
        row = await writer.get(Facility, FALCON_FACILITY, with_for_update=True)
        assert row is not None
        row.maturity_date = matures_on + timedelta(days=730)

    try:
        await race(
            {
                "company_id": str(DUNES),
                "title": f"Annual credit review: race {uuid.uuid4().hex[:6]}",
                "kind": "ANNUAL_REVIEW",
                "due_on": review_on.isoformat(),
            },
            record_review,
            "The annual review is no longer due on",
        )
        await race(
            {
                "company_id": str(FALCON),
                "title": f"Prepare renewal pack: race {uuid.uuid4().hex[:6]}",
                "kind": "MATURITY",
                "facility_id": str(FALCON_FACILITY),
                "due_on": matures_on.isoformat(),
            },
            book_renewal,
            "The facility no longer matures on",
        )
    finally:
        await session.execute(
            update(Company).where(Company.id == DUNES).values(next_credit_review=review_on)
        )
        await session.execute(
            update(Facility).where(Facility.id == FALCON_FACILITY).values(maturity_date=matures_on)
        )
        await session.commit()


async def test_the_startup_sweep_fails_only_old_running_runs(session: AsyncSession) -> None:
    from app.agents import runtime
    from app.main import fail_orphaned_runs
    from app.models.enums import AgentRunStatus

    def run(age: timedelta) -> AgentRun:
        return AgentRun(
            id=uuid.uuid4(),
            thread_id=f"proposal:{uuid.uuid4()}",
            agent_name=proposals.AGENT,
            status=AgentRunStatus.RUNNING,
            trace=[],
            created_at=utcnow() - age,
            updated_at=utcnow() - age,
        )

    old, live = run(runtime.STALE_RUN_AFTER + timedelta(minutes=5)), run(timedelta(minutes=1))
    # Ids read before `expire_all`: an expired attribute would load lazily, outside the greenlet.
    old_id, live_id = old.id, live.id
    session.add_all([old, live])
    await session.commit()
    try:
        await fail_orphaned_runs()
        session.expire_all()
        swept, kept = await session.get(AgentRun, old_id), await session.get(AgentRun, live_id)
        assert swept is not None and swept.status == AgentRunStatus.FAILED
        assert kept is not None and kept.status == AgentRunStatus.RUNNING
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id.in_([old_id, live_id])))
        await session.commit()


async def test_a_queued_run_swept_as_orphaned_is_not_run_when_its_turn_comes(
    session: AsyncSession,
) -> None:
    from app.agents import runtime
    from app.models import ApprovalItem
    from app.models.enums import AgentRunStatus

    started, _ = await job.start_due(session)
    await session.commit()
    ids = [run.id for run, _ in started]
    assert ids
    # The queue sat untouched past STALE_RUN_AFTER and another process swept it.
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    await session.execute(update(AgentRun).where(AgentRun.id.in_(ids)).values(updated_at=old))
    await session.commit()
    assert set(await runtime.fail_stale_runs(session)) >= set(ids)
    await session.commit()
    # Its turn comes: the run stays FAILED and proposes nothing (no second approval item).
    for run, graph_input in started:
        assert await runtime.execute(run.id, graph_input) == AgentRunStatus.FAILED
    session.expire_all()
    runs = list(await session.scalars(select(AgentRun).where(AgentRun.id.in_(ids))))
    assert {r.status for r in runs} == {AgentRunStatus.FAILED}
    assert all(r.trace[-1]["error"] == runtime.ORPHANED for r in runs)
    items = await session.scalar(
        select(func.count()).select_from(ApprovalItem).where(ApprovalItem.agent_run_id.in_(ids))
    )
    assert items == 0


async def test_a_queue_kept_alive_is_not_swept(session: AsyncSession) -> None:
    from app.agents import runtime
    from app.models.enums import AgentRunStatus

    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=1)
    queued = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        status=AgentRunStatus.RUNNING,
        trace=[],
        created_at=old,
        updated_at=old,
    )
    queued_id = queued.id
    session.add(queued)
    await session.commit()
    try:
        async with runtime.keep_alive([queued_id], every=timedelta(milliseconds=50)):
            await asyncio.sleep(0.3)
        assert queued_id not in await runtime.fail_stale_runs(session)
        await session.commit()
        session.expire_all()
        kept = await session.get(AgentRun, queued_id)
        assert kept is not None and kept.status == AgentRunStatus.RUNNING
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == queued_id))
        await session.commit()


async def test_a_failed_run_is_never_brought_back_and_a_failed_finish_never_raises(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.agents import runtime
    from app.agents.context import Tracer
    from app.models.enums import AgentRunStatus

    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name=proposals.AGENT,
        status=AgentRunStatus.FAILED,
        trace=[],
    )
    run_id = run.id
    session.add(run)
    await session.commit()
    try:
        # Swept while a process still drove it: its finish keeps it FAILED, with a note.
        await runtime._flush(run_id, Tracer(), AgentRunStatus.AWAITING_APPROVAL, {"x": 1})
        session.expire_all()
        kept = await session.get(AgentRun, run_id)
        assert kept is not None and kept.status == AgentRunStatus.FAILED
        assert kept.result is None and kept.trace[-1]["error"] == "AlreadyFailed"

        # Recording the finish fails (e.g. the in-flight index): execute ends the run FAILED and
        # returns, so a caller driving a queue carries on.
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == run_id)
            .values(status=AgentRunStatus.RUNNING, trace=[])
        )
        await session.commit()

        async def drive(*_: Any) -> tuple[AgentRunStatus, None]:
            return AgentRunStatus.AWAITING_APPROVAL, None

        real_flush = runtime._flush

        async def flush(
            rid: uuid.UUID, tracer: Tracer, status: Any = None, result: Any = None
        ) -> None:
            if status == AgentRunStatus.AWAITING_APPROVAL:
                raise RuntimeError("uq_agent_runs_inflight_subject")
            await real_flush(rid, tracer, status, result)

        monkeypatch.setattr(runtime, "_drive", drive)
        monkeypatch.setattr(runtime, "_flush", flush)
        assert await runtime.execute(run_id, {}) == AgentRunStatus.FAILED
        session.expire_all()
        ended = await session.get(AgentRun, run_id)
        assert ended is not None and ended.status == AgentRunStatus.FAILED
        assert ended.trace[-1]["error"] == "RuntimeError"
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_credit_records_the_annual_review(client: AsyncClient, session: AsyncSession) -> None:
    url = f"/api/accounts/{PEARL}/credit-review"
    body = {"note": "Reviewed the year's accounts and the covenant position."}
    await login(client, "rm@demo.local")
    assert (await client.post(url, json=body)).status_code == 403
    await login(client, "credit@demo.local")
    assert (await client.post(url, json={"note": " too short "})).status_code == 422
    missing = await client.post(f"/api/accounts/{uuid.uuid4()}/credit-review", json=body)
    assert missing.status_code == 404
    r = await client.post(url, json=body)
    assert r.status_code == 200, r.text
    today = utcnow().date()
    expected = fm.add_months(today, get_settings().credit_review_interval_months)
    assert r.json()["next_credit_review"] == expected.isoformat()
    assert r.json()["reviews_due"] == []
    event = await session.scalar(
        select(AuditEvent.payload).where(
            AuditEvent.action == "company.credit_review", AuditEvent.entity_id == str(PEARL)
        )
    )
    assert event is not None
    assert event["from"] == (today - timedelta(days=REVIEW_OVERDUE_DAYS)).isoformat()
    assert event["to"] == expected.isoformat() and event["note"] == body["note"]


async def _approved_task(
    asker: AsyncClient, approver: AsyncClient, session: AsyncSession, url: str
) -> Task:
    """`asker` (credit) asks for a preparation task at `url`; `approver` (the account's RM)
    approves it. Returns the task it opened."""
    r = await asker.post(url, json={"note": NOTE})
    assert r.status_code == 202, r.text
    item = await _approval(asker, r.json()["id"])
    r = await approver.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    session.expire_all()
    task = await session.scalar(select(Task).where(Task.title == item["proposed_payload"]["title"]))
    assert task is not None and task.status == TaskStatus.OPEN
    return task


async def test_recording_the_review_closes_its_open_preparation_task(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    await login(other, "credit@demo.local")
    task = await _approved_task(
        other, client, session, f"/api/accounts/{PEARL}/proposals/review-task"
    )
    task_id = task.id
    # A manual task with the same title is the RM's own and stays open.
    manual = Task(company_id=PEARL, title=task.title, status=TaskStatus.OPEN)
    session.add(manual)
    await session.flush()
    manual_id = manual.id
    await session.commit()
    r = await other.post(
        f"/api/accounts/{PEARL}/credit-review",
        json={"note": "Reviewed the year's accounts and the covenant position."},
    )
    assert r.status_code == 200, r.text
    session.expire_all()
    assert (await session.get(Task, task_id)).status == TaskStatus.DONE  # type: ignore[union-attr]
    assert (await session.get(Task, manual_id)).status == TaskStatus.OPEN  # type: ignore[union-attr]
    events = await session.scalars(
        select(AuditEvent.payload)
        .where(AuditEvent.action == "company.credit_review", AuditEvent.entity_id == str(PEARL))
        .order_by(AuditEvent.seq)
    )
    assert [e["tasks_closed"] for e in events][-1] == [str(task_id)]


async def test_booking_the_renewal_closes_its_open_renewal_pack_task(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    # Sadaf's line matures within the renewal window, so a renewal-pack task may be asked for.
    await session.execute(
        update(Facility)
        .where(Facility.id == SADAF_FACILITY)
        .values(maturity_date=utcnow().date() + timedelta(days=30))
    )
    await session.commit()
    await login(client, "rm@demo.local")
    await login(other, "credit@demo.local")
    task = await _approved_task(
        other, client, session, f"/api/facilities/{SADAF_FACILITY}/proposals/renewal-task"
    )
    task_id = task.id
    r = await client.post(f"/api/facilities/{SADAF_FACILITY}/renewal-deal")
    assert r.status_code == 201, r.text
    deal_id = r.json()["id"]
    await session.execute(
        update(Deal).where(Deal.id == uuid.UUID(deal_id)).values(stage=DealStage.APPROVAL)
    )
    await session.commit()
    decision = {
        "outcome": "APPROVED",
        "approved_amount": "450000.00",  # above the 427,742.84 drawn
        "tenor_months": 24,
        "rate_pct": "6.50",
        "conditions": [],
        "covenants": [{"metric": "DSCR", "operator": ">=", "threshold": "1.30"}],
        "note": "Renewed on the annual review; cash flow covers the debt service.",
    }
    r = await other.post(f"/api/deals/{deal_id}/decision", json=decision)
    assert r.status_code == 201, r.text
    r = await other.post(f"/api/deals/{deal_id}/book", json={"initial_drawdown": "0"})
    assert r.status_code == 200, r.text
    session.expire_all()
    assert (await session.get(Task, task_id)).status == TaskStatus.DONE  # type: ignore[union-attr]
    events = await session.scalars(
        select(AuditEvent.payload).where(
            AuditEvent.action == "facility.renewed", AuditEvent.entity_id == str(SADAF_FACILITY)
        )
    )
    [event] = [e for e in events if e["deal_id"] == deal_id]
    assert event["tasks_closed"] == [str(task_id)]


def test_only_people_with_the_role_may_act() -> None:
    company = SimpleNamespace(rm_id=uuid.uuid4())
    rm = SimpleNamespace(id=company.rm_id, role=Role.RM)
    other_rm = SimpleNamespace(id=uuid.uuid4(), role=Role.RM)
    credit = SimpleNamespace(id=uuid.uuid4(), role=Role.CREDIT_OFFICER)
    compliance = SimpleNamespace(id=uuid.uuid4(), role=Role.COMPLIANCE)
    admin = SimpleNamespace(id=uuid.uuid4(), role=Role.ADMIN)
    deal = [
        u for u in (rm, other_rm, credit, compliance, admin) if renewals.may_start_deal(u, company)
    ]  # type: ignore[arg-type]
    assert deal == [rm, admin]
    task = [
        u for u in (rm, other_rm, credit, compliance, admin) if renewals.may_ask_task(u, company)
    ]  # type: ignore[arg-type]
    assert task == [rm, credit, admin]
    review = [u for u in (rm, credit, compliance, admin) if renewals.may_record_review(u)]  # type: ignore[arg-type]
    assert review == [credit, admin]
