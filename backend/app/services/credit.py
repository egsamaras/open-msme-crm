"""Credit decisions and booking (SPEC 9: credit decisions are always made by people).

A credit officer records the decision on a deal in APPROVAL with a form; no agent proposes it, so
it is not an ApprovalItem. Every change is audited. DECLINED moves the deal to LOST. An approval
keeps the deal in APPROVAL until every condition precedent is met and the facility is booked,
which creates the Facility with the decided limit and covenants (so it reaches the early-warning
covenant rule, the credit memo context and the briefing) and moves the deal to DISBURSED. A
renewal deal (`deals.renews_facility_id`, opened from the reviews and renewals list) updates the
facility it renews in place instead.
Booking stays inside this database: there is no core-banking call.
"""

import uuid
from collections.abc import Collection, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    AgentRun,
    AuditEvent,
    BeneficialOwner,
    Company,
    CovenantTest,
    CreditDecision,
    Deal,
    DecisionCondition,
    Document,
    EarlyWarningSignal,
    Facility,
    FacilityUtilization,
    Task,
    User,
)
from app.models.enums import (
    ISLAMIC_PRODUCTS,
    ConditionStatus,
    CreditOutcome,
    DealStage,
    EwsStatus,
    EwsTrigger,
    KybStatus,
    TaskSource,
    TaskStatus,
)
from app.schemas.crm import (
    ChecklistItem,
    ConditionOut,
    CovenantTerm,
    CreditDecisionOut,
    DecisionIn,
)
from app.services import audit, covenants, locks, renewals, screening
from app.services import financial_math as fm
from app.services.pipeline import CREDIT_ROLES, build_checklist, checklist_complete

CAM_AGENT = "cam_draft"  # `app.agents.graphs.cam.AGENT` (services don't import the graphs)
APPROVED_OUTCOMES = frozenset({CreditOutcome.APPROVED, CreditOutcome.APPROVED_WITH_CONDITIONS})
# The two stage probabilities a decision or booking sets (as in the deal routes).
LOST_PROBABILITY = 0
DISBURSED_PROBABILITY = 100


class CreditError(Exception):
    """A decision, condition or booking that can't go ahead; `problems` says why (409)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def facility_id_for(decision_id: uuid.UUID) -> uuid.UUID:
    """The booked facility's id is derived from the decision, so a second booking can't add one."""
    return uuid.uuid5(decision_id, "facility")


def decision_blockers(
    deal: Deal,
    user: User,
    existing: CreditDecision | None,
    opened_by: uuid.UUID | None = None,
    drafted_by: Collection[uuid.UUID] = (),
) -> list[str]:
    """Why `user` can't record the credit decision on `deal` now. Empty when they can.

    `opened_by` is who opened the deal (`opener_of`): an admin who opens a renewal deal leaves it
    owned by the account's RM, or by nobody, so the owner rule alone would not exclude them.
    `drafted_by` are the people who started the deal's credit memo drafts (`memo_drafters`): an
    admin may draft the memo (the RM's route lets admins in), and whoever authored the credit
    case doesn't decide it."""
    out = []
    if existing is not None:
        out.append("The credit decision is already recorded")
    if deal.stage != DealStage.APPROVAL:
        out.append("A decision is recorded only on a deal in Approval")
    if user.role not in CREDIT_ROLES:
        out.append("Only a credit officer or an admin records the credit decision")
    elif deal.owner_id is not None and deal.owner_id == user.id:
        out.append("The deal's owner can't record its credit decision")
    elif opened_by is not None and opened_by == user.id:
        out.append("The person who opened this deal can't record its credit decision")
    elif user.id in drafted_by:
        out.append(
            "The person who drafted this deal's credit memo can't record its credit decision"
        )
    return out


def renewal_below_drawn(approved_amount: Decimal, facility: Facility) -> str | None:
    """Why a renewal can't be approved at `approved_amount`: below what the facility has drawn,
    it could never be booked (a renewal keeps the drawn amount, and the app records no paydown).
    None when the amount covers it."""
    if approved_amount >= facility.utilized_amount:
        return None
    return (
        f"The approved amount ({approved_amount}) is below the facility's drawn amount "
        f"({facility.utilized_amount}): a renewal keeps the drawn amount, so the limit must be at "
        "least that"
    )


async def opener_of(session: AsyncSession, deal_id: uuid.UUID) -> uuid.UUID | None:
    """Who opened the deal: the actor of its first `deal.create` audit event (None for a seeded
    deal, which has none)."""
    return await session.scalar(
        select(AuditEvent.actor_user_id)
        .where(
            AuditEvent.action == "deal.create",
            AuditEvent.entity_type == "deal",
            AuditEvent.entity_id == str(deal_id),
        )
        .order_by(AuditEvent.seq)
        .limit(1)
    )


async def memo_drafters(session: AsyncSession, deal_id: uuid.UUID) -> set[uuid.UUID]:
    """Who started a credit memo draft (`cam_draft` run, whose starter is the SUBMIT_CAM
    initiator) on the deal, whatever became of it."""
    rows = await session.scalars(
        select(AgentRun.triggered_by_id).where(
            AgentRun.deal_id == deal_id,
            AgentRun.agent_name == CAM_AGENT,
            AgentRun.triggered_by_id.is_not(None),
        )
    )
    return {r for r in rows if r is not None}


def booking_blockers(
    deal: Deal,
    decision: CreditDecision | None,
    conditions: Sequence[DecisionCondition],
    owners: Sequence[BeneficialOwner],
    company: Company,
    checklist: Sequence[ChecklistItem],
    *,
    ubo_threshold_pct: Decimal,
    show_names: bool,
) -> list[str]:
    """Why the decided facility can't be booked yet. Empty when it can."""
    if decision is None:
        return ["Record the credit decision first"]
    if decision.facility_id is not None:
        return ["Already booked"]
    if decision.outcome not in APPROVED_OUTCOMES:
        return ["The credit decision was a decline: there is nothing to book"]
    if deal.stage != DealStage.APPROVAL:
        return [f"The deal is in {deal.stage.value}, not Approval"]
    out = []
    open_conditions = [c for c in conditions if c.status != ConditionStatus.MET]
    if open_conditions:
        n = len(open_conditions)
        out.append(f"{n} condition{'s' if n != 1 else ''} precedent still open")
    out += screening.gate_blockers(owners, ubo_threshold_pct, show_names=show_names)
    if company.kyb_status == KybStatus.FLAGGED:
        out.append("The account's KYB is flagged")
    if not checklist_complete(checklist):
        out.append("The document checklist is not complete")
    return out


async def conditions_of(session: AsyncSession, decision_id: uuid.UUID) -> list[DecisionCondition]:
    return list(
        await session.scalars(
            select(DecisionCondition)
            .where(DecisionCondition.decision_id == decision_id)
            .order_by(DecisionCondition.position, DecisionCondition.created_at)
        )
    )


async def decision_of(session: AsyncSession, deal_id: uuid.UUID) -> CreditDecision | None:
    return await session.scalar(select(CreditDecision).where(CreditDecision.deal_id == deal_id))


async def company_booking_blockers(
    session: AsyncSession,
    deal: Deal,
    company: Company,
    decision: CreditDecision | None,
    conditions: Sequence[DecisionCondition],
    *,
    show_names: bool,
    today: date,
) -> list[str]:
    owners = list(
        await session.scalars(
            select(BeneficialOwner)
            .where(BeneficialOwner.company_id == company.id)
            .order_by(BeneficialOwner.ownership_pct.desc(), BeneficialOwner.full_name)
        )
    )
    docs = await session.scalars(select(Document).where(Document.company_id == company.id))
    return booking_blockers(
        deal,
        decision,
        conditions,
        owners,
        company,
        build_checklist(docs, today),
        ubo_threshold_pct=get_settings().ubo_threshold_pct,
        show_names=show_names,
    )


async def decision_out(
    session: AsyncSession, decision: CreditDecision, conditions: Sequence[DecisionCondition]
) -> CreditDecisionOut:
    ids = {decision.decided_by_id, *(c.met_by_id for c in conditions if c.met_by_id)}
    names = dict(
        (await session.execute(select(User.id, User.full_name).where(User.id.in_(ids)))).all()
    )
    return CreditDecisionOut(
        id=decision.id,
        outcome=decision.outcome,
        approved_amount=decision.approved_amount,
        tenor_months=decision.tenor_months,
        rate_pct=decision.rate_pct,
        covenants=[CovenantTerm.model_validate(c) for c in decision.covenants or []],
        note=decision.note,
        decided_by_name=names.get(decision.decided_by_id),
        decided_at=decision.decided_at,
        facility_id=decision.facility_id,
        conditions=[
            ConditionOut(
                id=c.id,
                text=c.text,
                status=c.status,
                met_by_name=names.get(c.met_by_id) if c.met_by_id else None,
                met_at=c.met_at,
                met_note=c.met_note,
            )
            for c in conditions
        ],
    )


def _covenants_json(covenants: Sequence[CovenantTerm]) -> list[dict[str, Any]]:
    """The Facility.covenants shape ({metric, operator, threshold}) plus the test frequency."""
    return [
        {
            "metric": c.metric,
            "operator": c.operator,
            "threshold": str(c.threshold),
            "frequency": c.frequency.value,
        }
        for c in covenants
    ]


async def close_decision_task(session: AsyncSession, deal: Deal) -> list[uuid.UUID]:
    """Mark DONE the OPEN 'Credit decision' task approving the deal's credit memo opened for the
    reviewing credit officer (`_apply_submit_cam`), now that the decision is recorded, the
    facility booked or the deal lost. Found through the approval item the draft memo names, not
    the title. Row-locked; callers call it before their first audit record, so task rows are
    locked before the audit lock, as a task edit takes them. Returns the ids closed."""
    raw = (deal.draft_cam or {}).get("approval_item_id")
    if not raw:
        return []
    try:
        approval_id = uuid.UUID(str(raw))
    except ValueError:
        return []
    from app.agents.actions import derived_id_of  # local: actions imports the services

    tasks = list(
        await session.scalars(
            select(Task)
            .where(
                Task.id == derived_id_of(approval_id, "credit-decision"),
                Task.status == TaskStatus.OPEN,
                Task.source == TaskSource.AGENT,
            )
            .with_for_update()
        )
    )
    for task in tasks:
        task.status = TaskStatus.DONE
    if tasks:
        await session.flush()
    return [t.id for t in tasks]


async def record_decision(
    session: AsyncSession, deal: Deal, user: User, body: DecisionIn
) -> CreditDecision:
    """Record the decision (the caller holds the deal row lock). DECLINED moves the deal to LOST."""
    existing = await decision_of(session, deal.id)
    problems = decision_blockers(
        deal,
        user,
        existing,
        await opener_of(session, deal.id),
        await memo_drafters(session, deal.id),
    )
    if problems:
        raise CreditError(problems)
    renewed = (
        await session.get(Facility, deal.renews_facility_id) if deal.renews_facility_id else None
    )
    if (
        renewed is not None
        and body.outcome in APPROVED_OUTCOMES
        and body.approved_amount is not None
        and (below := renewal_below_drawn(body.approved_amount, renewed)) is not None
    ):
        # A decision is recorded once and the app records no paydown, so such a renewal could
        # never be booked.
        raise CreditError([below])
    now = datetime.now(UTC)
    decision = CreditDecision(
        id=uuid.uuid4(),
        deal_id=deal.id,
        outcome=body.outcome,
        approved_amount=body.approved_amount,
        tenor_months=body.tenor_months,
        rate_pct=body.rate_pct,
        covenants=_covenants_json(body.covenants),
        note=body.note,
        decided_by_id=user.id,
        decided_at=now,
    )
    session.add(decision)
    await session.flush()  # no ORM relationship orders the inserts, so the parent goes first
    conditions = [
        DecisionCondition(decision_id=decision.id, position=i, text=text)
        for i, text in enumerate(body.conditions)
    ]
    session.add_all(conditions)
    await session.flush()
    # The decision the officer's task asked for is recorded (declined or approved).
    decision_tasks_closed = await close_decision_task(session, deal)
    await audit.record(
        session,
        action="deal.decision",
        entity_type="deal",
        entity_id=deal.id,
        payload={
            "decision_id": str(decision.id),
            "outcome": body.outcome.value,
            "approved_amount": str(body.approved_amount) if body.approved_amount else None,
            "tenor_months": body.tenor_months,
            "rate_pct": str(body.rate_pct) if body.rate_pct is not None else None,
            "conditions": body.conditions,
            "covenants": decision.covenants,
            "tasks_closed": [str(t) for t in decision_tasks_closed],
        },
        actor_user_id=user.id,
    )
    if body.outcome == CreditOutcome.DECLINED:
        await _move(session, deal, DealStage.LOST, LOST_PROBABILITY, user)
    return decision


async def mark_condition_met(
    session: AsyncSession,
    deal: Deal,
    condition: DecisionCondition,
    decision: CreditDecision,
    user: User,
    note: str,
) -> None:
    if decision.facility_id is not None:
        raise CreditError(["Already booked"])
    if deal.stage != DealStage.APPROVAL:
        raise CreditError([f"The deal is in {deal.stage.value}, not Approval"])
    if condition.status == ConditionStatus.MET:
        raise CreditError(["This condition is already met"])
    condition.status = ConditionStatus.MET
    condition.met_by_id = user.id
    condition.met_at = datetime.now(UTC)
    condition.met_note = note
    await audit.record(
        session,
        action="deal.condition_met",
        entity_type="deal",
        entity_id=deal.id,
        payload={"condition_id": str(condition.id), "text": condition.text, "note": note},
        actor_user_id=user.id,
    )


async def book(
    session: AsyncSession,
    deal: Deal,
    company: Company,
    user: User,
    initial_drawdown: Decimal,
    *,
    show_names: bool,
    today: date,
    drop_covenants: Sequence[str] = (),
) -> Facility:
    """Book the decided facility (the caller holds the deal row lock) and move the deal to
    DISBURSED. Raises CreditError with every blocker. On a renewal, `drop_covenants` confirms
    the facility's covenants the decision leaves out or moves to another test frequency
    (`dropped_covenants`)."""
    if user.role not in CREDIT_ROLES:
        raise CreditError(["Only a credit officer or an admin books a facility"])
    # Booking sets a facility's covenants, so a portfolio scan writing covenant results waits for
    # it (or it for the scan): the scan never records results for superseded terms.
    await covenants.lock_scan(session)
    # Booking may move the company's next credit review (`_bring_review_forward`). Lock the
    # company row now, before the first audit record takes the audit lock, in the order every
    # other company writer takes them (row, then audit): flushing that change while holding the
    # audit lock would wait for the row against a writer holding the row and waiting for the
    # audit lock, and the two would deadlock.
    await locks.lock_company(session, company.id)
    decision = await decision_of(session, deal.id)
    conditions = await conditions_of(session, decision.id) if decision else []
    problems = await company_booking_blockers(
        session, deal, company, decision, conditions, show_names=show_names, today=today
    )
    if problems:
        raise CreditError(problems)
    assert decision is not None and decision.approved_amount is not None
    assert decision.tenor_months is not None and decision.rate_pct is not None
    renewed = (
        await locks.lock_facility(session, deal.renews_facility_id)
        if deal.renews_facility_id
        else None
    )
    if renewed is not None:
        if initial_drawdown != 0:
            raise CreditError(["A renewal keeps the facility's drawn amount; leave the drawdown 0"])
        return await _renew(
            session, deal, company, user, decision, renewed, today=today, confirmed=drop_covenants
        )
    if initial_drawdown > decision.approved_amount:
        raise CreditError(["The first drawdown can't be more than the approved amount"])

    facility = Facility(
        id=facility_id_for(decision.id),
        company_id=company.id,
        product=deal.product,
        is_islamic=deal.product in ISLAMIC_PRODUCTS,
        sanctioned_limit=decision.approved_amount,
        utilized_amount=initial_drawdown,
        rate_pct=decision.rate_pct,
        start_date=today,
        maturity_date=fm.add_months(today, decision.tenor_months),
        covenants=_booked_covenants(decision, None, today),
    )
    session.add(facility)
    await session.flush()
    session.add(
        FacilityUtilization(facility_id=facility.id, as_of=today, utilized_amount=initial_drawdown)
    )
    decision.facility_id = facility.id
    review_before = _bring_review_forward(company, today)
    review_tasks_closed = await _close_review_tasks(session, company, review_before)
    # Normally closed when the decision was recorded; this catches one left open before that.
    review_tasks_closed += await close_decision_task(session, deal)
    await audit.record(
        session,
        action="facility.created",
        entity_type="facility",
        entity_id=facility.id,
        payload={
            "company_id": str(company.id),
            "deal_id": str(deal.id),
            "decision_id": str(decision.id),
            "product": facility.product.value,
            "sanctioned_limit": str(facility.sanctioned_limit),
            "utilized_amount": str(initial_drawdown),
            "rate_pct": str(facility.rate_pct),
            "start_date": facility.start_date.isoformat(),
            "maturity_date": facility.maturity_date.isoformat() if facility.maturity_date else None,
            "covenants": facility.covenants,
        },
        actor_user_id=user.id,
    )
    await _booked(
        session, deal, company, user, decision, facility, review_before, review_tasks_closed
    )
    return facility


async def _close_review_tasks(
    session: AsyncSession, company: Company, review_before: date | None
) -> list[uuid.UUID]:
    """When booking brought the annual review forward, the preparation task opened for the
    review date it had is obsolete (`renewals.no_longer_due`; one for the new date is asked for
    afresh): mark it DONE. Called before booking's first audit record, so task rows are locked
    before the audit lock, as a task edit takes them."""
    if review_before == company.next_credit_review:
        return []
    return await renewals.close_prep_tasks(
        session, renewals.ANNUAL_REVIEW, company.id, review_before
    )


def _bring_review_forward(company: Company, today: date) -> date | None:
    """Set the next credit review to today plus the interval if none is due sooner; returns the
    date it had before."""
    review = fm.add_months(today, get_settings().credit_review_interval_months)
    before = company.next_credit_review
    if before is None or before > review:
        company.next_credit_review = review
    return before


def _facility_terms(facility: Facility) -> dict[str, Any]:
    return {
        "sanctioned_limit": str(facility.sanctioned_limit),
        "rate_pct": str(facility.rate_pct),
        "maturity_date": facility.maturity_date.isoformat() if facility.maturity_date else None,
        "covenants": list(facility.covenants or []),
    }


def _booked_covenants(
    decision: CreditDecision, facility: Facility | None, today: date
) -> list[dict[str, Any]]:
    """The decided covenants as booked: each takes effect today (`covenants.effective_from`), so
    it is tested only on periods that start from today. On a renewal, a covenant the facility
    already carries with the same terms and frequency keeps the date it had (none for one tested
    from the facility's start), as nothing about it changed."""
    kept = {
        (covenants.covenant_key(c), covenants.frequency_of(c)): c.get(covenants.EFFECTIVE_FROM)
        for c in (facility.covenants or [] if facility is not None else [])
    }
    out = []
    for c in decision.covenants or []:
        key = (covenants.covenant_key(c), covenants.frequency_of(c))
        since = kept[key] if key in kept else today.isoformat()
        booked = {k: v for k, v in c.items() if k != covenants.EFFECTIVE_FROM}
        if since:
            booked[covenants.EFFECTIVE_FROM] = since
        out.append(booked)
    return out


def removed_covenants(decision: CreditDecision, facility: Facility) -> list[str]:
    """The keys of the covenants `facility` carries now that a renewal `decision` leaves out
    altogether: booking removes them (and with them any open breach)."""
    decided = {covenants.covenant_key(c) for c in decision.covenants or []}
    return [
        key
        for key in (covenants.covenant_key(c) for c in facility.covenants or [])
        if key not in decided
    ]


def retermed_covenants(decision: CreditDecision, facility: Facility) -> list[str]:
    """The keys of the covenants `facility` carries now that a renewal `decision` keeps (same
    metric, operator and threshold) on another test frequency. Booking re-books such a covenant
    from today (`_booked_covenants`), so every earlier test of it, an open breach included, stops
    being in force (`covenants.in_force_for`): as good as removing that breach."""
    decided: dict[str, set[Any]] = {}
    for c in decision.covenants or []:
        decided.setdefault(covenants.covenant_key(c), set()).add(covenants.frequency_of(c))
    out = []
    for c in facility.covenants or []:
        key = covenants.covenant_key(c)
        if key in decided and covenants.frequency_of(c) not in decided[key] and key not in out:
            out.append(key)
    return out


def dropped_covenants(decision: CreditDecision, facility: Facility) -> list[str]:
    """The keys of the covenants whose standing booking the renewal `decision` would end, so it
    must be confirmed (`drop_covenants`): the ones it leaves out (`removed_covenants`) and the ones
    it keeps on another test frequency (`retermed_covenants`), which re-books them from today and
    so leaves any open breach behind as superseded history."""
    removed = removed_covenants(decision, facility)
    return removed + [k for k in retermed_covenants(decision, facility) if k not in removed]


async def _renew(
    session: AsyncSession,
    deal: Deal,
    company: Company,
    user: User,
    decision: CreditDecision,
    facility: Facility,
    *,
    today: date,
    confirmed: Sequence[str] = (),
) -> Facility:
    """Book a renewal deal: the facility it renews takes the decided limit, rate, tenor (from
    today) and covenants. No new facility, so the early-warning rules, the credit memo and the
    briefing keep seeing one. The drawn amount and history stay."""
    assert decision.approved_amount is not None and decision.tenor_months is not None
    assert decision.rate_pct is not None
    if decision.approved_amount < facility.utilized_amount:
        # Recording the decision refuses this, so only a drawn amount that grew since gets here.
        raise CreditError(
            [
                f"The renewed limit ({decision.approved_amount}) is below the drawn amount "
                f"({facility.utilized_amount}), so it can't be booked. Move this deal to Lost "
                "and open a new renewal with a limit at or above the drawn amount"
            ]
        )
    dropped = removed_covenants(decision, facility)
    retermed = retermed_covenants(decision, facility)
    unconfirmed = [k for k in dropped if k not in set(confirmed)]
    unconfirmed_retermed = [k for k in retermed if k not in set(confirmed)]
    problems = []
    if unconfirmed:
        problems.append(
            "The renewal removes the facility's covenant"
            f"{'s' if len(unconfirmed) != 1 else ''} {', '.join(unconfirmed)}; confirm the "
            "removal (drop_covenants) or record the covenants on the decision"
        )
    if unconfirmed_retermed:
        problems.append(
            "The renewal changes the test frequency of the facility's covenant"
            f"{'s' if len(unconfirmed_retermed) != 1 else ''} {', '.join(unconfirmed_retermed)}, "
            "which restarts its testing from today and leaves its earlier tests (any open breach "
            "included) out of force; confirm it (drop_covenants) or keep the frequency on the "
            "decision"
        )
    if problems:
        raise CreditError(problems)
    before = _facility_terms(facility)
    old_maturity = facility.maturity_date
    # A utilisation point on the booking day at the drawn amount, measured against the new limit
    # (`ews_rules.limit_on`), so the utilisation run under the new limit starts here.
    point = await session.scalar(
        select(FacilityUtilization).where(
            FacilityUtilization.facility_id == facility.id, FacilityUtilization.as_of == today
        )
    )
    if point is None:
        session.add(
            FacilityUtilization(
                facility_id=facility.id, as_of=today, utilized_amount=facility.utilized_amount
            )
        )
    else:
        point.utilized_amount = facility.utilized_amount
    facility.sanctioned_limit = decision.approved_amount
    facility.rate_pct = decision.rate_pct
    facility.maturity_date = fm.add_months(today, decision.tenor_months)
    facility.covenants = _booked_covenants(decision, facility, today)
    decision.facility_id = facility.id
    # The renewal-pack task opened for the old maturity is done with (`renewals.no_longer_due`).
    closed = (
        await renewals.close_prep_tasks(session, renewals.MATURITY, facility.id, old_maturity)
        if old_maturity != facility.maturity_date
        else []
    )
    review_before = _bring_review_forward(company, today)
    review_tasks_closed = await _close_review_tasks(session, company, review_before)
    review_tasks_closed += await close_decision_task(session, deal)
    # Last lock before the first audit record, so signal rows are locked before the audit lock.
    superseded = await _superseded_breach_alerts(session, facility)
    resolved = await _resolve_superseded(session, superseded, deal, user)
    await audit.record(
        session,
        action="facility.renewed",
        entity_type="facility",
        entity_id=facility.id,
        payload={
            "company_id": str(company.id),
            "deal_id": str(deal.id),
            "decision_id": str(decision.id),
            "booked_on": today.isoformat(),
            "before": before,
            "after": _facility_terms(facility),
            "covenants_removed": dropped,
            "covenants_retermed": retermed,
            "tasks_closed": [str(t) for t in closed],
            "signals_resolved": resolved,
        },
        actor_user_id=user.id,
    )
    await _booked(
        session, deal, company, user, decision, facility, review_before, review_tasks_closed
    )
    return facility


async def _superseded_breach_alerts(
    session: AsyncSession, facility: Facility
) -> list[EarlyWarningSignal]:
    """The facility's unresolved COVENANT_BREACH alerts (row-locked) whose cited test
    (`source_record_ids` = [facility id, test id]) the facility's covenants, as just rebooked, no
    longer schedule (`covenants.in_force_for`): the renewal removed the covenant or moved it to
    another test frequency, so that breach stopped counting. No scan refreshes or closes such an
    alert (its finding is gone), so the renewal resolves it. An alert whose test is gone counts
    as superseded too."""
    signals = list(
        await session.scalars(
            select(EarlyWarningSignal)
            .where(
                EarlyWarningSignal.company_id == facility.company_id,
                EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
                EarlyWarningSignal.status != EwsStatus.RESOLVED,
            )
            .order_by(EarlyWarningSignal.id)
            .with_for_update()
        )
    )
    out = []
    for sig in signals:
        cited = (sig.metrics or {}).get("source_record_ids") or []
        if len(cited) < 2 or str(cited[0]) != str(facility.id):
            continue
        try:
            test_id = uuid.UUID(str(cited[1]))
        except ValueError:
            continue
        test = await session.get(CovenantTest, test_id)
        if test is None or not covenants.in_force_for(facility, test.covenant_key, test.test_date):
            out.append(sig)
    return out


async def _resolve_superseded(
    session: AsyncSession, signals: Sequence[EarlyWarningSignal], deal: Deal, user: User
) -> list[str]:
    """Resolve the alerts a renewal superseded (`_superseded_breach_alerts`), each audited as
    `ews.resolved`. Returns their ids."""
    now = datetime.now(UTC)
    note = (
        f'Closed by the renewal booked on deal "{deal.title}" ({deal.id}): the covenant test '
        "it cites is no longer in force under the renewed terms"
    )
    out = []
    for sig in signals:
        before = sig.status
        sig.status = EwsStatus.RESOLVED
        sig.resolution_note = note
        sig.resolved_by_id = user.id
        sig.resolved_at = now
        out.append(str(sig.id))
        await audit.record(
            session,
            action="ews.resolved",
            entity_type="early_warning_signal",
            entity_id=sig.id,
            payload={
                "from": before.value,
                "to": EwsStatus.RESOLVED.value,
                "note": note,
                "via": "renewal booking",
                "deal_id": str(deal.id),
            },
            actor_user_id=user.id,
        )
    return out


async def _booked(
    session: AsyncSession,
    deal: Deal,
    company: Company,
    user: User,
    decision: CreditDecision,
    facility: Facility,
    review_before: date | None,
    review_tasks_closed: Sequence[uuid.UUID] = (),
) -> None:
    await audit.record(
        session,
        action="deal.booked",
        entity_type="deal",
        entity_id=deal.id,
        payload={
            "decision_id": str(decision.id),
            "facility_id": str(facility.id),
            "renewal": deal.renews_facility_id is not None,
            "next_credit_review": {
                "from": review_before.isoformat() if review_before else None,
                "to": company.next_credit_review.isoformat()
                if company.next_credit_review
                else None,
            },
            "tasks_closed": [str(t) for t in review_tasks_closed],
        },
        actor_user_id=user.id,
    )
    await _move(session, deal, DealStage.DISBURSED, DISBURSED_PROBABILITY, user)


async def _move(
    session: AsyncSession, deal: Deal, stage: DealStage, probability: int, user: User
) -> None:
    before = {"stage": deal.stage.value, "probability_pct": deal.probability_pct}
    deal.stage = stage
    deal.probability_pct = probability
    await audit.record(
        session,
        action="deal.update",
        entity_type="deal",
        entity_id=deal.id,
        payload={"from": before, "to": {"stage": stage.value, "probability_pct": probability}},
        actor_user_id=user.id,
    )
