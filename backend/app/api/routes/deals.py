import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select

from app.agents import runtime
from app.agents.graphs import cam as cam_graph
from app.api.deps import CurrentUser, SessionDep, require_roles
from app.core.config import get_settings
from app.models import AgentRun, Company, Deal, DecisionCondition, Document, Facility, User
from app.models.enums import AgentRunStatus, DealStage, Role
from app.schemas.crm import (
    BookIn,
    ConditionMetIn,
    CovenantTerm,
    DealDetail,
    DealIn,
    DealOut,
    DealPatch,
    DecisionIn,
    DraftCamOut,
)
from app.services import audit, credit, screening
from app.services.access import account_or_404, sees_screening, visible_accounts
from app.services.pipeline import allowed_stages, build_checklist, checklist_complete

router = APIRouter(prefix="/api/deals", tags=["deals"])

STAGE_PROBABILITY = {
    DealStage.LEAD: 10,
    DealStage.QUALIFICATION: 25,
    DealStage.DOC_COLLECTION: 40,
    DealStage.CREDIT_UNDERWRITING: 60,
    DealStage.APPROVAL: 80,
    DealStage.DISBURSED: 100,
    DealStage.LOST: 0,
}
# Once the memo is approved (the deal moved to Approval) the amount asked for is the one it
# appraised; after that it is history (booked or lost).
AMOUNT_LOCKED_STAGES = (DealStage.APPROVAL, DealStage.DISBURSED, DealStage.LOST)


def _deal_out(deal: Deal, company: Company, owner_name: str | None) -> DealOut:
    return DealOut(
        id=deal.id,
        company_id=company.id,
        company_name=company.trading_name or company.legal_name,
        currency=company.currency,
        title=deal.title,
        product=deal.product,
        stage=deal.stage,
        requested_amount=deal.requested_amount,
        probability_pct=deal.probability_pct,
        expected_close=deal.expected_close,
        owner_name=owner_name,
        has_draft_cam=deal.draft_cam is not None,
        renews_facility_id=deal.renews_facility_id,
    )


@router.get("", response_model=list[DealOut])
async def list_deals(
    session: SessionDep,
    user: CurrentUser,
    stage: DealStage | None = None,
    company_id: uuid.UUID | None = None,
    q: str | None = Query(default=None, max_length=100),
) -> list[DealOut]:
    stmt = (
        select(Deal, Company, User.full_name)
        .join(Company, Company.id == Deal.company_id)
        .outerjoin(User, User.id == Deal.owner_id)
        .where(visible_accounts(user))
        .order_by(Deal.expected_close.asc().nulls_last(), Deal.title)
    )
    if stage:
        stmt = stmt.where(Deal.stage == stage)
    if company_id:
        stmt = stmt.where(Deal.company_id == company_id)
    if q:
        stmt = stmt.where(Deal.title.ilike(f"%{q}%"))
    rows = await session.execute(stmt)
    return [_deal_out(d, c, n) for d, c, n in rows.all()]


async def _detail(session: SessionDep, deal_id: uuid.UUID, user: User) -> DealDetail:
    row = (
        await session.execute(
            select(Deal, Company, User.full_name)
            .join(Company, Company.id == Deal.company_id)
            .outerjoin(User, User.id == Deal.owner_id)
            .where(Deal.id == deal_id, visible_accounts(user))
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such deal")
    deal, company, owner_name = row
    today = datetime.now(UTC).date()
    docs = await session.scalars(select(Document).where(Document.company_id == company.id))
    checklist = build_checklist(docs, today)
    decision = await credit.decision_of(session, deal.id)
    conditions = await credit.conditions_of(session, decision.id) if decision else []
    booking_blockers = (
        await credit.company_booking_blockers(
            session,
            deal,
            company,
            decision,
            conditions,
            show_names=sees_screening(user),
            today=today,
        )
        if decision is not None
        and decision.outcome in credit.APPROVED_OUTCOMES
        and decision.facility_id is None
        and deal.stage == DealStage.APPROVAL
        else []
    )
    cam_run = await session.scalar(
        select(AgentRun)
        .where(AgentRun.deal_id == deal.id, AgentRun.agent_name == "cam_draft")
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    )
    officer = await session.get(User, deal.credit_officer_id) if deal.credit_officer_id else None
    renewed = (
        await session.get(Facility, deal.renews_facility_id) if deal.renews_facility_id else None
    )
    return DealDetail(
        **_deal_out(deal, company, owner_name).model_dump(),
        checklist=checklist,
        checklist_complete=checklist_complete(checklist),
        allowed_stages=allowed_stages(deal.stage, user.role, decided=decision is not None),
        draft_cam=DraftCamOut.model_validate(deal.draft_cam) if deal.draft_cam else None,
        credit_officer_name=officer.full_name if officer else None,
        cam_run_id=cam_run.id if cam_run else None,
        cam_run_status=cam_run.status if cam_run else None,
        blockers=(
            []
            if deal.stage in (DealStage.DISBURSED, DealStage.LOST)
            else await screening.company_gate(
                session,
                company.id,
                get_settings().ubo_threshold_pct,
                show_names=sees_screening(user),
            )
        ),
        decision=await credit.decision_out(session, decision, conditions) if decision else None,
        decision_blockers=credit.decision_blockers(
            deal,
            user,
            decision,
            await credit.opener_of(session, deal.id),
            await credit.memo_drafters(session, deal.id),
        ),
        booking_blockers=booking_blockers,
        renewed_utilized_amount=renewed.utilized_amount if renewed else None,
        renewed_covenants=[
            CovenantTerm.model_validate(c) for c in (renewed.covenants if renewed else None) or []
        ],
        covenants_dropped_on_booking=(
            credit.dropped_covenants(decision, renewed)
            if renewed is not None
            and decision is not None
            and decision.outcome in credit.APPROVED_OUTCOMES
            and decision.facility_id is None
            else []
        ),
    )


@router.get("/{deal_id}", response_model=DealDetail)
async def get_deal(deal_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> DealDetail:
    return await _detail(session, deal_id, user)


@router.post("", response_model=DealDetail, status_code=status.HTTP_201_CREATED)
async def create_deal(
    body: DealIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.RM))],
) -> DealDetail:
    await account_or_404(session, body.company_id, user)
    deal = Deal(
        **body.model_dump(),
        stage=DealStage.LEAD,
        probability_pct=STAGE_PROBABILITY[DealStage.LEAD],
        owner_id=user.id,
    )
    session.add(deal)
    await session.flush()
    await audit.record(
        session,
        action="deal.create",
        entity_type="deal",
        entity_id=deal.id,
        payload={"company_id": str(body.company_id), "amount": body.requested_amount},
        actor_user_id=user.id,
    )
    await session.commit()
    return await _detail(session, deal.id, user)


@router.patch("/{deal_id}", response_model=DealDetail)
async def update_deal(
    deal_id: uuid.UUID,
    body: DealPatch,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.RM, Role.CREDIT_OFFICER))],
) -> DealDetail:
    # Row-locked like a decision or booking (`_locked_deal`), so a stage change waits for a
    # booking in flight and is then checked against the stage it left (DISBURSED can't go LOST).
    # An RM may edit every deal on their own accounts, including one a predecessor opened.
    deal, _ = await _locked_deal(session, deal_id, user)

    changes = body.model_dump(exclude_unset=True)
    if (
        changes.get("requested_amount") is not None
        and changes["requested_amount"] != deal.requested_amount
        and deal.stage in AMOUNT_LOCKED_STAGES
    ):
        # The memo approved for Approval appraised the amount at drafting time (pro-forma DSCR,
        # leverage, grade, security coverage) and the decision form starts from this figure, so
        # a new amount here would be decided and booked unappraised.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Can't change the amount asked for on a deal in {deal.stage.value}: the approved "
            "credit memo appraised the current amount",
        )
    if (
        changes.get("requested_amount") is not None
        and changes["requested_amount"] != deal.requested_amount
        and await _memo_in_flight(session, deal.id)
    ):
        # The memo being drafted or waiting for approval appraises the current amount; approved,
        # it would move the deal to Approval carrying an amount nobody appraised.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Can't change the amount asked for while a credit memo for it is being drafted or "
            "waiting for approval: the memo appraises the current amount. Have the memo "
            "rejected first",
        )
    if "stage" in changes and changes["stage"] != deal.stage:
        new_stage = changes["stage"]
        decided = await credit.decision_of(session, deal.id) is not None
        if new_stage not in allowed_stages(deal.stage, user.role, decided=decided):
            hint = ""
            if new_stage == DealStage.APPROVAL:
                hint = " — submit a credit memo for approval instead"
            elif new_stage == DealStage.DISBURSED:
                hint = " — record the decision and book the facility instead"
            elif deal.stage == DealStage.APPROVAL and not decided:
                hint = " — record the credit decision first"
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Can't move a deal from {deal.stage.value} to {new_stage.value} by hand{hint}",
            )
        changes.setdefault("probability_pct", STAGE_PROBABILITY[new_stage])
    elif user.role == Role.CREDIT_OFFICER:
        # Credit officers only move approved deals; they don't edit RM pipeline fields.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Credit officers can only change the stage")

    # A deal leaving Approval by hand (to Lost) needs no credit decision any more; the task
    # asking for one is closed before the audit record takes the audit lock.
    tasks_closed = (
        await credit.close_decision_task(session, deal)
        if changes.get("stage", deal.stage) != deal.stage and deal.stage == DealStage.APPROVAL
        else []
    )
    before = {k: getattr(deal, k) for k in changes}
    for key, value in changes.items():
        setattr(deal, key, value)
    if changes:
        payload: dict[str, object] = {
            "from": {k: (v.value if hasattr(v, "value") else v) for k, v in before.items()},
            "to": {k: (v.value if hasattr(v, "value") else v) for k, v in changes.items()},
        }
        if tasks_closed:
            payload["tasks_closed"] = [str(t) for t in tasks_closed]
        await audit.record(
            session,
            action="deal.update",
            entity_type="deal",
            entity_id=deal.id,
            payload=payload,
            actor_user_id=user.id,
        )
        await session.commit()
    return await _detail(session, deal.id, user)


async def _memo_in_flight(session: SessionDep, deal_id: uuid.UUID) -> bool:
    """A credit memo run for the deal is running or waiting for approval. A RUNNING run a stopped
    process left (`runtime.not_orphaned`) doesn't count: it will never apply its memo."""
    found = await session.scalar(
        select(AgentRun.id)
        .where(
            AgentRun.agent_name == cam_graph.AGENT,
            AgentRun.deal_id == deal_id,
            AgentRun.status.in_([AgentRunStatus.RUNNING, AgentRunStatus.AWAITING_APPROVAL]),
            runtime.not_orphaned(),
        )
        .limit(1)
    )
    return found is not None


async def _locked_deal(session: SessionDep, deal_id: uuid.UUID, user: User) -> tuple[Deal, Company]:
    """The deal, row-locked for a decision, condition or booking; a hidden account answers 404."""
    deal = await session.scalar(select(Deal).where(Deal.id == deal_id).with_for_update())
    if deal is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such deal")
    company = await account_or_404(session, deal.company_id, user, "No such deal")
    return deal, company


def _conflict(e: credit.CreditError) -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, "; ".join(e.problems))


@router.post("/{deal_id}/decision", response_model=DealDetail, status_code=status.HTTP_201_CREATED)
async def record_decision(
    deal_id: uuid.UUID,
    body: DecisionIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.CREDIT_OFFICER))],
) -> DealDetail:
    """A credit officer's decision on a deal in Approval (a person's decision, SPEC 9; audited,
    not an approval item). DECLINED moves the deal to LOST. On a renewal deal, an approved amount
    below the renewed facility's drawn amount is refused (409): it could never be booked."""
    deal, _ = await _locked_deal(session, deal_id, user)
    try:
        await credit.record_decision(session, deal, user, body)
    except credit.CreditError as e:
        raise _conflict(e) from None
    await session.commit()
    return await _detail(session, deal.id, user)


@router.patch("/{deal_id}/conditions/{condition_id}", response_model=DealDetail)
async def mark_condition_met(
    deal_id: uuid.UUID,
    condition_id: uuid.UUID,
    body: ConditionMetIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.RM, Role.CREDIT_OFFICER))],
) -> DealDetail:
    """Mark a condition precedent met, with a note. The account's RM, a credit officer or admin."""
    deal, _ = await _locked_deal(session, deal_id, user)
    decision = await credit.decision_of(session, deal.id)
    condition = await session.get(DecisionCondition, condition_id)
    if decision is None or condition is None or condition.decision_id != decision.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such condition")
    try:
        await credit.mark_condition_met(session, deal, condition, decision, user, body.note)
    except credit.CreditError as e:
        raise _conflict(e) from None
    await session.commit()
    return await _detail(session, deal.id, user)


@router.post("/{deal_id}/book", response_model=DealDetail)
async def book_facility(
    deal_id: uuid.UUID,
    body: BookIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.CREDIT_OFFICER))],
) -> DealDetail:
    """Book the approved facility once every condition is met (409 lists what blocks it). Creates
    the facility with the decided limit, rate, tenor and covenants, or for a renewal deal updates
    the facility it renews in place, and moves the deal to DISBURSED. Inside this database
    only."""
    deal, company = await _locked_deal(session, deal_id, user)
    try:
        await credit.book(
            session,
            deal,
            company,
            user,
            body.initial_drawdown,
            show_names=sees_screening(user),
            today=datetime.now(UTC).date(),
            drop_covenants=body.drop_covenants,
        )
    except credit.CreditError as e:
        raise _conflict(e) from None
    await session.commit()
    return await _detail(session, deal.id, user)
