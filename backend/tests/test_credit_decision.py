"""Credit decision record, conditions precedent and booking (SPEC 9: people decide credit).

Sadaf Build's deal is seeded in Approval with no decision and a complete checklist; Nakheel
Dates' disbursed deal carries the decision that booked its second facility. Every test that
changes Sadaf puts it back.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.actions import derived_id_of
from app.core.config import get_settings
from app.db.seed import build, sid
from app.db.session import get_sessionmaker
from app.models import (
    AuditEvent,
    BeneficialOwner,
    Company,
    CreditDecision,
    Deal,
    DecisionCondition,
    Facility,
    FacilityUtilization,
    Task,
)
from app.models.enums import (
    ConditionStatus,
    CreditOutcome,
    DealStage,
    EwsTrigger,
    KybStatus,
    ScreeningStatus,
    TaskSource,
    TaskStatus,
)
from app.services import audit, covenants, credit, ews_rules, locks
from app.services import financial_math as fm
from tests.conftest import login

SADAF = sid("company", "sadaf-build")  # Layla's, deal in Approval
SADAF_DEAL = sid("deal", "sadaf-build")
SADAF_OWNER = sid("owner", "sadaf-build", 0)
NAKHEEL_DEAL = sid("deal", "nakheel-dates")
OASIS_DEAL = sid("deal", "oasis-clinics")  # in underwriting
ADMIN, LAYLA = sid("user", "admin"), sid("user", "rm")

APPROVE = {
    "outcome": "APPROVED_WITH_CONDITIONS",
    "approved_amount": "250000.00",
    "tenor_months": 36,
    "rate_pct": "6.75",
    "conditions": ["Signed board resolution", "  "],
    "covenants": [{"metric": "DSCR", "operator": ">=", "threshold": "1.25"}],
    "note": "Approved on the memo; cash flow covers the new debt service.",
}


def _seeded() -> dict[str, Any]:
    rows = build(datetime.now(UTC).date(), "x")
    company = next(r for r in rows if isinstance(r, Company) and r.id == SADAF)
    deal = next(r for r in rows if isinstance(r, Deal) and r.id == SADAF_DEAL)
    return {"review": company.next_credit_review, "deal": deal}


async def _restore(session: AsyncSession) -> None:
    seeded = _seeded()
    booked = list(
        await session.scalars(
            select(CreditDecision.facility_id).where(
                CreditDecision.deal_id == SADAF_DEAL, CreditDecision.facility_id.is_not(None)
            )
        )
    )
    await session.execute(delete(CreditDecision).where(CreditDecision.deal_id == SADAF_DEAL))
    if booked:
        await session.execute(delete(Facility).where(Facility.id.in_(booked)))
    deal = seeded["deal"]
    await session.execute(
        update(Deal)
        .where(Deal.id == SADAF_DEAL)
        .values(stage=deal.stage, probability_pct=deal.probability_pct, owner_id=deal.owner_id)
    )
    await session.execute(
        update(Company).where(Company.id == SADAF).values(next_credit_review=seeded["review"])
    )
    await session.execute(
        update(BeneficialOwner)
        .where(BeneficialOwner.id == SADAF_OWNER)
        .values(sanctions_status=ScreeningStatus.CLEAR)
    )
    await session.commit()


@pytest.fixture
async def sadaf(session: AsyncSession) -> AsyncIterator[None]:
    await _restore(session)
    yield
    await _restore(session)


async def _decide(client: AsyncClient, body: dict[str, Any] | None = None) -> dict[str, Any]:
    r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json=body or APPROVE)
    assert r.status_code == 201, r.text
    return r.json()


async def test_the_seeded_decision_on_nakheel(client: AsyncClient) -> None:
    await login(client, "credit@demo.local")
    deal = (await client.get(f"/api/deals/{NAKHEEL_DEAL}")).json()
    assert deal["stage"] == "DISBURSED"
    decision = deal["decision"]
    assert decision["outcome"] == "APPROVED_WITH_CONDITIONS"
    assert decision["facility_id"] == str(sid("facility", "nakheel-dates", "second"))
    assert decision["decided_by_name"] == "Omar Faris"
    # The limit is above the amount asked for, and the decision says why.
    requested, approved = Decimal(deal["requested_amount"]), Decimal(decision["approved_amount"])
    assert approved > requested
    assert f"{requested:,.2f} requested was raised to {approved:,.2f}" in decision["note"]
    assert [c["status"] for c in decision["conditions"]] == ["MET"]
    assert decision["conditions"][0]["met_by_name"] == "Layla Rahman"
    assert deal["booking_blockers"] == []
    assert "already recorded" in " ".join(deal["decision_blockers"])


async def test_sadaf_waits_for_a_decision(client: AsyncClient, sadaf: None) -> None:
    await login(client, "credit@demo.local")
    deal = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
    assert deal["stage"] == "APPROVAL"
    assert deal["decision"] is None
    assert deal["decision_blockers"] == []
    assert deal["checklist_complete"] is True
    assert deal["allowed_stages"] == []  # not even Lost before a decision
    await login(client, "rm@demo.local")
    deal = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
    assert deal["decision_blockers"] == [
        "Only a credit officer or an admin records the credit decision"
    ]


async def test_the_amount_asked_for_is_fixed_once_the_memo_is_approved(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    """Sadaf is in Approval: the approved memo appraised its amount and the decision form starts
    from it, so the RM can't change it there (nor once a deal is booked or lost)."""
    await login(client, "rm@demo.local")
    seeded = _seeded()["deal"].requested_amount
    url = f"/api/deals/{SADAF_DEAL}"
    r = await client.patch(url, json={"requested_amount": str(seeded * 5)})
    assert r.status_code == 409, r.text
    assert "credit memo appraised the current amount" in r.json()["detail"]
    deal = await session.get(Deal, SADAF_DEAL)
    assert deal is not None
    await session.refresh(deal)
    assert deal.requested_amount == seeded
    # The same figure, or another field, is still fine.
    r = await client.patch(url, json={"requested_amount": str(seeded), "probability_pct": 80})
    assert r.status_code == 200, r.text
    # A disbursed deal's amount is history.
    r = await client.patch(f"/api/deals/{NAKHEEL_DEAL}", json={"requested_amount": "1.00"})
    assert r.status_code == 409


async def test_only_credit_records_a_decision(client: AsyncClient, sadaf: None) -> None:
    for email in ("rm@demo.local", "compliance@demo.local"):
        await login(client, email)
        r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json=APPROVE)
        assert r.status_code == 403
        r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
        assert r.status_code == 403
    await login(client, "credit@demo.local")
    r = await client.post(f"/api/deals/{uuid.uuid4()}/decision", json=APPROVE)
    assert r.status_code == 404


@pytest.mark.parametrize(
    "change",
    [
        {"conditions": []},  # with conditions needs one
        {"outcome": "APPROVED"},  # conditions go with APPROVED_WITH_CONDITIONS
        {"approved_amount": None},
        {"rate_pct": None},
        {"tenor_months": 0},
        {"covenants": [{"metric": "EBITDA", "operator": ">=", "threshold": "1"}]},
        {"covenants": [{"metric": "DSCR", "operator": "=", "threshold": "1"}]},
        {"covenants": [{"metric": "DSCR", "operator": ">=", "threshold": "1", "frequency": "X"}]},
        # The same covenant twice (1.25 and 1.250, or two frequencies) would share its test rows.
        {
            "covenants": [
                {"metric": "DSCR", "operator": ">=", "threshold": "1.25"},
                {"metric": "DSCR", "operator": ">=", "threshold": "1.250", "frequency": "ANNUAL"},
            ]
        },
        {"outcome": "DECLINED"},  # a decline carries no terms
        {"note": ""},
    ],
)
async def test_decision_validation(
    client: AsyncClient, sadaf: None, change: dict[str, Any]
) -> None:
    await login(client, "credit@demo.local")
    r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json={**APPROVE, **change})
    assert r.status_code == 422, r.text


async def test_decision_only_in_approval(client: AsyncClient) -> None:
    await login(client, "credit@demo.local")
    r = await client.post(f"/api/deals/{OASIS_DEAL}/decision", json=APPROVE)
    assert r.status_code == 409
    assert "only on a deal in Approval" in r.json()["detail"]


async def test_the_deals_owner_cannot_decide(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    await session.execute(update(Deal).where(Deal.id == SADAF_DEAL).values(owner_id=ADMIN))
    await session.commit()
    await login(client, "admin@demo.local")
    r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json=APPROVE)
    assert r.status_code == 409
    assert "owner" in r.json()["detail"]


def test_the_memo_drafter_rule_names_the_cam_agent() -> None:
    from app.agents.graphs import cam

    assert credit.CAM_AGENT == cam.AGENT


async def test_the_admin_who_drafted_the_memo_cannot_decide(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    """An admin may start a deal's credit memo draft (the RM's route lets admins in); having
    authored the credit case, they can't record its decision."""
    from app.models import AgentRun
    from app.models.enums import AgentRunStatus

    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"cam_draft:{uuid.uuid4()}",
        agent_name="cam_draft",
        triggered_by_id=ADMIN,
        company_id=SADAF,
        deal_id=SADAF_DEAL,
        status=AgentRunStatus.COMPLETED,
        trace=[],
    )
    run_id = run.id
    session.add(run)
    await session.commit()
    try:
        message = "The person who drafted this deal's credit memo can't record its credit decision"
        await login(client, "admin@demo.local")
        detail = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
        assert message in detail["decision_blockers"]
        r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json=APPROVE)
        assert r.status_code == 409 and message in r.json()["detail"]
        # A credit officer who drafted nothing still can.
        await login(client, "credit@demo.local")
        detail = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
        assert detail["decision_blockers"] == []
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_decline_moves_the_deal_to_lost(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    await login(client, "credit@demo.local")
    deal = await _decide(
        client, {"outcome": "DECLINED", "note": "Debt service is not covered by cash flow."}
    )
    assert deal["stage"] == "LOST"
    assert deal["probability_pct"] == 0
    assert deal["decision"]["outcome"] == "DECLINED"
    assert deal["decision"]["approved_amount"] is None
    assert deal["booking_blockers"] == []
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 409
    assert "decline" in r.json()["detail"]
    events = list(
        await session.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.entity_id == str(SADAF_DEAL))
            .order_by(AuditEvent.seq.desc())
            .limit(2)
        )
    )
    assert events == ["deal.update", "deal.decision"]


async def test_approve_meet_conditions_and_book(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    await login(client, "credit@demo.local")
    deal = await _decide(client)
    decision = deal["decision"]
    assert deal["stage"] == "APPROVAL"
    assert decision["outcome"] == "APPROVED_WITH_CONDITIONS"
    assert [c["text"] for c in decision["conditions"]] == ["Signed board resolution"]
    assert decision["covenants"] == [
        {"metric": "DSCR", "operator": ">=", "threshold": "1.25", "frequency": "QUARTERLY"}
    ]
    assert deal["booking_blockers"] == ["1 condition precedent still open"]
    assert deal["allowed_stages"] == ["LOST"]
    assert "already recorded" in " ".join(deal["decision_blockers"])

    r = await client.post(f"/api/deals/{SADAF_DEAL}/decision", json=APPROVE)
    assert r.status_code == 409
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 409
    assert "condition" in r.json()["detail"]
    r = await client.patch(f"/api/deals/{SADAF_DEAL}", json={"stage": "DISBURSED"})
    assert r.status_code == 409

    condition = decision["conditions"][0]["id"]
    url = f"/api/deals/{SADAF_DEAL}/conditions/{condition}"
    await login(client, "compliance@demo.local")
    assert (await client.patch(url, json={"note": "Seen it."})).status_code == 403
    await login(client, "rm2@demo.local")  # Yusuf can't see Sadaf
    r = await client.patch(url, json={"note": "Seen it."})
    assert r.status_code == 404
    assert r.json()["detail"] == "No such deal"
    await login(client, "rm@demo.local")
    r = await client.patch(
        f"/api/deals/{SADAF_DEAL}/conditions/{uuid.uuid4()}", json={"note": "Received."}
    )
    assert r.status_code == 404
    r = await client.patch(url, json={"note": "Board resolution received."})
    assert r.status_code == 200, r.text
    met = r.json()["decision"]["conditions"][0]
    assert met["status"] == "MET" and met["met_by_name"] == "Layla Rahman"
    assert met["met_note"] == "Board resolution received."
    assert r.json()["booking_blockers"] == []
    assert (await client.patch(url, json={"note": "Again."})).status_code == 409

    await login(client, "credit@demo.local")
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={"initial_drawdown": "250000.01"})
    assert r.status_code == 409
    assert "first drawdown" in r.json()["detail"]
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={"initial_drawdown": "50000.00"})
    assert r.status_code == 200, r.text
    deal = r.json()
    assert deal["stage"] == "DISBURSED"
    assert deal["probability_pct"] == 100
    facility_id = deal["decision"]["facility_id"]
    assert facility_id == str(credit.facility_id_for(uuid.UUID(decision["id"])))
    assert deal["booking_blockers"] == [] and deal["allowed_stages"] == []

    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 409
    assert "Already booked" in r.json()["detail"]
    r = await client.patch(url, json={"note": "Late."})
    assert r.status_code == 409

    today = datetime.now(UTC).date()
    facility = await session.get(Facility, uuid.UUID(facility_id))
    assert facility is not None
    assert facility.company_id == SADAF
    assert facility.product.value == "MURABAHA" and facility.is_islamic
    assert facility.sanctioned_limit == Decimal("250000.00")
    assert facility.utilized_amount == Decimal("50000.00")
    assert facility.rate_pct == Decimal("6.75")
    assert facility.start_date == today
    assert facility.maturity_date == fm.add_months(today, 36)
    utilisation = list(
        await session.scalars(
            select(FacilityUtilization).where(FacilityUtilization.facility_id == facility.id)
        )
    )
    assert [(u.as_of, u.utilized_amount) for u in utilisation] == [(today, Decimal("50000.00"))]

    company = await session.get(Company, SADAF)
    assert company is not None
    await session.refresh(company)
    seeded_review = _seeded()["review"]
    expected = min(
        seeded_review, fm.add_months(today, get_settings().credit_review_interval_months)
    )
    assert company.next_credit_review == expected

    # The account's facilities show it with its covenant tested on the latest figures.
    facilities = (await client.get(f"/api/accounts/{SADAF}/facilities")).json()
    booked = next(f for f in facilities if f["id"] == facility_id)
    assert booked["sanctioned_limit"] == "250000.00"
    assert booked["covenants"][0]["metric"] == "DSCR"
    assert booked["covenants"][0]["passes"] is not None

    actions = list(
        await session.scalars(
            select(AuditEvent.action)
            .where(AuditEvent.entity_id.in_([str(SADAF_DEAL), facility_id]))
            .order_by(AuditEvent.seq)
        )
    )
    tail = actions[-5:]
    assert tail == [
        "deal.decision",
        "deal.condition_met",
        "facility.created",
        "deal.booked",
        "deal.update",
    ]


async def test_a_booked_covenant_reaches_the_early_warning_rule(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    await login(client, "credit@demo.local")
    body = {
        **APPROVE,
        "outcome": "APPROVED",
        "conditions": [],
        "covenants": [
            {"metric": "DSCR", "operator": ">=", "threshold": "50", "frequency": "QUARTERLY"}
        ],
    }
    await _decide(client, body)
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 200, r.text
    facility_id = uuid.UUID(r.json()["decision"]["facility_id"])

    async def breaches() -> list[ews_rules.Finding]:
        inputs = next(i for i in await ews_rules.load_inputs(session) if i.company.id == SADAF)
        found = ews_rules.covenant_breaches(inputs, get_settings())
        return [b for b in found if facility_id in b.source_record_ids]

    # Booked today: the covenant takes effect today and is first tested on the first quarter
    # that starts after it, so nothing is tested yet.
    assert await breaches() == []
    booked = await session.get(Facility, facility_id)
    assert booked is not None
    today = datetime.now(UTC).date()
    assert booked.covenants[0]["effective_from"] == today.isoformat()
    schedule = (await client.get(f"/api/facilities/{facility_id}/covenants")).json()
    assert schedule["covenants"][0]["frequency"] == "QUARTERLY"
    assert schedule["covenants"][0]["tests"] == []
    first = covenants.next_test_date(booked, booked.covenants[0], today)
    assert schedule["covenants"][0]["next_test_date"] == first.isoformat()
    assert covenants.period_start(first, covenants.frequency_of(booked.covenants[0])) >= today
    # In effect since earlier in the year, its past quarter-ends are tested against the seeded
    # figures.
    since = {**booked.covenants[0], "effective_from": "2026-01-01"}
    await session.execute(
        update(Facility)
        .where(Facility.id == facility_id)
        .values(start_date=date(2026, 1, 1), covenants=[since])
    )
    await session.commit()
    found = await breaches()
    assert len(found) == 1
    assert found[0].trigger == EwsTrigger.COVENANT_BREACH
    assert found[0].metrics["threshold"] == "50"


async def test_booking_waits_for_screening_and_kyb(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    await login(client, "credit@demo.local")
    await _decide(client, {**APPROVE, "outcome": "APPROVED", "conditions": []})
    await session.execute(
        update(BeneficialOwner)
        .where(BeneficialOwner.id == SADAF_OWNER)
        .values(sanctions_status=ScreeningStatus.PENDING)
    )
    await session.commit()
    deal = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
    assert any(b.startswith("Owner screening open: ") for b in deal["booking_blockers"])
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 409
    assert "Owner screening open" in r.json()["detail"]
    await login(client, "rm@demo.local")  # no owner names for an RM
    deal = (await client.get(f"/api/deals/{SADAF_DEAL}")).json()
    assert "Owner screening open (1 owner)" in deal["booking_blockers"]


async def test_lost_by_hand_after_an_approval(client: AsyncClient, sadaf: None) -> None:
    await login(client, "credit@demo.local")
    await _decide(client)
    r = await client.patch(f"/api/deals/{SADAF_DEAL}", json={"stage": "LOST"})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "LOST"
    assert r.json()["booking_blockers"] == []


async def test_a_stage_change_waits_for_a_booking_in_flight(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    """A move to Lost racing a booking: it waits for the booking's row lock and is then checked
    against DISBURSED (409), instead of writing LOST over the booked deal from a stale read."""
    await login(client, "credit@demo.local")
    await _decide(client)
    # Another credit officer's booking holds the deal row and has moved it to DISBURSED.
    locked = await session.scalar(select(Deal).where(Deal.id == SADAF_DEAL).with_for_update())
    assert locked is not None
    locked.stage = DealStage.DISBURSED
    await session.flush()
    patch = asyncio.create_task(client.patch(f"/api/deals/{SADAF_DEAL}", json={"stage": "LOST"}))
    await asyncio.sleep(0.5)
    assert not patch.done()  # waiting for the row lock
    await session.commit()
    r = await asyncio.wait_for(patch, timeout=10)
    assert r.status_code == 409, r.text
    session.expire_all()
    deal = await session.get(Deal, SADAF_DEAL)
    assert deal is not None and deal.stage == DealStage.DISBURSED


async def test_booking_locks_the_company_before_the_audit_lock(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    """Booking can move the company's next credit review, so it locks the company row before
    it takes the audit lock, like every other company writer. A writer holding the row (a
    watchlist review, say) can then still take the audit lock while the booking waits for the
    row; with the reverse order the two would deadlock."""
    await login(client, "credit@demo.local")
    await _decide(client, {**APPROVE, "outcome": "APPROVED", "conditions": []})
    assert await locks.lock_company(session, SADAF) is not None  # the other writer's row lock
    book = asyncio.create_task(client.post(f"/api/deals/{SADAF_DEAL}/book", json={}))
    await asyncio.sleep(0.5)
    assert not book.done()  # waiting for the company row
    # The other writer's audit record: the booking must not be holding the audit lock.
    await session.execute(text("SET LOCAL lock_timeout = '2s'"))
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": audit._LOCK_KEY})
    await session.commit()
    r = await asyncio.wait_for(book, timeout=10)
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "DISBURSED"


async def test_booking_rereads_a_kyb_flag_that_lands_while_it_waits(
    client: AsyncClient, session: AsyncSession, sadaf: None
) -> None:
    """The book route loads the company before it takes the company row lock. A KYB flag
    committed while booking waits for that lock (an approved FLAG_KYB, say) must stop it: the
    lock re-reads the row (`locks.lock_company`), so the KYB check never runs on the copy loaded
    before the wait."""
    await login(client, "credit@demo.local")
    await _decide(client, {**APPROVE, "outcome": "APPROVED", "conditions": []})
    seeded = (await session.get(Company, SADAF)).kyb_status  # type: ignore[union-attr]
    try:
        # The applier holds the company row and flags the account.
        company = await locks.lock_company(session, SADAF)
        assert company is not None
        company.kyb_status = KybStatus.FLAGGED
        await session.flush()
        book = asyncio.create_task(client.post(f"/api/deals/{SADAF_DEAL}/book", json={}))
        await asyncio.sleep(0.5)
        assert not book.done()  # loaded the company (still VERIFIED), waiting for the row
        await session.commit()
        r = await asyncio.wait_for(book, timeout=10)
        assert r.status_code == 409, r.text
        assert "The account's KYB is flagged" in r.json()["detail"]
        session.expire_all()
        deal = await session.get(Deal, SADAF_DEAL)
        assert deal is not None and deal.stage == DealStage.APPROVAL
    finally:
        await session.rollback()
        await session.execute(update(Company).where(Company.id == SADAF).values(kyb_status=seeded))
        await session.commit()


async def test_the_company_lock_returns_the_committed_row(session: AsyncSession) -> None:
    """A row loaded before the lock comes back with what another transaction committed."""
    loaded = await session.get(Company, SADAF)
    assert loaded is not None
    seeded = loaded.kyb_status
    assert seeded != KybStatus.FLAGGED
    async with get_sessionmaker()() as other:
        await other.execute(
            update(Company).where(Company.id == SADAF).values(kyb_status=KybStatus.FLAGGED)
        )
        await other.commit()
    try:
        locked = await locks.lock_company(session, SADAF)
        assert locked is loaded
        assert locked.kyb_status == KybStatus.FLAGGED
    finally:
        await session.rollback()
        await session.execute(update(Company).where(Company.id == SADAF).values(kyb_status=seeded))
        await session.commit()


def test_booking_blockers_cover_kyb_and_the_checklist() -> None:
    deal = Deal(stage=DealStage.APPROVAL)
    company = Company(kyb_status="FLAGGED")
    decision = CreditDecision(outcome=CreditOutcome.APPROVED, facility_id=None)
    open_condition = DecisionCondition(status=ConditionStatus.OPEN)
    out = credit.booking_blockers(
        deal,
        decision,
        [open_condition, DecisionCondition(status=ConditionStatus.OPEN)],
        [],
        company,
        [],
        ubo_threshold_pct=Decimal(25),
        show_names=True,
    )
    assert out == ["2 conditions precedent still open", "The account's KYB is flagged"]
    from app.schemas.crm import ChecklistItem

    missing = ChecklistItem(
        doc_type="BANK_STATEMENT",
        state="MISSING",
        document_id=None,
        expiry_date=None,
        newer_upload=None,
    )
    out = credit.booking_blockers(
        deal,
        decision,
        [],
        [],
        Company(kyb_status="VERIFIED"),
        [missing],
        ubo_threshold_pct=Decimal(25),
        show_names=True,
    )
    assert out == ["The document checklist is not complete"]
    assert credit.booking_blockers(
        deal, None, [], [], company, [], ubo_threshold_pct=Decimal(25), show_names=True
    ) == ["Record the credit decision first"]
    deal_lost = Deal(stage=DealStage.LOST)
    assert credit.booking_blockers(
        deal_lost, decision, [], [], company, [], ubo_threshold_pct=Decimal(25), show_names=True
    ) == ["The deal is in LOST, not Approval"]


# The 'Credit decision' task approving the memo opens for the reviewing credit officer
# (`_apply_submit_cam`): the seed puts Sadaf in Approval without one, so these tests give it one.
SUBMIT_CAM_ITEM = uuid.uuid5(uuid.NAMESPACE_URL, "test:sadaf-submit-cam")
DECISION_TASK = derived_id_of(SUBMIT_CAM_ITEM, "credit-decision")


@pytest.fixture
async def decision_task(session: AsyncSession, sadaf: None) -> AsyncIterator[None]:
    async def clean() -> None:
        await session.execute(delete(Task).where(Task.id == DECISION_TASK))
        await session.execute(
            update(Deal).where(Deal.id == SADAF_DEAL).values(draft_cam=_seeded()["deal"].draft_cam)
        )
        await session.commit()

    await clean()
    await session.execute(
        update(Deal)
        .where(Deal.id == SADAF_DEAL)
        .values(
            draft_cam={
                "sections": [],
                "risk_grade": 4,
                "ratios": {},
                "assumptions": {},
                "approval_item_id": str(SUBMIT_CAM_ITEM),
            }
        )
    )
    session.add(
        Task(
            id=DECISION_TASK,
            company_id=SADAF,
            deal_id=SADAF_DEAL,
            assignee_id=sid("user", "credit"),
            title="Credit decision: Sadaf",
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )
    await session.commit()
    yield
    await clean()


async def _task_status(session: AsyncSession) -> TaskStatus:
    session.expire_all()
    task = await session.get(Task, DECISION_TASK)
    assert task is not None
    return task.status


async def _last_payload(session: AsyncSession, action: str) -> dict[str, Any]:
    event = await session.scalar(
        select(AuditEvent)
        .where(AuditEvent.entity_id == str(SADAF_DEAL), AuditEvent.action == action)
        .order_by(AuditEvent.seq.desc())
        .limit(1)
    )
    assert event is not None
    return dict(event.payload)


@pytest.mark.parametrize(
    "body",
    [
        APPROVE,
        {"outcome": "DECLINED", "note": "Debt service is not covered by cash flow."},
    ],
)
async def test_recording_the_decision_closes_the_decision_task(
    client: AsyncClient, session: AsyncSession, decision_task: None, body: dict[str, Any]
) -> None:
    await login(client, "credit@demo.local")
    await _decide(client, body)
    assert await _task_status(session) == TaskStatus.DONE
    payload = await _last_payload(session, "deal.decision")
    assert payload["tasks_closed"] == [str(DECISION_TASK)]


async def test_booking_closes_a_decision_task_left_open(
    client: AsyncClient, session: AsyncSession, decision_task: None
) -> None:
    """A decision recorded before decisions closed the task left it open; booking closes it."""
    await login(client, "credit@demo.local")
    await _decide(client, {**APPROVE, "outcome": "APPROVED", "conditions": []})
    await session.execute(
        update(Task).where(Task.id == DECISION_TASK).values(status=TaskStatus.OPEN)
    )
    await session.commit()
    r = await client.post(f"/api/deals/{SADAF_DEAL}/book", json={})
    assert r.status_code == 200, r.text
    assert r.json()["stage"] == "DISBURSED"
    assert await _task_status(session) == TaskStatus.DONE
    payload = await _last_payload(session, "deal.booked")
    assert str(DECISION_TASK) in payload["tasks_closed"]


async def test_lost_by_hand_closes_a_decision_task_left_open(
    client: AsyncClient, session: AsyncSession, decision_task: None
) -> None:
    await login(client, "credit@demo.local")
    await _decide(client)
    await session.execute(
        update(Task).where(Task.id == DECISION_TASK).values(status=TaskStatus.OPEN)
    )
    await session.commit()
    r = await client.patch(f"/api/deals/{SADAF_DEAL}", json={"stage": "LOST"})
    assert r.status_code == 200, r.text
    assert await _task_status(session) == TaskStatus.DONE
    event = await session.scalar(
        select(AuditEvent)
        .where(AuditEvent.entity_id == str(SADAF_DEAL), AuditEvent.action == "deal.update")
        .order_by(AuditEvent.seq.desc())
        .limit(1)
    )
    assert event is not None and event.payload["tasks_closed"] == [str(DECISION_TASK)]
