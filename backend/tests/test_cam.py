"""Phase 4, graph 4: credit memo drafting, pro-forma ratios, four-eyes submission."""

import uuid
from decimal import Decimal
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.graphs import cam
from app.db.seed import sid
from app.models import (
    AuditEvent,
    Collateral,
    Deal,
    Document,
    Facility,
    FinancialSnapshot,
    Task,
)
from app.models.enums import CollateralType, DealStage, DocumentType, PeriodType, Product
from app.services import audit
from app.services import financial_math as fm
from tests.conftest import assert_guards_passed, login

GULF_SPICE_DEAL = sid("deal", "gulf-spice")  # term loan, in underwriting
OASIS_DEAL = sid("deal", "oasis-clinics")  # working capital, in underwriting
GOLDEN_DEAL = sid("deal", "lulu-bakers")  # working capital, in underwriting
CREDIT_OFFICER = sid("user", "credit")


async def _start(client: AsyncClient, deal: uuid.UUID, who: str = "rm@demo.local") -> Any:
    await login(client, who)
    return await client.post(f"/api/agents/cam/{deal}")


async def _run(client: AsyncClient, run_id: str) -> dict[str, Any]:
    return dict((await client.get(f"/api/agent-runs/{run_id}")).json())


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    items = (await client.get("/api/approvals")).json()
    return next(i for i in items if i["run"]["id"] == run_id)


async def test_only_rms_start_memos_and_only_for_deals_in_underwriting(
    client: AsyncClient, session: AsyncSession
) -> None:
    assert (await _start(client, GULF_SPICE_DEAL, "compliance@demo.local")).status_code == 403
    # Its own LEAD deal on one of Layla's accounts, so no other test's moves matter.
    lead = Deal(
        id=uuid.uuid4(),
        company_id=sid("company", "pearl-bay"),
        owner_id=sid("user", "rm"),
        title="Memo stage check",
        product=Product.TERM_LOAN,
        stage=DealStage.LEAD,
        requested_amount=Decimal("1000.00"),
        probability_pct=10,
    )
    session.add(lead)
    await session.commit()
    try:
        r = await _start(client, lead.id)
        assert r.status_code == 409 and "underwriting" in r.json()["detail"]
    finally:
        await session.delete(lead)
        await session.commit()
    assert (await _start(client, uuid.uuid4())).status_code == 404


async def test_memo_is_drafted_from_computed_ratios_and_waits_for_credit(
    client: AsyncClient, session: AsyncSession
) -> None:
    r = await _start(client, GULF_SPICE_DEAL)
    assert r.status_code == 202, r.text
    run = await _run(client, r.json()["id"])
    assert run["status"] == "AWAITING_APPROVAL" and run["deal_id"] == str(GULF_SPICE_DEAL)
    nodes = [e["node"] for e in run["trace"] if e["type"] == "node"]
    assert nodes == [
        "gather_deal_and_exposure",
        "calculate_ratios",
        "fetch_benchmarks",
        "draft_cam_sections",
        "propose_cam_submission",
    ]
    tools = [e["name"] for e in run["trace"] if e["type"] == "tool"]
    assert tools == ["gather_deal_and_exposure", "calculate_ratios", "fetch_benchmarks"]

    # Recompute the pro-forma DSCR independently: 3-month average EBITDA, latest debt service,
    # plus a 60-month straight-line term loan at the assumed 7.50%.
    deal = await session.get(Deal, GULF_SPICE_DEAL)
    assert deal is not None
    snaps = list(
        await session.scalars(
            select(FinancialSnapshot)
            .where(
                FinancialSnapshot.company_id == deal.company_id,
                FinancialSnapshot.period_type == PeriodType.MONTHLY,
            )
            .order_by(FinancialSnapshot.period_end.desc())
            .limit(3)
        )
    )
    avg_ebitda = sum((s.ebitda for s in snaps), Decimal(0)) / 3
    new_ds = fm.monthly_debt_service(deal.requested_amount, Decimal("7.50"), 60)
    expected = fm.pro_forma_dscr(
        avg_ebitda, snaps[0].interest_expense, snaps[0].principal_repayment, new_ds
    )
    result = run["result"]
    assert result["ratios"]["dscr_pro_forma"] == str(expected)
    assert result["ratios"]["new_monthly_debt_service"] == str(new_ds)
    assert result["assumptions"]["repayment"] == "60 months, straight-line"
    assert [s["key"] for s in result["sections"]] == [
        "executive_summary",
        "business_overview",
        "financial_analysis",
        "facility_structure",
        "risks_and_mitigants",
        "recommendation",
    ]
    # The prose narrates the computed numbers; it doesn't invent its own.
    analysis = next(s["body"] for s in result["sections"] if s["key"] == "financial_analysis")
    assert str(expected) in analysis
    assert result["benchmark"]["industry"] == "Wholesale and retail trade"

    # Security: Gulf Spice holds an assignment of receivables (50% haircut) and a personal
    # guarantee (100%), so only the receivables count, and nothing counts as tangible cover but
    # the receivables. Recomputed here from the rows and the facility limits.
    items = list(
        await session.scalars(select(Collateral).where(Collateral.company_id == deal.company_id))
    )
    assert {i.collateral_type for i in items} == {
        CollateralType.ASSIGNMENT_OF_RECEIVABLES,
        CollateralType.PERSONAL_GUARANTEE,
    }
    receivables = next(
        i for i in items if i.collateral_type == CollateralType.ASSIGNMENT_OF_RECEIVABLES
    )
    limits = sum(
        (
            f.sanctioned_limit
            for f in await session.scalars(
                select(Facility).where(Facility.company_id == deal.company_id)
            )
        ),
        Decimal(0),
    )
    lendable = fm.lendable_value(receivables.market_value, Decimal(50))
    assert result["ratios"]["security_coverage_pct"] == str(
        fm.security_coverage_pct([lendable], limits)
    )
    assert result["ratios"]["tangible_coverage_pct"] == result["ratios"]["security_coverage_pct"]
    assert result["ratios"]["pro_forma_coverage_pct"] == str(
        fm.security_coverage_pct([lendable], limits + deal.requested_amount)
    )
    assert result["ratios"]["ltv_pct"] is None  # no real estate
    structure = next(s["body"] for s in result["sections"] if s["key"] == "facility_structure")
    assert result["ratios"]["pro_forma_coverage_pct"] in structure
    assert "personal guarantee" in structure
    # Guarantor names never reach the model.
    llm = next(e for e in run["trace"] if e["type"] == "llm")
    guarantor = next(i.guarantor_name for i in items if i.guarantor_name)
    assert guarantor is not None and guarantor not in llm["prompt"]
    assert {r["kind"] for r in run["cited_records"]} >= {
        "Deal",
        "Account",
        "Financial snapshot",
        "Security",
    }
    assert_guards_passed(run, "pseudonymisation", "number_grounding")

    item = await _approval(client, run["id"])
    assert item["action_type"] == "SUBMIT_CAM" and item["four_eyes"] is True
    assert item["can_review"] is False and "credit officer" in item["review_blocker"]
    assert item["proposed_payload"]["risk_grade"] == result["risk_grade"]

    again = await _start(client, GULF_SPICE_DEAL)
    assert again.status_code == 409 and "already in progress" in again.json()["detail"]


async def test_credit_officer_edits_and_submits_the_memo(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "credit@demo.local")
    items = (await client.get("/api/approvals")).json()
    item = next(
        i
        for i in items
        if i["action_type"] == "SUBMIT_CAM"
        and i["proposed_payload"]["deal_id"] == str(GULF_SPICE_DEAL)
    )
    assert item["can_review"] is True
    payload = item["proposed_payload"]

    tampered = {**payload, "ratios": {**payload["ratios"], "dscr_pro_forma": "9.99"}}
    r = await client.post(
        f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE", "payload": tampered}
    )
    assert r.status_code == 422 and "ratios" in r.json()["detail"]

    sections = [dict(s) for s in payload["sections"]]
    sections[-1]["body"] = "Recommend approval subject to a minimum DSCR covenant of 1.25x."
    edited = {**payload, "sections": sections}
    r = await client.post(
        f"/api/approvals/{item['id']}/resolve",
        json={"decision": "APPROVE", "payload": edited, "note": "Added covenant"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "EDITED_AND_APPROVED"
    assert r.json()["run"]["status"] == "COMPLETED"
    # What the reviewer changed: the one section, by its key (SPEC 4.1, rule 13).
    last = payload["sections"][-1]
    assert r.json()["edits"] == [
        {
            "path": f"sections[{last['key']}].body",
            "before": last["body"],
            "after": sections[-1]["body"],
        }
    ]

    session.expire_all()
    deal = await session.get(Deal, GULF_SPICE_DEAL)
    assert deal is not None
    assert deal.stage == DealStage.APPROVAL and deal.credit_officer_id == CREDIT_OFFICER
    assert deal.draft_cam is not None
    assert deal.draft_cam["sections"][-1]["body"].startswith("Recommend approval subject")
    task = await session.scalar(select(Task).where(Task.deal_id == GULF_SPICE_DEAL))
    assert task is not None and task.assignee_id == CREDIT_OFFICER
    assert task.title.startswith("Credit decision:")
    moved = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.entity_id == str(GULF_SPICE_DEAL), AuditEvent.action == "deal.update"
        )
    )
    assert moved is not None and moved.payload["via"] == "credit memo approval"
    assert (await audit.verify_chain(session)).ok


async def test_rejected_memo_leaves_the_deal_in_underwriting(
    client: AsyncClient, session: AsyncSession
) -> None:
    r = await _start(client, OASIS_DEAL)
    run_id = r.json()["id"]
    item = await _approval(client, run_id)
    await login(client, "credit@demo.local")
    r = await client.post(
        f"/api/approvals/{item['id']}/resolve",
        json={"decision": "REJECT", "note": "Wait for the bounced cheques to be explained"},
    )
    assert r.json()["run"]["status"] == "REJECTED"
    session.expire_all()
    deal = await session.get(Deal, OASIS_DEAL)
    assert deal is not None and deal.stage == DealStage.CREDIT_UNDERWRITING
    assert deal.draft_cam is None
    # Interest-only working capital line in the assumptions.
    run = await _run(client, run_id)
    assert run["result"]["assumptions"]["repayment"] == "interest-only revolving line"


async def test_four_eyes_and_a_deal_moved_while_waiting(
    client: AsyncClient, session: AsyncSession
) -> None:
    r = await _start(client, GOLDEN_DEAL, "admin@demo.local")
    assert r.status_code == 202
    item = await _approval(client, r.json()["id"])
    assert item["can_review"] is False and "Four-eyes" in item["review_blocker"]
    blocked = await client.post(
        f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"}
    )
    assert blocked.status_code == 403

    # Someone moves the deal back while the memo waits; approving must not drag it forward.
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None
    deal.stage = DealStage.DOC_COLLECTION
    await session.commit()
    await login(client, "credit@demo.local")
    r = await client.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200
    run = await _run(client, item["run"]["id"])
    applied = next(e for e in run["trace"] if e.get("name") == "apply.submit_cam")
    assert applied["output"] == {"skipped": "deal is now in DOC_COLLECTION"}
    session.expire_all()
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None and deal.stage == DealStage.DOC_COLLECTION
    deal.stage = DealStage.CREDIT_UNDERWRITING  # put it back for later test modules
    await session.commit()


async def test_the_amount_stays_as_the_memo_appraised_it_while_the_memo_waits(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The memo's ratios and grade are worked out on the amount asked for when it was drafted,
    so that amount can't change while the memo waits; one changed anyway (a race) blocks the
    approval and the applier skips it."""
    from app.agents.actions import ACTIONS
    from app.models import ApprovalItem
    from app.models.enums import ActionType

    r = await _start(client, GOLDEN_DEAL, "admin@demo.local")
    assert r.status_code == 202, r.text
    item = await _approval(client, r.json()["id"])
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None
    asked = deal.requested_amount
    assert Decimal(item["proposed_payload"]["requested_amount"]) == asked

    url = f"/api/deals/{GOLDEN_DEAL}"
    r = await client.patch(url, json={"requested_amount": str(asked * 2)})
    assert r.status_code == 409 and "credit memo" in r.json()["detail"], r.text
    assert (await client.patch(url, json={"requested_amount": str(asked)})).status_code == 200

    # Changed anyway (the memo was drafted from a read taken before the change committed).
    deal.requested_amount = asked * 2
    await session.commit()
    await login(client, "credit@demo.local")
    card = (await client.get(f"/api/approvals/{item['id']}")).json()
    assert card["approve_blocker"].startswith("The amount asked for changed from")
    resolve = f"/api/approvals/{item['id']}/resolve"
    assert (await client.post(resolve, json={"decision": "APPROVE"})).status_code == 409
    # The reviewer can't edit the appraised amount to match.
    edited = {**item["proposed_payload"], "requested_amount": str(asked * 2)}
    r = await client.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code in (409, 422)
    schema, apply = ACTIONS[ActionType.SUBMIT_CAM]
    stored = await session.get(ApprovalItem, uuid.UUID(item["id"]))
    assert stored is not None
    out = await apply(session, stored, schema.model_validate(stored.proposed_payload))
    assert out["skipped"].startswith("The amount asked for changed from")
    await session.rollback()

    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None
    deal.requested_amount = asked
    await session.commit()
    r = await client.post(resolve, json={"decision": "REJECT", "note": "Amount moved; redraft"})
    assert r.status_code == 200, r.text
    session.expire_all()
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None and deal.stage == DealStage.CREDIT_UNDERWRITING


async def test_memo_facts_use_the_licence_in_force_and_note_a_renewal(
    client: AsyncClient, session: AsyncSession
) -> None:
    """A renewal waiting for its check doesn't make the memo call the licence unverified, and the
    memo's citations still pass the check. The mock cites no documents, so the unit test below
    pins that a newer upload's id may be cited."""
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None
    renewal = Document(
        company_id=deal.company_id,
        doc_type=DocumentType.TRADE_LICENSE,
        file_name="renewal.txt",
    )
    session.add(renewal)
    await session.commit()
    try:
        r = await _start(client, GOLDEN_DEAL, "admin@demo.local")
        assert r.status_code == 202, r.text
        run = await _run(client, r.json()["id"])
        assert run["status"] == "AWAITING_APPROVAL"
        facts = next(e for e in run["trace"] if e.get("name") == "gather_deal_and_exposure")
        licence = next(d for d in facts["output"]["documents"] if d["doc_type"] == "TRADE_LICENSE")
        assert licence["state"] == "VERIFIED"
        assert licence["id"] == str(sid("doc", "lulu-bakers", "licence"))
        assert licence["newer_upload"] == {"id": str(renewal.id), "state": "PENDING"}
        risks = next(
            s["body"] for s in run["result"]["sections"] if s["key"] == "risks_and_mitigants"
        )
        assert "trade license renewal uploaded, waiting for its check" in risks
        assert "trade license (" not in risks  # the licence in force isn't a gap
        assert "financial statement (missing)" in risks

        item = await _approval(client, run["id"])
        await login(client, "credit@demo.local")
        r = await client.post(
            f"/api/approvals/{item['id']}/resolve",
            json={"decision": "REJECT", "note": "Test memo only"},
        )
        assert r.status_code == 200, r.text
    finally:
        await session.delete(renewal)
        await session.commit()


def test_a_newer_upload_may_be_cited() -> None:
    """The memo may cite a renewal noted on a checklist row, not only the document in force."""
    in_force, renewal = uuid.uuid4(), uuid.uuid4()
    facts: dict[str, Any] = {
        "deal": {"id": str(GOLDEN_DEAL)},
        "company": {"id": str(uuid.uuid4())},
        "facilities": [],
        "snapshots": [],
        "open_signals": [],
        "collateral": [],
        "documents": [
            {
                "id": str(in_force),
                "doc_type": "TRADE_LICENSE",
                "state": "VERIFIED",
                "newer_upload": {"id": str(renewal), "state": "PENDING"},
            },
            {
                "id": None,
                "doc_type": "FINANCIAL_STATEMENT",
                "state": "MISSING",
                "newer_upload": None,
            },
        ],
    }
    allowed = cam._allowed(facts)
    assert {in_force, renewal} <= allowed


def _renewal_facts(renews: str | None, utilized: str = "300000.00") -> dict[str, Any]:
    """Facts for a 500,000 term loan deal on an account whose one facility is that term loan
    (limit 500,000), secured by 500,000 of cash margin."""
    facility_id = "00000000-0000-0000-0000-00000000f001"
    snapshot = {
        "id": "00000000-0000-0000-0000-00000000a001",
        "period_end": "2026-11-30",
        "revenue": "200000.00",
        "ebitda": "40000.00",
        "interest_expense": "2000.00",
        "principal_repayment": "8000.00",
        "total_debt": "300000.00",
        "total_equity": "600000.00",
        "current_assets": "400000.00",
        "current_liabilities": "200000.00",
        "avg_bank_balance": "50000.00",
        "bounced_cheques": 0,
    }
    return {
        "deal": {
            "id": "00000000-0000-0000-0000-00000000d001",
            "title": "Term loan renewal",
            "product": "TERM_LOAN",
            "requested_amount": "500000.00",
            "stage": "UNDERWRITING",
            "renews_facility_id": facility_id if renews == "self" else renews,
        },
        "facilities": [
            {
                "id": facility_id,
                "product": "TERM_LOAN",
                "limit": "500000.00",
                "utilized": utilized,
                "utilization_pct": None,
                "covenants": [],
            }
        ],
        "snapshots": [snapshot, snapshot, snapshot],
        "collateral": [
            {
                "id": "00000000-0000-0000-0000-00000000c001",
                "type": "CASH_MARGIN",
                "facility_id": None,
                "market_value": "500000.00",
                "valuation_date": None,
                "charge_registered": True,
                "valuation_stale": False,
            }
        ],
    }


def test_a_renewal_memo_replaces_the_renewed_facility_rather_than_adding_to_it() -> None:
    new = cam.compute_ratios(_renewal_facts(None))
    renewal = cam.compute_ratios(_renewal_facts("self"))
    # New money: 500,000 more exposure and a full 500,000 of new debt service.
    assert new["ratios"]["pro_forma_coverage_pct"] == "50.00"
    assert "renewal_basis" not in new["assumptions"]
    # A renewal at the same limit: exposure stays 500,000; only the 200,000 between the drawn
    # balance and the limit is added to debt and service.
    assert renewal["ratios"]["pro_forma_coverage_pct"] == "100.00"
    step = fm.monthly_debt_service(Decimal("200000.00"), Decimal("7.50"), 60)
    assert renewal["ratios"]["new_monthly_debt_service"] == str(step)
    assert renewal["ratios"]["dscr_pro_forma"] == str(
        fm.pro_forma_dscr(Decimal("40000.00"), Decimal("2000.00"), Decimal("8000.00"), step)
    )
    assert renewal["ratios"]["debt_to_ebitda_pro_forma"] == str(
        fm.debt_to_ebitda(Decimal("500000.00"), Decimal("480000.00"))
    )
    assert Decimal(renewal["ratios"]["dscr_pro_forma"]) > Decimal(new["ratios"]["dscr_pro_forma"])
    assert renewal["risk_grade"] <= new["risk_grade"]
    assert "renewal" in renewal["assumptions"]["renewal_basis"]
    # Drawn to the limit already: nothing is added at all.
    full = cam.compute_ratios(_renewal_facts("self", utilized="500000.00"))
    assert full["ratios"]["new_monthly_debt_service"] == "0.00"
    assert full["ratios"]["dscr_pro_forma"] == full["ratios"]["dscr_current"]
    # A renewal of a facility no longer on the account is treated as new money.
    gone = cam.compute_ratios(_renewal_facts(str(uuid.uuid4())))
    assert gone["ratios"] == new["ratios"]


def test_a_new_non_funded_line_counts_in_the_pro_forma_security_cover() -> None:
    facts = _renewal_facts(None)
    facts["deal"]["product"] = "LETTER_OF_GUARANTEE"
    out = cam.compute_ratios(facts)
    # Existing limits count at 100% whether funded or not, so the new guarantee does too:
    # 500,000 of lendable security over 1,000,000 of limits, not the current 100%.
    assert out["ratios"]["security_coverage_pct"] == "100.00"
    assert out["ratios"]["pro_forma_coverage_pct"] == "50.00"
    # It still adds no debt and no debt service.
    assert out["ratios"]["new_monthly_debt_service"] == "0.00"
    assert out["ratios"]["dscr_pro_forma"] == out["ratios"]["dscr_current"]


def test_a_renewal_memo_reports_ltv_on_the_renewed_limit_as_well_as_current_limits() -> None:
    facts = _renewal_facts("self")
    facts["deal"]["requested_amount"] = "900000.00"
    facts["collateral"].append(
        {
            "id": "00000000-0000-0000-0000-00000000c002",
            "type": "REAL_ESTATE",
            "facility_id": facts["facilities"][0]["id"],
            "market_value": "1000000.00",
            "valuation_date": "2026-06-30",
            "charge_registered": True,
            "valuation_stale": False,
        }
    )
    out = cam.compute_ratios(facts)
    assert out["ratios"]["ltv_pct"] == "50.00"  # 500,000 on current limits
    assert out["ratios"]["pro_forma_ltv_pct"] == "90.00"  # the renewed 900,000
    line = cam._security_line(out["security"], "AED")
    assert "50.00% on current limits and 90.00% with this facility" in line
    # Without real estate there is no LTV sentence at all.
    plain = cam.compute_ratios(_renewal_facts("self"))
    assert plain["ratios"]["pro_forma_ltv_pct"] is None
    assert "Loan to value" not in cam._security_line(plain["security"], "AED")
