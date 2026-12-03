"""Sanctions and PEP screening of beneficial owners, its four-eyes resolution and the gate on
credit.

The list is fictional. Oasis Clinics' largest owner is seeded as a possible sanctions match, so
the deal in underwriting can't go to approval until compliance resolves it.
"""

import json
import uuid
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.actions import ACTIONS, derived_id
from app.core.config import get_settings
from app.db.seed import SCREENING_PLANT, build, sid
from app.db.session import get_sessionmaker
from app.main import create_app
from app.models import (
    AgentRun,
    ApprovalItem,
    AuditEvent,
    BeneficialOwner,
    Company,
    Deal,
    ScreeningResult,
    Task,
)
from app.models.enums import (
    ActionType,
    ApprovalStatus,
    DealStage,
    KybStatus,
    ScreeningList,
    ScreeningResultStatus,
    ScreeningStatus,
)
from app.services import proposals, screening
from app.services.screening import LIST_PATH, gate_blockers, load_list, normalise
from tests.conftest import assert_guards_passed, login

OASIS = sid("company", "oasis-clinics")  # Layla's, deal in underwriting
OASIS_DEAL = sid("deal", "oasis-clinics")
OASIS_OWNER = sid("owner", "oasis-clinics", 0)
OASIS_OWNER_2 = sid("owner", "oasis-clinics", 1)
RESULT = sid("screening", *SCREENING_PLANT)
GULF_SPICE_DEAL = sid("deal", "gulf-spice")
FALCON = sid("company", "falcon-steel")  # Layla's, AE
NOURA, ADMIN = sid("user", "compliance"), sid("user", "admin")
NOTE = "Different person: date of birth on the passport copy does not match the list entry."


async def _reset(session: AsyncSession) -> None:
    """The seeded screening state: one possible match on Oasis Clinics' largest owner."""
    await session.execute(
        delete(AgentRun).where(
            AgentRun.agent_name == proposals.AGENT, AgentRun.subject_key.like("screening:%")
        )
    )
    await session.execute(delete(ScreeningResult).where(ScreeningResult.id != RESULT))
    await session.execute(
        update(ScreeningResult)
        .where(ScreeningResult.id == RESULT)
        .values(
            status=ScreeningResultStatus.POSSIBLE_MATCH,
            resolved_by_id=None,
            resolved_at=None,
            approval_item_id=None,
        )
    )
    await session.execute(
        update(BeneficialOwner)
        .where(BeneficialOwner.company_id == OASIS)
        .values(pep_status=ScreeningStatus.CLEAR, sanctions_status=ScreeningStatus.CLEAR)
    )
    await session.execute(
        update(BeneficialOwner)
        .where(BeneficialOwner.id == OASIS_OWNER)
        .values(sanctions_status=ScreeningStatus.PENDING)
    )
    await session.execute(
        update(Company).where(Company.id == OASIS).values(kyb_status=KybStatus.VERIFIED)
    )
    await session.execute(delete(Task).where(Task.title.like("Screening follow-up%")))
    await session.commit()


@pytest.fixture(autouse=True)
async def seeded_screening(session: AsyncSession) -> AsyncIterator[None]:
    await _reset(session)
    yield
    await _reset(session)


@pytest.fixture
async def other() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


async def _propose(
    client: AsyncClient, decision: str = "FALSE_POSITIVE", result: uuid.UUID = RESULT
) -> Any:
    return await client.post(
        f"/api/screening-results/{result}/proposal", json={"decision": decision, "note": NOTE}
    )


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    assert run["status"] == "AWAITING_APPROVAL", run
    assert len(run["approval_ids"]) == 1
    return dict((await client.get(f"/api/approvals/{run['approval_ids'][0]}")).json())


async def _owner(session: AsyncSession, owner_id: uuid.UUID = OASIS_OWNER) -> BeneficialOwner:
    session.expire_all()
    owner = await session.get(BeneficialOwner, owner_id)
    assert owner is not None
    return owner


# ---------- matching ----------


def test_names_are_normalised_before_matching() -> None:
    assert normalise("Mohammed  Al-Qasimi") == ["muhammad", "qasimi"]
    assert normalise("ʿAbdul Karím bin Saleh") == ["abd", "karim", "saleh"]
    assert normalise("YOUSSEF el Darwish") == ["yusuf", "darwish"]
    assert screening.token_sort_score("Darwish Yousef", "Yusuf Al Darwish") == Decimal("100.00")
    assert screening.token_sort_score("", "Anyone") == Decimal("0.00")


def test_a_different_nationality_lowers_the_score() -> None:
    entry = next(e for e in load_list() if e.id == "FTL-S-001")
    same = screening.match("Yousef Darwish", "BH", entry)
    other = screening.match("Yousef Darwish", "SA", entry)
    unknown = screening.match("Yousef Darwish", None, entry)
    assert Decimal(85) <= same.score <= Decimal(95)
    assert other.score == same.score - screening.NATIONALITY_PENALTY
    assert unknown.score == same.score and unknown.matched_fields["country"] == "unknown"
    assert same.matched_fields["country"] == "same" and other.matched_fields["country"] == "differs"
    # No nationality on record (an owner added by a register update): the name score stands.
    assert screening.matches("Yusuf Darwish", None, Decimal("85"), [entry]) != []


def test_every_list_entry_is_fictional() -> None:
    raw = json.loads(LIST_PATH.read_text(encoding="utf-8"))
    assert raw["entries"] and all(e["fictional"] is True for e in raw["entries"])
    assert "not a real" in raw["note"]
    assert len({e["id"] for e in raw["entries"]}) == len(raw["entries"])


def test_screening_every_seeded_owner_finds_only_the_planted_match() -> None:
    rows = build(date(2026, 12, 2), "x")
    found = [
        (o.id, m.entry.id)
        for o in rows
        if isinstance(o, BeneficialOwner)
        for m in screening.matches(o.full_name, o.nationality, Decimal("85"))
    ]
    assert found == [(OASIS_OWNER, "FTL-S-001")]
    planted = next(r for r in rows if isinstance(r, ScreeningResult))
    assert planted.status == ScreeningResultStatus.POSSIBLE_MATCH
    assert Decimal(85) <= planted.score <= Decimal(95)


def _owner_row(pct: str, sanctions: str = "CLEAR", pep: str = "CLEAR") -> BeneficialOwner:
    return BeneficialOwner(
        full_name=f"Owner {pct}",
        ownership_pct=Decimal(pct),
        sanctions_status=ScreeningStatus(sanctions),
        pep_status=ScreeningStatus(pep),
    )


def test_the_gate_counts_owners_at_or_above_the_threshold() -> None:
    owners = [
        _owner_row("60", sanctions="PENDING"),
        _owner_row("25", pep="HIT"),
        _owner_row("15", sanctions="HIT"),  # below the threshold: not a blocker
        _owner_row("10"),
    ]
    named = gate_blockers(owners, Decimal("25"), show_names=True)
    assert named == [
        "Owner screening open: Owner 60 (sanctions pending)",
        "Owner screening open: Owner 25 (PEP hit)",
    ]
    assert gate_blockers(owners, Decimal("25"), show_names=False) == [
        "Owner screening open (2 owners)"
    ]
    assert gate_blockers(owners[2:], Decimal("25"), show_names=True) == []


# ---------- who sees what ----------


async def test_screening_details_are_for_compliance_credit_and_admin(client: AsyncClient) -> None:
    url = f"/api/accounts/{OASIS}/screening"
    await login(client, "rm@demo.local")  # Oasis is Layla's, but screening details are not
    assert (await client.get(url)).status_code == 403
    assert (await client.post(url)).status_code == 403
    assert (await client.get(f"/api/screening-results/{RESULT}")).status_code == 403
    assert (await _propose(client)).status_code == 403
    owners = (await client.get(f"/api/accounts/{OASIS}")).json()["owners"]
    assert owners[0]["sanctions_status"] == "PENDING"  # statuses only

    await login(client, "credit@demo.local")
    body = (await client.get(url)).json()
    assert body["list_label"] == "Fictional test list" and body["match_score"] == "85"
    (result,) = body["results"]
    assert result["id"] == str(RESULT) and result["status"] == "POSSIBLE_MATCH"
    assert result["list_type"] == "SANCTIONS" and result["entry_id"] == "FTL-S-001"
    assert result["owner_name"] == "Yousef Darwish" and result["open_proposal"] is None
    assert (await client.post(url)).status_code == 403  # credit reads, compliance runs
    assert (await _propose(client)).status_code == 403
    one = (await client.get(f"/api/screening-results/{RESULT}")).json()
    assert one["entry_name"] == result["entry_name"]
    assert (await client.get(f"/api/screening-results/{uuid.uuid4()}")).status_code == 404
    assert (await client.get(f"/api/accounts/{uuid.uuid4()}/screening")).status_code == 404


async def test_compliance_runs_screening_again_without_duplicates(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "compliance@demo.local")
    r = await client.post(f"/api/accounts/{OASIS}/screening")
    assert r.status_code == 200, r.text
    assert [x["id"] for x in r.json()["results"]] == [str(RESULT)]
    assert [o["sanctions_status"] for o in r.json()["owners"]] == ["PENDING", "CLEAR"]
    events = list(
        await session.scalars(
            select(AuditEvent)
            .where(AuditEvent.action == "screening.run")
            .order_by(AuditEvent.seq.desc())
            .limit(2)
        )
    )
    assert {e.entity_id for e in events} == {str(OASIS_OWNER), str(OASIS_OWNER_2)}
    assert all(e.actor_user_id == NOURA and e.payload["new_matches"] == 0 for e in events)


async def test_a_run_reads_decisions_made_while_it_waited(session: AsyncSession) -> None:
    """A run whose session already holds the match as open still works from the decision another
    transaction committed (the false positive), so the owner ends CLEAR, not PENDING."""
    owner = await session.get(BeneficialOwner, OASIS_OWNER)
    assert owner is not None
    held = await session.get(ScreeningResult, RESULT)
    assert held is not None and held.status == ScreeningResultStatus.POSSIBLE_MATCH
    async with get_sessionmaker()() as elsewhere:
        await elsewhere.execute(
            update(ScreeningResult)
            .where(ScreeningResult.id == RESULT)
            .values(status=ScreeningResultStatus.FALSE_POSITIVE, resolved_by_id=NOURA)
        )
        await elsewhere.commit()
    try:
        results = await screening.screen_owner(
            session,
            owner,
            actor_user_id=NOURA,
            threshold=get_settings().screening_match_score,
            reason="run on demand",
        )
        assert [r.status for r in results] == [ScreeningResultStatus.FALSE_POSITIVE]
        assert owner.sanctions_status == ScreeningStatus.CLEAR
    finally:
        await session.rollback()


async def test_a_reseed_keeps_a_match_screened_in_the_app_before_the_seed_had_it(
    session: AsyncSession,
) -> None:
    """A database seeded before the planted match existed, then upgraded: compliance screens
    Oasis Clinics, which stores the match under a random id. Re-seeding must rewrite that row
    (the result is unique per owner, list and entry), not insert a second one and fail."""
    from app.db.seed import seed

    await session.execute(delete(ScreeningResult).where(ScreeningResult.id == RESULT))
    await session.commit()
    results = await screening.screen_owner(
        session,
        await _owner(session),
        actor_user_id=NOURA,
        threshold=get_settings().screening_match_score,
        reason="run on demand",
    )
    assert [(r.entry_id, r.status) for r in results] == [
        (SCREENING_PLANT[2], ScreeningResultStatus.POSSIBLE_MATCH)
    ]
    screened_id = results[0].id
    assert screened_id != RESULT
    await session.commit()
    try:
        await seed(session)
        session.expire_all()
        rows = list(
            await session.scalars(
                select(ScreeningResult).where(ScreeningResult.owner_id == OASIS_OWNER)
            )
        )
        assert [(r.id, r.list_type, r.entry_id, r.status) for r in rows] == [
            (
                screened_id,
                ScreeningList.SANCTIONS,
                SCREENING_PLANT[2],
                ScreeningResultStatus.POSSIBLE_MATCH,
            )
        ]
        assert (await _owner(session)).sanctions_status == ScreeningStatus.PENDING
    finally:
        # Back to the seeded id the other tests use (nothing references a result by key).
        await session.rollback()
        await session.execute(
            update(ScreeningResult).where(ScreeningResult.id == screened_id).values(id=RESULT)
        )
        await session.commit()


async def _lock_timeout(session: AsyncSession) -> None:
    await session.execute(text("SET LOCAL lock_timeout = '300ms'"))


async def test_a_run_waits_for_the_company_lock_a_decision_holds(session: AsyncSession) -> None:
    """Screening takes the company lock first, the same lock a decision being applied holds, so
    the two take turns (and two runs at once can't insert the same match twice)."""
    async with get_sessionmaker()() as deciding:
        await deciding.get(Company, OASIS, with_for_update=True)
        try:
            await _lock_timeout(session)
            with pytest.raises(DBAPIError, match="lock"):
                await screening.screen_company(
                    session,
                    OASIS,
                    actor_user_id=NOURA,
                    threshold=get_settings().screening_match_score,
                    reason="run on demand",
                )
        finally:
            await session.rollback()
            await deciding.rollback()


async def test_a_decision_takes_the_company_lock_before_the_match(session: AsyncSession) -> None:
    """The applier locks the company before the result row, in the same order as a screening run,
    so the two can't deadlock: while a run holds the company it waits and leaves the match alone."""
    schema, apply = ACTIONS[ActionType.RESOLVE_SCREENING_HIT]
    payload = schema.model_validate(
        {
            "company_id": str(OASIS),
            "owner_id": str(OASIS_OWNER),
            "result_id": str(RESULT),
            "list_type": "SANCTIONS",
            "entry_id": SCREENING_PLANT[2],
            "entry_name": "Listed person",
            "score": "90.00",
            "decision": "FALSE_POSITIVE",
            "note": NOTE,
            "rationale": "Evidence listed.",
        }
    )
    approval = ApprovalItem(
        id=uuid.uuid4(), action_type=ActionType.RESOLVE_SCREENING_HIT, reviewer_id=ADMIN
    )
    async with get_sessionmaker()() as running:
        await running.get(Company, OASIS, with_for_update=True)
        try:
            await _lock_timeout(session)
            with pytest.raises(DBAPIError, match="lock"):
                await apply(session, approval, payload)
        finally:
            await session.rollback()
            await running.rollback()
    # Nothing was decided: the match is still open.
    async with get_sessionmaker()() as fresh:
        row = await fresh.get(ScreeningResult, RESULT)
        assert row is not None and row.status == ScreeningResultStatus.POSSIBLE_MATCH


async def test_the_deal_shows_the_gate_with_names_only_for_screening_roles(
    client: AsyncClient,
) -> None:
    await login(client, "rm@demo.local")
    deal = (await client.get(f"/api/deals/{OASIS_DEAL}")).json()
    assert deal["blockers"] == ["Owner screening open (1 owner)"]
    assert (await client.get(f"/api/deals/{GULF_SPICE_DEAL}")).json()["blockers"] == []
    await login(client, "credit@demo.local")
    deal = (await client.get(f"/api/deals/{OASIS_DEAL}")).json()
    assert deal["blockers"] == ["Owner screening open: Yousef Darwish (sanctions pending)"]


# ---------- resolving a match (four-eyes) ----------


async def test_a_false_positive_is_asked_for_approved_by_another_and_clears_the_gate(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "compliance@demo.local")
    r = await _propose(client)
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    assert_guards_passed(run, "pseudonymisation", "number_grounding")
    llm = next(e for e in run["trace"] if e["type"] == "llm")
    assert "Yousef Darwish" not in llm["prompt"] and "Yousef Darweesh" not in llm["prompt"]

    item = await _approval(client, run_id)
    assert item["action_type"] == "RESOLVE_SCREENING_HIT" and item["four_eyes"] is True
    assert item["origin"] == "PERSON" and item["initiator_name"] == "Noura Saleh"
    assert item["review_blocker"].startswith("Four-eyes rule")
    assert item["suggested_reviewer"]["id"] == str(ADMIN)
    payload = item["proposed_payload"]
    assert payload["decision"] == "FALSE_POSITIVE" and payload["note"] == NOTE
    assert payload["result_id"] == str(RESULT) and payload["entry_id"] == "FTL-S-001"
    labels = {e["label"]: e["value"] for e in payload["evidence"]}
    assert labels["Decision asked for"] == "False positive"
    assert labels["Owner"].startswith("Yousef Darwish, 60.00% owner")
    assert payload["rationale"].startswith("Request to record a screening decision")
    assert "Yousef Darwish" in payload["rationale"]  # tokens restored for the reviewer

    overview = (await client.get(f"/api/accounts/{OASIS}/screening")).json()
    assert overview["results"][0]["open_proposal"]["approval_id"] == item["id"]
    assert (await _propose(client)).status_code == 409  # one live request per match

    # The account's RM never sees the screening run, its approval or its live request.
    await login(other, "rm@demo.local")
    assert (await other.get(f"/api/agent-runs/{run_id}")).status_code == 404
    assert (await other.get(f"/api/approvals/{item['id']}")).status_code == 404
    pending = (await other.get("/api/approvals")).json()
    assert item["id"] not in {i["id"] for i in pending}
    assert (await other.get(f"/api/accounts/{OASIS}")).json()["open_proposals"] == []
    runs = (await other.get("/api/agent-runs")).json()
    assert run_id not in {x["id"] for x in runs}

    # The locked fields stay; only the rationale may be reworded.
    await login(other, "admin@demo.local")
    url = f"/api/approvals/{item['id']}/resolve"
    bad = {**payload, "decision": "TRUE_MATCH"}
    r = await other.post(url, json={"decision": "APPROVE", "payload": bad})
    assert r.status_code == 422 and r.json()["detail"] == "You can't change decision"
    r = await other.post(url, json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == "Cleared as a false positive"

    row = await session.get(ScreeningResult, RESULT)
    assert row is not None and row.status == ScreeningResultStatus.FALSE_POSITIVE
    assert row.resolved_by_id == ADMIN and row.approval_item_id == uuid.UUID(item["id"])
    assert (await _owner(session)).sanctions_status == ScreeningStatus.CLEAR
    resolved = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "screening.resolved", AuditEvent.entity_id == str(RESULT)
        )
    )
    assert resolved is not None and resolved.payload["sanctions_status"] == "CLEAR"
    deal = (await client.get(f"/api/deals/{OASIS_DEAL}")).json()
    assert deal["blockers"] == []

    # Resolved now: a second request is refused, and screening again keeps the decision.
    r = await _propose(client)
    assert r.status_code == 409 and r.json()["detail"] == "This match has already been resolved"
    again = (await client.post(f"/api/accounts/{OASIS}/screening")).json()
    assert again["results"][0]["status"] == "FALSE_POSITIVE"
    assert again["owners"][0]["sanctions_status"] == "CLEAR"


async def test_a_true_match_flags_the_account_and_keeps_the_flag(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "admin@demo.local")
    r = await _propose(client, "TRUE_MATCH")
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    await login(other, "compliance@demo.local")
    r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    assert r.json()["outcome"] == (
        "Confirmed as a true match; the account is flagged; follow-up task for Noura Saleh"
    )
    session.expire_all()
    owner = await _owner(session)
    assert owner.sanctions_status == ScreeningStatus.HIT
    company = await session.get(Company, OASIS)
    assert company is not None and company.kyb_status == KybStatus.FLAGGED
    follow_up = await session.scalar(select(Task).where(Task.title.like("Screening follow-up%")))
    assert follow_up is not None and follow_up.assignee_id == NOURA
    deal = (await other.get(f"/api/deals/{OASIS_DEAL}")).json()
    assert deal["blockers"] == ["Owner screening open: Yousef Darwish (sanctions hit)"]

    # A confirmed hit keeps the KYB flag: asking to clear it is refused.
    await login(client, "rm@demo.local")
    r = await client.post(
        f"/api/accounts/{OASIS}/proposals/clear-kyb-flag", json={"note": "Please clear it now."}
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "An owner has a confirmed screening hit, so the flag stays"


async def test_a_match_resolved_meanwhile_blocks_approval_and_the_applier_skips(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "compliance@demo.local")
    item = await _approval(client, (await _propose(client)).json()["id"])
    await session.execute(
        update(ScreeningResult)
        .where(ScreeningResult.id == RESULT)
        .values(status=ScreeningResultStatus.CONFIRMED_HIT)
    )
    await session.commit()
    await login(other, "admin@demo.local")
    card = (await other.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"].startswith("The match was resolved another way")
    url = f"/api/approvals/{item['id']}/resolve"
    r = await other.post(url, json={"decision": "APPROVE"})
    assert r.status_code == 409

    # Straight to the applier (a race the approve check didn't see): it changes nothing.
    schema, apply = ACTIONS[ActionType.RESOLVE_SCREENING_HIT]
    approval = await session.get(ApprovalItem, uuid.UUID(item["id"]))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(item["proposed_payload"]))
    assert out == {"skipped": "The match is CONFIRMED_HIT already"}
    await session.rollback()

    r = await other.post(url, json={"decision": "REJECT", "note": "Already decided"})
    assert r.status_code == 200 and r.json()["outcome"] == "Rejected: nothing was changed"


async def test_requests_are_checked_before_a_run_starts(client: AsyncClient) -> None:
    await login(client, "rm2@demo.local")  # not Oasis' RM: the result looks missing
    hidden, missing = await _propose(client), await _propose(client, result=uuid.uuid4())
    assert hidden.status_code == missing.status_code == 404
    await login(client, "compliance@demo.local")
    r = await client.post(
        f"/api/screening-results/{RESULT}/proposal", json={"decision": "MAYBE", "note": NOTE}
    )
    assert r.status_code == 422
    r = await client.post(
        f"/api/screening-results/{RESULT}/proposal",
        json={"decision": "FALSE_POSITIVE", "note": "short"},
    )
    assert r.status_code == 422
    await login(client, "credit@demo.local")
    r = await _propose(client)
    assert r.status_code == 403
    assert r.json()["detail"] == "Needs a compliance officer to ask for this."


# ---------- the gate on credit ----------


@pytest.fixture
async def oasis_in_underwriting(session: AsyncSession) -> AsyncIterator[None]:
    """Earlier modules may have moved Oasis' deal on; put it in underwriting and back."""
    deal = await session.get(Deal, OASIS_DEAL)
    assert deal is not None
    was = deal.stage, deal.draft_cam, deal.credit_officer_id, deal.probability_pct
    deal.stage = DealStage.CREDIT_UNDERWRITING
    await session.commit()
    yield
    session.expire_all()
    deal = await session.get(Deal, OASIS_DEAL)
    assert deal is not None
    deal.stage, deal.draft_cam, deal.credit_officer_id, deal.probability_pct = was
    await session.commit()


@pytest.mark.usefixtures("oasis_in_underwriting")
async def test_a_memo_may_be_drafted_but_not_approved_while_screening_is_open(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/agents/cam/{OASIS_DEAL}")
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert run["status"] == "AWAITING_APPROVAL"
    item_id = run["approval_ids"][0]

    await login(other, "credit@demo.local")
    card = (await other.get(f"/api/approvals/{item_id}")).json()
    assert card["approve_blocker"].startswith("Owner screening open (1 owner).")
    url = f"/api/approvals/{item_id}/resolve"
    r = await other.post(url, json={"decision": "APPROVE", "acknowledge_warnings": True})
    assert r.status_code == 409 and r.json()["detail"] == card["approve_blocker"]

    # The applier checks again (the gate opened after the approve check).
    schema, apply = ACTIONS[ActionType.SUBMIT_CAM]
    approval = await session.get(ApprovalItem, uuid.UUID(item_id))
    assert approval is not None
    out = await apply(session, approval, schema.model_validate(card["proposed_payload"]))
    assert out == {"skipped": "owner screening is open"}
    await session.rollback()

    r = await other.post(url, json={"decision": "REJECT", "note": "Screening first"})
    assert r.status_code == 200 and r.json()["status"] == ApprovalStatus.REJECTED.value


# ---------- owners added by a KYB record update ----------


async def test_owners_added_by_a_register_update_are_screened(session: AsyncSession) -> None:
    schema, apply = ACTIONS[ActionType.UPDATE_KYB_RECORD]
    approval = ApprovalItem(
        id=uuid.uuid4(), action_type=ActionType.UPDATE_KYB_RECORD, reviewer_id=NOURA
    )
    owners = list(
        await session.scalars(select(BeneficialOwner).where(BeneficialOwner.company_id == FALCON))
    )
    payload = {
        "company_id": str(FALCON),
        "document_id": str(sid("doc", "falcon-steel", "ubo")),
        "owners": [
            *({"full_name": o.full_name, "ownership_pct": "20"} for o in owners),
            {"full_name": "Corvan Mehdali", "ownership_pct": "30"},  # on the fictional list, AE
            {"full_name": "Plain Newcomer", "ownership_pct": "10"},
        ],
        "discrepancies": [{"kind": "owners", "detail": "two new owners"}],
    }
    try:
        out = await apply(session, approval, schema.model_validate(payload))
        screened = {s["owner_id"]: s for s in out["screened"]}
        listed = await session.get(BeneficialOwner, derived_id(approval, "owner:corvan mehdali"))
        plain = await session.get(BeneficialOwner, derived_id(approval, "owner:plain newcomer"))
        assert listed is not None and plain is not None
        assert listed.sanctions_status == ScreeningStatus.PENDING
        assert listed.pep_status == ScreeningStatus.CLEAR
        # The register doesn't state a nationality, so none is assumed from the company.
        assert listed.nationality is None and plain.nationality is None
        assert plain.sanctions_status == plain.pep_status == ScreeningStatus.CLEAR
        assert screened[str(listed.id)]["possible_matches"] == 1
        assert screened[str(plain.id)]["possible_matches"] == 0
        result = await session.scalar(
            select(ScreeningResult).where(ScreeningResult.owner_id == listed.id)
        )
        assert result is not None and result.list_type == ScreeningList.SANCTIONS
        assert result.entry_id == "FTL-S-002" and result.score == Decimal("100.00")
        runs = await session.scalars(
            select(AuditEvent.actor_user_id).where(
                AuditEvent.action == "screening.run",
                AuditEvent.entity_id.in_([str(listed.id), str(plain.id)]),
            )
        )
        assert list(runs) == [NOURA, NOURA]
    finally:
        await session.rollback()


async def test_an_added_owner_is_not_screened_out_on_an_assumed_nationality(
    session: AsyncSession,
) -> None:
    # A close spelling of the fictional BH sanctions entry, added to an AE company: with the
    # company's country assumed, the 15-point penalty would drop it below the threshold.
    schema, apply = ACTIONS[ActionType.UPDATE_KYB_RECORD]
    approval = ApprovalItem(
        id=uuid.uuid4(), action_type=ActionType.UPDATE_KYB_RECORD, reviewer_id=NOURA
    )
    owners = list(
        await session.scalars(select(BeneficialOwner).where(BeneficialOwner.company_id == FALCON))
    )
    payload = {
        "company_id": str(FALCON),
        "document_id": str(sid("doc", "falcon-steel", "ubo")),
        "owners": [
            *({"full_name": o.full_name, "ownership_pct": "20"} for o in owners),
            {"full_name": "Yusuf Darwish", "ownership_pct": "30"},
        ],
        "discrepancies": [{"kind": "owners", "detail": "a new owner"}],
    }
    try:
        await apply(session, approval, schema.model_validate(payload))
        added = await session.get(BeneficialOwner, derived_id(approval, "owner:yusuf darwish"))
        assert added is not None and added.nationality is None
        assert added.sanctions_status == ScreeningStatus.PENDING
        result = await session.scalar(
            select(ScreeningResult).where(ScreeningResult.owner_id == added.id)
        )
        assert result is not None and result.entry_id == "FTL-S-001"
        assert result.matched_fields["country"] == "unknown"
    finally:
        await session.rollback()


def _oasis_update(drop_owner: bool) -> dict[str, Any]:
    owners = [{"full_name": "Aisha Nasser", "ownership_pct": "40"}]
    if not drop_owner:
        owners.insert(0, {"full_name": "Yousef Darwish", "ownership_pct": "60"})
    return {
        "company_id": str(OASIS),
        "document_id": str(sid("doc", "oasis-clinics", "ubo")),
        "owners": owners,
        "discrepancies": [{"kind": "owners", "detail": "an owner left"}],
    }


async def test_a_register_update_keeps_an_owner_with_an_open_or_confirmed_match(
    session: AsyncSession,
) -> None:
    from app.services.preconditions import approve_blockers

    schema, apply = ACTIONS[ActionType.UPDATE_KYB_RECORD]
    item = ApprovalItem(
        id=uuid.uuid4(),
        action_type=ActionType.UPDATE_KYB_RECORD,
        status=ApprovalStatus.PENDING,
        proposed_payload=_oasis_update(drop_owner=True),
        reviewer_id=NOURA,
    )
    kept = ApprovalItem(
        id=uuid.uuid4(),
        action_type=ActionType.UPDATE_KYB_RECORD,
        status=ApprovalStatus.PENDING,
        proposed_payload=_oasis_update(drop_owner=False),
    )
    # The seeded possible match is undecided: removing its owner would delete it.
    blockers = await approve_blockers(session, [item, kept])
    assert blockers[kept.id] is None
    assert blockers[item.id] == (
        "The update removes an owner whose screening match compliance has not resolved yet. "
        "You can reject this."
    )
    out = await apply(session, item, schema.model_validate(item.proposed_payload))
    assert out["skipped"].startswith("The update removes an owner")
    assert await _owner(session) is not None
    await session.rollback()

    # A confirmed hit: removing the owner would erase it, and with it the reason for the flag.
    await session.execute(
        update(ScreeningResult)
        .where(ScreeningResult.id == RESULT)
        .values(status=ScreeningResultStatus.CONFIRMED_HIT)
    )
    await session.commit()
    reason = (await approve_blockers(session, [item]))[item.id]
    assert reason is not None and "confirmed screening hit" in reason
    out = await apply(session, item, schema.model_validate(item.proposed_payload))
    assert "confirmed screening hit" in out["skipped"]
    await session.rollback()
    assert await session.get(ScreeningResult, RESULT) is not None


async def test_clearing_the_flag_skips_when_a_match_was_confirmed_meanwhile(
    session: AsyncSession,
) -> None:
    from app.services import outcomes

    # The approve check passed while the match was only possible; then compliance confirmed it.
    await session.execute(
        update(Company).where(Company.id == OASIS).values(kyb_status=KybStatus.FLAGGED)
    )
    await session.execute(
        update(ScreeningResult)
        .where(ScreeningResult.id == RESULT)
        .values(status=ScreeningResultStatus.CONFIRMED_HIT)
    )
    await session.commit()
    schema, apply = ACTIONS[ActionType.CLEAR_KYB_FLAG]
    approval = ApprovalItem(
        id=uuid.uuid4(), action_type=ActionType.CLEAR_KYB_FLAG, reviewer_id=ADMIN
    )
    payload = {
        "company_id": str(OASIS),
        "target_status": "VERIFIED",
        "note": "Documents are back in order now.",
        "rationale": "Documents renewed.",
    }
    out = await apply(session, approval, schema.model_validate(payload))
    assert out == {"skipped": outcomes.CONFIRMED_HIT_SKIP}
    session.expire_all()
    company = await session.get(Company, OASIS)
    assert company is not None and company.kyb_status == KybStatus.FLAGGED
    await session.rollback()
    sentence = outcomes.describe(
        ActionType.CLEAR_KYB_FLAG,
        ApprovalStatus.APPROVED,
        out,
        reviewer_name=None,
        holders={},
    )
    assert sentence == "Nothing changed: an owner's screening hit was confirmed, so the flag stays"


def test_a_skipped_clearance_or_decision_says_why_it_was_skipped() -> None:
    """The applied-outcome sentence uses the applier's own reason, not one fixed guess: a
    clearance skipped because the account was flagged again says so, and a decision whose result
    is gone does not claim the match was resolved."""
    from app.services import outcomes
    from app.services.preconditions import reflagged_message

    def say(action: ActionType, skipped: str) -> str | None:
        return outcomes.describe(
            action, ApprovalStatus.APPROVED, {"skipped": skipped}, reviewer_name=None, holders={}
        )

    flag = ApprovalItem(
        id=uuid.uuid4(),
        action_type=ActionType.FLAG_KYB,
        proposed_payload={"discrepancies": [{"field": "cr_number", "issue": "CR number differs"}]},
    )
    reflagged = say(ActionType.CLEAR_KYB_FLAG, reflagged_message(flag))
    assert reflagged is not None
    assert reflagged.startswith("Nothing changed: the account was flagged again since this was")
    assert "no longer flagged" not in reflagged and "Reject this" not in reflagged
    assert not reflagged.endswith(".")
    assert say(ActionType.CLEAR_KYB_FLAG, "The account is VERIFIED now") == (
        "Nothing changed: the account is VERIFIED now"
    )
    assert say(ActionType.CLEAR_KYB_FLAG, outcomes.CONFIRMED_HIT_SKIP) == (
        "Nothing changed: an owner's screening hit was confirmed, so the flag stays"
    )
    assert say(ActionType.RESOLVE_SCREENING_HIT, "The screening result no longer exists") == (
        "Nothing changed: the screening result no longer exists"
    )
    assert say(ActionType.RESOLVE_SCREENING_HIT, "The match is CLEARED already") == (
        "Nothing changed: the match is CLEARED already"
    )
