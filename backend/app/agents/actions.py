"""What an approved action does, and the payload shape a reviewer may edit.

Each action type has a Pydantic payload schema (edits are validated against it) and an applier
that runs only after approval. Appliers are idempotent: rows they create get a UUID derived from
the approval item, so a retried apply can't create duplicates. Outbound email is never sent:
it lands in the outbox as SIMULATED (SPEC 4.1, rule 6).
"""

import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    ApprovalItem,
    BeneficialOwner,
    Company,
    CovenantTest,
    CovenantWaiver,
    Deal,
    Document,
    EarlyWarningSignal,
    Facility,
    OutboxMessage,
    ScreeningResult,
    Task,
    User,
)
from app.models.enums import (
    ActionType,
    CovenantTestStatus,
    DealStage,
    EwsStatus,
    EwsTrigger,
    KybStatus,
    OutboxStatus,
    ScreeningList,
    ScreeningResultStatus,
    ScreeningStatus,
    TaskSource,
    TaskStatus,
    VerificationStatus,
    WatchStatus,
)
from app.services import locks
from app.services.access import can_hold
from app.services.ews_rules import EXPIRING_DOCS, renewal_complete
from app.services.outcomes import CONFIRMED_HIT_SKIP

_NS = uuid.UUID("0b8f3f0e-6b1c-4d3e-9a7f-2a1d5c9e8b47")


def derived_id(approval: ApprovalItem, kind: str) -> uuid.UUID:
    return derived_id_of(approval.id, kind)


def derived_id_of(approval_id: uuid.UUID, kind: str) -> uuid.UUID:
    """`derived_id` from the approval item's id alone (e.g. one a deal's draft memo names)."""
    return uuid.uuid5(_NS, f"{approval_id}:{kind}")


def _in_days(n: int) -> date:
    return datetime.now(UTC).date() + timedelta(days=n)


async def _task(
    session: AsyncSession,
    approval: ApprovalItem,
    kind: str,
    *,
    company_id: uuid.UUID,
    assignee_id: uuid.UUID | None,
    title: str,
    due_in: int,
    deal_id: uuid.UUID | None = None,
) -> uuid.UUID:
    task_id = derived_id(approval, kind)
    await session.merge(
        Task(
            id=task_id,
            company_id=company_id,
            deal_id=deal_id,
            assignee_id=assignee_id,
            title=title[:255],
            due_date=_in_days(due_in),
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )
    return task_id


class EvidenceItem(BaseModel):
    """One record shown to the reviewer of a person's proposal, formatted by deterministic code."""

    id: uuid.UUID | None = None
    kind: str = Field(max_length=32)
    label: str = Field(max_length=200)
    value: str = Field(max_length=500)
    date: dt.date | None = None


class CreateTaskPayload(BaseModel):
    company_id: uuid.UUID
    title: str = Field(min_length=3, max_length=255)
    due_date: date | None = None
    assignee_id: uuid.UUID | None = None
    rationale: str | None = Field(default=None, max_length=2000)
    # Set only on a renewal or annual-review task a person or the renewals job asked for
    # (`services.renewals`); locked for the reviewer.
    kind: Literal["MATURITY", "ANNUAL_REVIEW"] | None = None
    facility_id: uuid.UUID | None = None
    due_on: date | None = Field(default=None, description="The maturity or review date")
    evidence: list[EvidenceItem] | None = None
    note: str | None = Field(default=None, max_length=2000)


class SendEmailPayload(BaseModel):
    company_id: uuid.UUID
    # Plain pattern, not EmailStr: synthetic contacts use reserved demo domains.
    to_address: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=255)
    subject: str = Field(min_length=3, max_length=255)
    body: str = Field(min_length=10, max_length=10_000)


async def _apply_create_task(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    p = CreateTaskPayload.model_validate(payload.model_dump())
    if p.kind is not None:
        from app.services.preconditions import renewal_task_stale  # local: keep this light

        # Approved after the facility was renewed or the review recorded (a race with the
        # approve-time check): the task would be for a date that no longer applies. Lock the
        # company (and the facility, for a renewal) first, in the order booking and recording the
        # review take them: the check and the insert then wait for a writer moving the date, and
        # one that runs after sees this task when it closes the preparation tasks
        # (`renewals.close_prep_tasks`). The locks re-read both rows.
        locked = await locks.lock_company(session, p.company_id)
        assert locked is not None
        if p.kind == "MATURITY" and p.facility_id is not None:
            await locks.lock_facility(session, p.facility_id)
        why = await renewal_task_stale(session, p.model_dump(mode="json"))
        if why:
            return {"skipped": why}
    company = await session.get(Company, p.company_id)
    assert company is not None
    # The first who can hold the account (active, and may see it): the named assignee, the
    # account's RM, the person who started the run. A cron scan has no starter, and the account
    # may have changed hands while the proposal waited. If none can, the task stays unassigned.
    assignee_id = None
    for candidate in (p.assignee_id, company.rm_id, approval.initiator_id):
        if candidate and can_hold(await session.get(User, candidate), company):
            assignee_id = candidate
            break
    task_id = derived_id(approval, "task")
    await session.merge(
        Task(
            id=task_id,
            company_id=p.company_id,
            assignee_id=assignee_id,
            title=p.title,
            due_date=p.due_date,
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )
    return {"task_id": str(task_id), "assignee_id": str(assignee_id) if assignee_id else None}


async def _apply_send_email(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    p = SendEmailPayload.model_validate(payload.model_dump())
    msg_id = derived_id(approval, "outbox")
    await session.merge(
        OutboxMessage(
            id=msg_id,
            approval_item_id=approval.id,
            company_id=p.company_id,
            to_address=str(p.to_address),
            subject=p.subject,
            body=p.body,
            status=OutboxStatus.SIMULATED,
        )
    )
    return {"outbox_message_id": str(msg_id), "status": "SIMULATED"}


class EscalateEwsPayload(BaseModel):
    company_id: uuid.UUID
    signal_ids: list[uuid.UUID] = Field(min_length=1)
    summary: str = Field(min_length=20, max_length=4000, description="Note to the credit officer")
    rm_task_title: str = Field(min_length=3, max_length=255)
    rationale: str | None = Field(default=None, max_length=2000)


async def _apply_escalate_ews(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    p = EscalateEwsPayload.model_validate(payload.model_dump())
    # The scan's lock first, as the waiver applier takes it: a waiver approved at the same moment
    # resolves its breach alerts either wholly before this reads them or after this commits, so
    # an alert it resolved is never written back to INVESTIGATING. The rows are locked and
    # re-read too (`populate_existing`), so a status loaded earlier in the session isn't trusted.
    from app.services import covenants  # local: keep this module light

    await covenants.lock_scan(session)
    company = await session.get(Company, p.company_id)
    assert company is not None
    signals = list(
        await session.scalars(
            select(EarlyWarningSignal)
            .where(
                EarlyWarningSignal.id.in_(p.signal_ids),
                EarlyWarningSignal.company_id == p.company_id,
            )
            .order_by(EarlyWarningSignal.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    signals = [sig for sig in signals if sig.status != EwsStatus.RESOLVED]
    if not signals:
        # Every alert it escalates was resolved while it waited (a covenant waiver, say): the
        # approve check came first; this catches a race. No review or call task for a closed alert.
        return {"skipped": "the alerts it escalates were resolved since"}
    moved = []
    for sig in signals:
        if sig.status == EwsStatus.OPEN:
            sig.status = EwsStatus.INVESTIGATING
            moved.append(str(sig.id))
    name = company.trading_name or company.legal_name
    review = await _task(
        session,
        approval,
        "credit-review",
        company_id=p.company_id,
        assignee_id=approval.reviewer_id,
        title=f"Credit review of early-warning signals: {name}",
        due_in=3,
    )
    call = await _task(
        session,
        approval,
        "rm-call",
        company_id=p.company_id,
        assignee_id=company.rm_id,
        title=p.rm_task_title,
        due_in=2,
    )
    return {
        "signals_investigating": [str(s.id) for s in signals],
        "signals_moved": moved,  # the ones this approval moved from OPEN
        "credit_review_task_id": str(review),
        "rm_task_id": str(call),
    }


class CamSection(BaseModel):
    key: str = Field(max_length=64)
    title: str = Field(min_length=3, max_length=120)
    body: str = Field(min_length=20, max_length=8000)


class SubmitCamPayload(BaseModel):
    company_id: uuid.UUID
    deal_id: uuid.UUID
    sections: list[CamSection] = Field(min_length=1, max_length=12)
    risk_grade: int = Field(ge=1, le=10, description="Indicative grade, 1 strongest, 10 weakest")
    ratios: dict[str, str | None]
    assumptions: dict[str, str]
    # The amount the memo appraised (the deal's requested amount when drafted); locked. None only
    # on a memo proposed before this was recorded.
    requested_amount: Decimal | None = Field(default=None, description="The amount appraised")
    rationale: str | None = Field(default=None, max_length=2000)


async def _apply_submit_cam(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    from app.services import audit  # local: audit imports models, keep this module light

    p = SubmitCamPayload.model_validate(payload.model_dump())
    deal = await session.get(Deal, p.deal_id, with_for_update=True)
    assert deal is not None
    if deal.stage != DealStage.CREDIT_UNDERWRITING:
        # Someone moved the deal while the memo waited; don't drag it back.
        return {"skipped": f"deal is now in {deal.stage.value}"}
    from app.services.preconditions import cam_amount_moved  # local: avoids a cycle

    if moved := cam_amount_moved(p.requested_amount, deal):
        # The approve-time check came first; this catches a race with an amount change.
        return {"skipped": moved}
    if await screening_gate(session, p.company_id):
        # An owner's screening opened while the memo waited (the approve check came first).
        return {"skipped": "owner screening is open"}
    before = deal.stage
    deal.stage = DealStage.APPROVAL
    deal.probability_pct = max(deal.probability_pct, 80)
    deal.credit_officer_id = approval.reviewer_id
    deal.draft_cam = {
        **p.model_dump(mode="json", exclude={"rationale"}),
        "approval_item_id": str(approval.id),
    }
    task = await _task(
        session,
        approval,
        "credit-decision",
        company_id=p.company_id,
        deal_id=deal.id,
        assignee_id=approval.reviewer_id,
        title=f"Credit decision: {deal.title}",
        due_in=5,
    )
    await audit.record(
        session,
        action="deal.update",
        entity_type="deal",
        entity_id=deal.id,
        payload={
            "from": {"stage": before.value},
            "to": {"stage": deal.stage.value, "credit_officer_id": str(approval.reviewer_id)},
            "via": "credit memo approval",
        },
        actor_user_id=approval.reviewer_id,
    )
    return {"deal_stage": deal.stage.value, "credit_decision_task_id": str(task)}


class Discrepancy(BaseModel):
    kind: str = Field(max_length=64)
    detail: str = Field(max_length=500)


class FlagKybPayload(BaseModel):
    company_id: uuid.UUID
    document_id: uuid.UUID
    reason: str = Field(min_length=10, max_length=2000)
    discrepancies: list[Discrepancy] = Field(min_length=1)
    rationale: str | None = Field(default=None, max_length=2000)


async def _apply_flag_kyb(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    p = FlagKybPayload.model_validate(payload.model_dump())
    company = await session.get(Company, p.company_id)
    doc = await session.get(Document, p.document_id)
    assert company is not None and doc is not None and doc.company_id == company.id
    company.kyb_status = KybStatus.FLAGGED
    doc.verification_status = VerificationStatus.REJECTED
    task = await _task(
        session,
        approval,
        "kyb-followup",
        company_id=company.id,
        assignee_id=company.rm_id,
        title=f"KYB issue on {doc.file_name}: obtain a corrected document",
        due_in=5,
    )
    return {"kyb_status": company.kyb_status.value, "document": "REJECTED", "task_id": str(task)}


class OwnerEntry(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    ownership_pct: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)


class UpdateKybRecordPayload(BaseModel):
    company_id: uuid.UUID
    document_id: uuid.UUID
    owners: list[OwnerEntry] = Field(min_length=1, max_length=20)
    discrepancies: list[Discrepancy] = Field(min_length=1)
    rationale: str | None = Field(default=None, max_length=2000)

    @field_validator("owners")
    @classmethod
    def _total_at_most_100(cls, owners: list[OwnerEntry]) -> list[OwnerEntry]:
        if sum((o.ownership_pct for o in owners), Decimal(0)) > Decimal(100):
            raise ValueError("ownership adds up to more than 100%")
        if len({o.full_name.casefold() for o in owners}) != len(owners):
            raise ValueError("an owner is listed twice")
        return owners


async def _apply_update_kyb_record(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    from app.services.preconditions import kyb_removed_with_screening  # local: avoids a cycle

    p = UpdateKybRecordPayload.model_validate(payload.model_dump())
    doc = await session.get(Document, p.document_id)
    assert doc is not None and doc.company_id == p.company_id
    # Removing an owner deletes their screening results with them, so an owner with a confirmed
    # hit or an open match stays (checked at approve time too; this catches a race).
    company_row = await locks.lock_company(session, p.company_id)
    assert company_row is not None
    removed = await kyb_removed_with_screening(
        session, p.company_id, [o.full_name for o in p.owners]
    )
    if removed:
        return {"skipped": removed}
    existing = {
        o.full_name.casefold(): o
        for o in await session.scalars(
            select(BeneficialOwner).where(BeneficialOwner.company_id == p.company_id)
        )
    }
    wanted = {o.full_name.casefold(): o for o in p.owners}
    changes: list[str] = []
    added: list[BeneficialOwner] = []
    for key, entry in wanted.items():
        row = existing.get(key)
        if row is None:
            owner = BeneficialOwner(
                id=derived_id(approval, f"owner:{key}"),
                company_id=p.company_id,
                full_name=entry.full_name,
                # The register doesn't state it; the company's country would be a guess that
                # could lower a close screening match below the threshold.
                nationality=None,
                ownership_pct=entry.ownership_pct,
                pep_status=ScreeningStatus.PENDING,
                sanctions_status=ScreeningStatus.PENDING,
            )
            session.add(owner)
            added.append(owner)
            changes.append(f"added {entry.full_name} at {entry.ownership_pct}%")
        elif row.ownership_pct != entry.ownership_pct:
            changes.append(f"{row.full_name}: {row.ownership_pct}% -> {entry.ownership_pct}%")
            row.ownership_pct = entry.ownership_pct
    for key, row in existing.items():
        if key not in wanted:
            changes.append(f"removed {row.full_name}")
            await session.delete(row)
    doc.verification_status = VerificationStatus.VERIFIED
    doc.extracted_fields = {
        **(doc.extracted_fields or {}),
        "owners": [o.model_dump(mode="json") for o in p.owners],
    }
    await session.flush()
    screened = await _screen_added(session, approval, added)
    return {"changes": changes, "document": "VERIFIED", "screened": screened}


async def _screen_added(
    session: AsyncSession, approval: ApprovalItem, owners: list[BeneficialOwner]
) -> list[dict[str, Any]]:
    """Screen each owner the register update added (a deterministic, audited check)."""
    from app.core.config import get_settings  # local: settings stay out of import time
    from app.services import screening

    out = []
    for owner in owners:
        results = await screening.screen_owner(
            session,
            owner,
            actor_user_id=approval.reviewer_id,
            threshold=get_settings().screening_match_score,
            reason="owner added by a KYB record update",
        )
        out.append(
            {
                "owner_id": str(owner.id),
                "possible_matches": sum(
                    r.status == ScreeningResultStatus.POSSIBLE_MATCH for r in results
                ),
                "pep_status": owner.pep_status.value,
                "sanctions_status": owner.sanctions_status.value,
            }
        )
    return out


async def screening_gate(session: AsyncSession, company_id: uuid.UUID) -> list[str]:
    """The screening gate on credit (no names): an owner at or above the UBO threshold whose
    sanctions or PEP screening is PENDING or HIT."""
    from app.core.config import get_settings  # local: settings stay out of import time
    from app.services import screening

    return await screening.company_gate(
        session, company_id, get_settings().ubo_threshold_pct, show_names=False
    )


class ClearKybFlagPayload(BaseModel):
    company_id: uuid.UUID
    target_status: KybStatus = Field(
        description="VERIFIED if both key documents in force are clear of the expiry window, "
        "else PENDING_RENEWAL; worked out again when applied"
    )
    flag_approval_id: uuid.UUID | None = Field(
        default=None, description="The approved FLAG_KYB item that set the flag, if on record"
    )
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=20)
    note: str = Field(min_length=10, max_length=2000, description="The requester's own words")
    rationale: str = Field(min_length=1, max_length=2000)

    @field_validator("target_status")
    @classmethod
    def _not_flagged(cls, status: KybStatus) -> KybStatus:
        if status == KybStatus.FLAGGED:
            raise ValueError("clearing a flag can't leave the account flagged")
        return status


async def clear_target(session: AsyncSession, company_id: uuid.UUID) -> KybStatus:
    """Where clearing the flag takes the account: VERIFIED when neither the licence nor the CR
    certificate in force is within the expiry alert's window, PENDING_RENEWAL otherwise."""
    from app.core.config import get_settings  # local: settings stay out of import time

    docs = await session.scalars(
        select(Document).where(
            Document.company_id == company_id, Document.doc_type.in_(EXPIRING_DOCS)
        )
    )
    today = datetime.now(UTC).date()
    if renewal_complete(docs, today, get_settings().ews_doc_expiry_days):
        return KybStatus.VERIFIED
    return KybStatus.PENDING_RENEWAL


async def _apply_clear_kyb_flag(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    from app.services import audit, screening  # local: keep this module light
    from app.services.preconditions import (  # local: avoids a cycle
        flag_moved,
        last_flag_approval,
        reflagged_message,
    )

    p = ClearKybFlagPayload.model_validate(payload.model_dump())
    company = await locks.lock_company(session, p.company_id)
    assert company is not None
    if company.kyb_status != KybStatus.FLAGGED:
        # Cleared some other way while the proposal waited; nothing to do.
        return {"skipped": f"The account is {company.kyb_status.value} now"}
    if await screening.has_confirmed_hit(session, company.id):
        # A match confirmed while this waited (or after the approve check): the flag stays.
        return {"skipped": CONFIRMED_HIT_SKIP}
    last = await last_flag_approval(session, company.id)
    if last is not None and flag_moved(p.flag_approval_id, last):
        # Flagged again for a new reason the clearance's reviewer never saw: the flag stays.
        return {"skipped": reflagged_message(last)}
    # Documents may have changed while it waited, so the target is worked out again.
    target = await clear_target(session, company.id)
    company.kyb_status = target
    await audit.record(
        session,
        action="company.kyb_status",
        entity_type="company",
        entity_id=company.id,
        payload={
            "from": KybStatus.FLAGGED.value,
            "to": target.value,
            "proposed_target": p.target_status.value,
            "via": "flag cleared",
            "approval_item_id": str(approval.id),
        },
        actor_user_id=approval.reviewer_id,
    )
    return {"kyb_status": target.value, "proposed_status": p.target_status.value}


class ResolveScreeningHitPayload(BaseModel):
    company_id: uuid.UUID
    owner_id: uuid.UUID
    result_id: uuid.UUID
    list_type: ScreeningList
    entry_id: str = Field(max_length=50)
    entry_name: str = Field(max_length=255)
    score: str = Field(max_length=10, description="Name score 0 to 100, from deterministic code")
    matched_fields: dict[str, Any] = Field(default_factory=dict)
    decision: Literal["TRUE_MATCH", "FALSE_POSITIVE"] = Field(
        description="The requester's decision; a reviewer who disagrees rejects"
    )
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=20)
    note: str = Field(min_length=10, max_length=2000, description="The requester's own words")
    rationale: str = Field(min_length=1, max_length=2000)


async def _apply_resolve_screening_hit(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    from app.services import audit, screening  # local: keep this module light

    p = ResolveScreeningHitPayload.model_validate(payload.model_dump())
    # The company lock comes first, as in a screening run, so the two take turns in one order;
    # the result is then read again under its own lock.
    company = await locks.lock_company(session, p.company_id)
    if company is None:
        return {"skipped": "The screening result no longer exists"}
    result = await session.get(
        ScreeningResult, p.result_id, with_for_update=True, populate_existing=True
    )
    if result is None or result.company_id != company.id:
        return {"skipped": "The screening result no longer exists"}
    if result.status != ScreeningResultStatus.POSSIBLE_MATCH:
        return {"skipped": f"The match is {result.status.value} already"}
    owner = await session.get(BeneficialOwner, result.owner_id)
    assert owner is not None
    confirmed = p.decision == "TRUE_MATCH"
    result.status = (
        ScreeningResultStatus.CONFIRMED_HIT if confirmed else ScreeningResultStatus.FALSE_POSITIVE
    )
    result.resolved_by_id = approval.reviewer_id
    result.resolved_at = datetime.now(UTC)
    result.approval_item_id = approval.id
    await session.flush()
    statuses = await screening.refresh_owner(session, owner)
    await audit.record(
        session,
        action="screening.resolved",
        entity_type="screening_result",
        entity_id=result.id,
        payload={
            "company_id": str(company.id),
            "owner_id": str(owner.id),
            "list_type": result.list_type.value,
            "entry_id": result.entry_id,
            "status": result.status.value,
            "approval_item_id": str(approval.id),
            **statuses,
        },
        actor_user_id=approval.reviewer_id,
    )
    out: dict[str, Any] = {"status": result.status.value, **statuses}
    if confirmed:
        if company.kyb_status != KybStatus.FLAGGED:
            before = company.kyb_status
            company.kyb_status = KybStatus.FLAGGED
            await audit.record(
                session,
                action="company.kyb_status",
                entity_type="company",
                entity_id=company.id,
                payload={
                    "from": before.value,
                    "to": KybStatus.FLAGGED.value,
                    "via": "screening hit confirmed",
                    "approval_item_id": str(approval.id),
                },
                actor_user_id=approval.reviewer_id,
            )
        name = company.trading_name or company.legal_name
        out["kyb_status"] = KybStatus.FLAGGED.value
        out["task_id"] = str(
            await _task(
                session,
                approval,
                "screening-followup",
                company_id=company.id,
                assignee_id=approval.reviewer_id,
                title=f"Screening follow-up for {name}: record the next steps",
                due_in=2,
            )
        )
    return out


class CovenantTestFacts(BaseModel):
    """The breached test, as recorded (deterministic, locked)."""

    test_date: date
    metric: str = Field(max_length=32)
    operator: str = Field(max_length=2)
    threshold: str = Field(max_length=20)
    value: str | None = Field(default=None, max_length=20)


class CovenantWaiverPayload(BaseModel):
    company_id: uuid.UUID
    facility_id: uuid.UUID
    covenant_test_id: uuid.UUID
    covenant_key: str = Field(max_length=64)
    test: CovenantTestFacts
    valid_until: date = Field(
        description="Last day the waiver covers; a reviewer may only bring it forward"
    )
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=20)
    note: str = Field(min_length=10, max_length=2000, description="The requester's own words")
    rationale: str = Field(min_length=1, max_length=2000)


async def _apply_covenant_waiver(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    """Record the waiver, mark the covenant's breached tests in its window WAIVED, and resolve the
    open COVENANT_BREACH alerts citing them (a resolved alert is never escalated again)."""
    from app.services import audit, covenants  # local: keep this module light

    p = CovenantWaiverPayload.model_validate(payload.model_dump())
    # First, before any row lock: a portfolio scan writing its results waits for this waiver, or
    # this waits for the scan, so the scan never writes the waived tests back to BREACHED.
    await covenants.lock_scan(session)
    facility = await session.get(Facility, p.facility_id, with_for_update=True)
    test = await session.get(CovenantTest, p.covenant_test_id, with_for_update=True)
    if facility is None or test is None:
        return {"skipped": "The facility or its covenant test no longer exists"}
    today = datetime.now(UTC).date()
    if test.status != CovenantTestStatus.BREACHED:
        return {"skipped": f"The test is {test.status.value} now"}
    if (why := covenants.not_in_force_reason(facility, p.covenant_key, test.test_date)) is not None:
        return {"skipped": why}
    # A test recorded after the request was shown would be waived too, unseen by the reviewer.
    if (
        why := covenants.superseded_reason(await covenants.later_testable_test(session, test))
    ) is not None:
        return {"skipped": why}
    if p.valid_until <= today:
        return {"skipped": f"The waiver would have ended on {p.valid_until.isoformat()}"}
    waivers = await covenants.waivers_for(session, [facility.id])
    if (active := covenants.active_waiver(waivers, facility.id, p.covenant_key, today)) is not None:
        return {"skipped": f"A waiver is in force until {active.valid_until.isoformat()}"}
    waiver_id = derived_id(approval, "waiver")
    await session.merge(
        CovenantWaiver(
            id=waiver_id,
            facility_id=facility.id,
            covenant_key=p.covenant_key,
            valid_from=test.test_date,
            valid_until=p.valid_until,
            approval_item_id=approval.id,
            approved_by_id=approval.reviewer_id,
            note=p.note,
        )
    )
    await session.flush()
    now = datetime.now(UTC)
    covered = list(
        await session.scalars(
            select(CovenantTest).where(
                CovenantTest.facility_id == facility.id,
                CovenantTest.covenant_key == p.covenant_key,
                CovenantTest.status == CovenantTestStatus.BREACHED,
                CovenantTest.test_date >= test.test_date,
                CovenantTest.test_date <= p.valid_until,
            )
        )
    )
    for t in covered:
        t.status = CovenantTestStatus.WAIVED
        t.waiver_id = waiver_id
        t.tested_at = now
    covered_ids = {str(t.id) for t in covered}
    # The waived test is the covenant's latest testable test (`superseded_reason`), so an alert
    # still open on an earlier test of the same covenant cites a breach that no longer counts
    # either: no scan refreshes it (findings cite the latest test only), so it closes here too.
    earlier_ids = {
        str(i)
        for i in await session.scalars(
            select(CovenantTest.id).where(
                CovenantTest.facility_id == facility.id,
                CovenantTest.covenant_key == p.covenant_key,
                CovenantTest.test_date < test.test_date,
            )
        )
    }
    note = f"Waived until {p.valid_until.isoformat()} under approval {approval.id}"
    earlier_note = (
        f"Superseded: the covenant's latest test ({test.test_date.isoformat()}) is waived until "
        f"{p.valid_until.isoformat()} under approval {approval.id}"
    )
    resolved = []
    for sig in await session.scalars(
        select(EarlyWarningSignal).where(
            EarlyWarningSignal.company_id == facility.company_id,
            EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
            EarlyWarningSignal.status != EwsStatus.RESOLVED,
        )
    ):
        cited = set((sig.metrics or {}).get("source_record_ids", []))
        if covered_ids & cited or earlier_ids & cited:
            sig_note = note if covered_ids & cited else earlier_note
            before = sig.status
            sig.status = EwsStatus.RESOLVED
            sig.resolution_note = sig_note
            sig.resolved_by_id = approval.reviewer_id
            sig.resolved_at = now
            resolved.append(str(sig.id))
            await audit.record(
                session,
                action="ews.resolved",
                entity_type="early_warning_signal",
                entity_id=sig.id,
                payload={
                    "from": before.value,
                    "to": EwsStatus.RESOLVED.value,
                    "note": sig_note,
                    "via": "covenant waiver",
                    "approval_item_id": str(approval.id),
                },
                actor_user_id=approval.reviewer_id,
            )
    await audit.record(
        session,
        action="covenant.waived",
        entity_type="facility",
        entity_id=facility.id,
        payload={
            "company_id": str(facility.company_id),
            "waiver_id": str(waiver_id),
            "covenant_key": p.covenant_key,
            "valid_from": test.test_date.isoformat(),
            "valid_until": p.valid_until.isoformat(),
            "tests_waived": sorted(covered_ids),
            "signals_resolved": resolved,
            "approval_item_id": str(approval.id),
        },
        actor_user_id=approval.reviewer_id,
    )
    return {
        "waiver_id": str(waiver_id),
        "valid_until": p.valid_until.isoformat(),
        "tests_waived": len(covered),
        "signals_resolved": resolved,
    }


class PlaceOnWatchlistPayload(BaseModel):
    company_id: uuid.UUID
    from_level: WatchStatus = Field(description="The account's level when this was proposed")
    level_change_seq: int | None = Field(
        default=None,
        description="The account's latest watchlist level change when proposed (audit seq)",
    )
    level: WatchStatus = Field(description="WATCH or REMEDIAL; the reviewer may change it")
    reason_ids: list[uuid.UUID] = Field(
        default_factory=list,
        max_length=200,
        description="The open alerts and breached covenant tests behind it (deterministic)",
    )
    action_plan: str = Field(min_length=3, max_length=2000)
    review_date: date = Field(description="Next review of the entry; the review task is due then")
    scan: bool = Field(default=False, description="Proposed by the portfolio scan's fixed rule")
    premise_review_date: date | None = Field(
        default=None,
        description="A scan entry's premise: the account's review date when it was proposed",
    )
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=20)
    note: str = Field(min_length=10, max_length=2000, description="The requester's own words")
    rationale: str = Field(min_length=1, max_length=2000)

    @field_validator("level")
    @classmethod
    def _listed(cls, level: WatchStatus) -> WatchStatus:
        if level == WatchStatus.STANDARD:
            raise ValueError("use REMOVE_FROM_WATCHLIST to take an account off the list")
        return level


async def _apply_place_on_watchlist(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    """Set the account's watch level, plan and review date, close the account's open review task
    and open the RM's review task due on the review date."""
    from app.services import audit  # local: keep this module light
    from app.services.watchlist import (
        close_review_tasks,
        last_level_change,
        level_changed_since,
        level_moved,
        open_review_task,
        review_date_passed,
        review_date_too_far,
        scan_entry_stale,
    )

    p = PlaceOnWatchlistPayload.model_validate(payload.model_dump())
    company = await locks.lock_company(session, p.company_id)
    assert company is not None
    if company.watch_status == p.level:
        return {"skipped": f"The account is on {p.level.value} already"}
    # Checked at approve time too; these catch a race (another level approved meanwhile).
    moved = level_moved(company.watch_status, p.from_level) or level_changed_since(
        payload.model_dump(exclude_unset=True), await last_level_change(session, company.id)
    )
    if moved:
        return {"skipped": moved}
    today = datetime.now(UTC).date()
    passed = review_date_passed(p.review_date, today) or review_date_too_far(p.review_date, today)
    if passed:
        return {"skipped": passed}
    # The proposed payload: its locked premise fields equal the effective payload's, and its
    # level is the scan's own, which the rule check compares with the level applied here.
    stale = await scan_entry_stale(
        session, company, approval.proposed_payload, today, p.level.value
    )
    if stale:
        return {"skipped": stale}
    before = company.watch_status
    company.watch_status = p.level
    if before == WatchStatus.STANDARD or company.watch_since is None:
        company.watch_since = today
    company.watch_review_date = p.review_date
    company.watch_plan = p.action_plan
    # One review task at a time: the previous level's (or an earlier date's) closes first.
    closed = await close_review_tasks(session, company.id)
    task_id = await open_review_task(session, company, derived_id(approval, "task"))
    await audit.record(
        session,
        action="company.watch_status",
        entity_type="company",
        entity_id=company.id,
        payload={
            "from": before.value,
            "to": p.level.value,
            "review_date": p.review_date.isoformat(),
            "action_plan": p.action_plan,
            "reason_ids": [str(i) for i in p.reason_ids],
            "task_id": str(task_id),
            "closed_task_ids": [str(i) for i in closed if i != task_id],
            "approval_item_id": str(approval.id),
        },
        actor_user_id=approval.reviewer_id,
    )
    return {"watch_status": p.level.value, "from": before.value, "task_id": str(task_id)}


class RemoveFromWatchlistPayload(BaseModel):
    company_id: uuid.UUID
    from_level: WatchStatus = Field(description="The account's level when this was proposed")
    level_change_seq: int | None = Field(
        default=None,
        description="The account's latest watchlist level change when proposed (audit seq)",
    )
    open_items: list[EvidenceItem] = Field(
        default_factory=list,
        max_length=20,
        description="Alerts still open below high severity, for the reviewer to weigh",
    )
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=20)
    note: str = Field(min_length=10, max_length=2000, description="The requester's own words")
    rationale: str = Field(min_length=1, max_length=2000)


async def _apply_remove_from_watchlist(
    session: AsyncSession, approval: ApprovalItem, payload: BaseModel
) -> dict[str, Any]:
    from app.services import audit, watchlist  # local: keep this module light

    p = RemoveFromWatchlistPayload.model_validate(payload.model_dump())
    company = await locks.lock_company(session, p.company_id)
    assert company is not None
    if company.watch_status == WatchStatus.STANDARD:
        return {"skipped": "The account is off the watchlist already"}
    last_change = await watchlist.last_level_change(session, company.id)
    moved = watchlist.level_moved(company.watch_status, p.from_level) or (
        watchlist.level_changed_since(payload.model_dump(exclude_unset=True), last_change)
    )
    if moved:
        return {"skipped": moved}
    blockers = await watchlist.exit_blockers(session, company)
    if blockers:
        return {"skipped": blockers[0]}
    before = company.watch_status
    company.watch_status = WatchStatus.STANDARD
    company.watch_since = None
    company.watch_review_date = None
    company.watch_plan = None
    # Off the list: the RM's review task has nothing left to review.
    closed = await watchlist.close_review_tasks(session, company.id)
    await audit.record(
        session,
        action="company.watch_status",
        entity_type="company",
        entity_id=company.id,
        payload={
            "from": before.value,
            "to": WatchStatus.STANDARD.value,
            "closed_task_ids": [str(i) for i in closed],
            "approval_item_id": str(approval.id),
        },
        actor_user_id=approval.reviewer_id,
    )
    return {"watch_status": WatchStatus.STANDARD.value, "from": before.value}


Applier = Callable[[AsyncSession, ApprovalItem, BaseModel], Awaitable[dict[str, Any]]]

ACTIONS: dict[ActionType, tuple[type[BaseModel], Applier]] = {
    ActionType.CREATE_TASK: (CreateTaskPayload, _apply_create_task),
    ActionType.SEND_EMAIL: (SendEmailPayload, _apply_send_email),
    ActionType.ESCALATE_EWS: (EscalateEwsPayload, _apply_escalate_ews),
    ActionType.SUBMIT_CAM: (SubmitCamPayload, _apply_submit_cam),
    ActionType.FLAG_KYB: (FlagKybPayload, _apply_flag_kyb),
    ActionType.UPDATE_KYB_RECORD: (UpdateKybRecordPayload, _apply_update_kyb_record),
    ActionType.CLEAR_KYB_FLAG: (ClearKybFlagPayload, _apply_clear_kyb_flag),
    ActionType.RESOLVE_SCREENING_HIT: (ResolveScreeningHitPayload, _apply_resolve_screening_hit),
    ActionType.REQUEST_COVENANT_WAIVER: (CovenantWaiverPayload, _apply_covenant_waiver),
    ActionType.PLACE_ON_WATCHLIST: (PlaceOnWatchlistPayload, _apply_place_on_watchlist),
    ActionType.REMOVE_FROM_WATCHLIST: (RemoveFromWatchlistPayload, _apply_remove_from_watchlist),
}

# Fields a reviewer may not change when editing: the evidence and the target stay as proposed.
LOCKED_FIELDS: dict[ActionType, tuple[str, ...]] = {
    ActionType.CREATE_TASK: ("company_id", "kind", "facility_id", "due_on", "evidence", "note"),
    ActionType.SEND_EMAIL: ("company_id",),
    ActionType.ESCALATE_EWS: ("company_id", "signal_ids"),
    ActionType.SUBMIT_CAM: ("company_id", "deal_id", "ratios", "assumptions", "requested_amount"),
    ActionType.FLAG_KYB: ("company_id", "document_id", "discrepancies"),
    # The register takes what the document declared (SPEC); a reviewer who disagrees rejects it.
    # An edited percentage could take an owner with an open screening match below the UBO
    # threshold and lift the credit screening gate, a figure in no document.
    ActionType.UPDATE_KYB_RECORD: ("company_id", "document_id", "owners", "discrepancies"),
    # The requester's words stay theirs; the reviewer may only reword the drafted rationale.
    ActionType.CLEAR_KYB_FLAG: (
        "company_id",
        "target_status",
        "flag_approval_id",
        "evidence",
        "note",
    ),
    # The decision is the requester's; a reviewer who disagrees rejects it.
    ActionType.RESOLVE_SCREENING_HIT: (
        "company_id",
        "owner_id",
        "result_id",
        "list_type",
        "entry_id",
        "entry_name",
        "score",
        "matched_fields",
        "decision",
        "evidence",
        "note",
    ),
    # The reviewer may shorten the waiver (`edit_error`) and reword the rationale, nothing else.
    ActionType.REQUEST_COVENANT_WAIVER: (
        "company_id",
        "facility_id",
        "covenant_test_id",
        "covenant_key",
        "test",
        "evidence",
        "note",
    ),
    # The reviewer may change the level, the plan and the review date (`edit_error`: after today,
    # at most a year ahead).
    ActionType.PLACE_ON_WATCHLIST: (
        "company_id",
        "from_level",
        "level_change_seq",
        "reason_ids",
        "evidence",
        "note",
        "scan",
        "premise_review_date",
    ),
    ActionType.REMOVE_FROM_WATCHLIST: (
        "company_id",
        "from_level",
        "level_change_seq",
        "open_items",
        "evidence",
        "note",
    ),
}


def payload_schema(action: ActionType) -> type[BaseModel]:
    if action not in ACTIONS:
        raise NotImplementedError(f"{action.value} has no applier yet")
    return ACTIONS[action][0]


async def edit_error(
    session: AsyncSession, action: ActionType, proposed: dict[str, Any], edited: dict[str, Any]
) -> str | None:
    """Why a reviewer's edited payload can't be used, or None if it can. Locked fields stay as
    proposed; a task may go to any active user who can see the account (`can_hold`)."""
    for locked in LOCKED_FIELDS[action]:
        if edited.get(locked) != proposed.get(locked):
            what = "the account" if locked == "company_id" else locked.replace("_", " ")
            return f"You can't change {what}"
    if action == ActionType.REQUEST_COVENANT_WAIVER:
        try:
            asked = date.fromisoformat(str(proposed.get("valid_until")))
            until = date.fromisoformat(str(edited.get("valid_until")))
        except ValueError:
            return "Give the waiver's end date"
        if until > asked:
            return f"You can shorten the waiver but not extend it past {asked.isoformat()}"
        if until <= datetime.now(UTC).date():
            return "The waiver must end after today"
    if action == ActionType.PLACE_ON_WATCHLIST:
        if str(edited.get("level")) == str(proposed.get("from_level")):
            return "The account is at that level already"
        try:
            review = date.fromisoformat(str(edited.get("review_date")))
        except ValueError:
            return "Give the next review date"
        today = datetime.now(UTC).date()
        if review <= today:
            return "The next review must be after today"
        from app.services.watchlist import review_date_too_far  # local: keep this module light

        too_far = review_date_too_far(review, today)
        if too_far:
            return too_far
    assignee = edited.get("assignee_id")
    if action == ActionType.CREATE_TASK and assignee and assignee != proposed.get("assignee_id"):
        company = await session.get(Company, uuid.UUID(edited["company_id"]))
        holder = await session.get(User, uuid.UUID(assignee))
        if company is None or not can_hold(holder, company):
            return "No such assignee"
    return None
