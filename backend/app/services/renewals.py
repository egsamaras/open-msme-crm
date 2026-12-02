"""Reviews and renewals due (SPEC 5): the routine credit cycle. Nothing renews by itself.

`reviews_due` (pure, deterministic) lists:
- facilities maturing within `RENEWAL_WINDOW_DAYS` (overdue included);
- accounts whose annual credit review (`companies.next_credit_review`) falls within
  `CREDIT_REVIEW_WINDOW_DAYS` (overdue included).

What people do with an item, each audited:
- ask for a preparation task (CREATE_TASK through the `proposal` graph, once ever per item; the
  account's RM may approve it, as with other tasks); the renewals job asks for every item not yet
  asked for (`app/jobs/renewals.py`);
- start a renewal deal (the account's RM or an admin): a Deal in QUALIFICATION that goes through
  the usual credit memo, decision and booking; booking it updates the facility in place
  (`services.credit.book`);
- record the annual review done (a credit officer or admin), which moves the next review on by
  `CREDIT_REVIEW_INTERVAL_MONTHS`.
"""

import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.core.config import Settings, get_settings
from app.models import AgentRun, ApprovalItem, Company, Deal, Facility, Task, User
from app.models.enums import (
    PRODUCT_LABEL,
    ActionType,
    AgentRunStatus,
    ApprovalStatus,
    DealStage,
    Role,
    TaskSource,
    TaskStatus,
)
from app.schemas.crm import ReviewDueOut
from app.services import audit
from app.services import financial_math as fm

Kind = Literal["MATURITY", "ANNUAL_REVIEW"]
MATURITY: Kind = "MATURITY"
ANNUAL_REVIEW: Kind = "ANNUAL_REVIEW"
SUBJECT_PREFIX: dict[str, str] = {MATURITY: "renewal", ANNUAL_REVIEW: "review"}

# A preparation task falls due this many days before the maturity or review date (not before
# today).
TASK_LEAD_DAYS = 14
JOB_NOTE = "Raised by the renewals job."
CLOSED_STAGES = (DealStage.DISBURSED, DealStage.LOST)
# Deal probability for QUALIFICATION, as in the deal routes.
QUALIFICATION_PROBABILITY = 25

ProposalState = Literal["NOT_PROPOSED", "WAITING", "PROPOSED"]

# Ids per IN list: asyncpg refuses a query with more than 32767 arguments, and the due list and
# the renewals job pass every account (and its facilities) a user can see.
IN_BATCH = 5000


def batches(values: Iterable[Any], size: int | None = None) -> Iterator[list[Any]]:
    """`values` in lists of at most `size` (default `IN_BATCH`), for IN lists under the driver's
    argument limit."""
    size = size or IN_BATCH
    chunk: list[Any] = []
    for v in values:
        chunk.append(v)
        if len(chunk) == size:
            yield chunk
            chunk = []
    if chunk:
        yield chunk


@dataclass(frozen=True)
class DueItem:
    kind: Kind
    company_id: uuid.UUID
    company_name: str
    rm_id: uuid.UUID | None
    currency: str
    due_date: date
    days_left: int  # negative when overdue
    facility_id: uuid.UUID | None = None
    product: Any = None
    sanctioned_limit: Decimal | None = None
    open_renewal_deal_id: uuid.UUID | None = None

    @property
    def target_id(self) -> uuid.UUID:
        return self.facility_id if self.facility_id is not None else self.company_id

    @property
    def subject_key(self) -> str:
        return subject_key(self.kind, self.target_id, self.due_date)


def subject_key(kind: str, target_id: uuid.UUID | str, due: date) -> str:
    """`renewal:{facility_id}:{maturity}` or `review:{company_id}:{next_credit_review}`."""
    return f"{SUBJECT_PREFIX[kind]}:{target_id}:{due:%Y-%m-%d}"


def name_of(company: Any) -> str:
    return str(company.trading_name or company.legal_name)


def product_label(product: Any) -> str:
    label = PRODUCT_LABEL[product]
    return label[:1].upper() + label[1:]


def task_title(item: DueItem) -> str:
    if item.kind == MATURITY:
        return (
            f"Prepare renewal pack: {product_label(item.product)} for {item.company_name}, "
            f"matures {item.due_date.isoformat()}"
        )
    return f"Annual credit review: {item.company_name}, due {item.due_date.isoformat()}"


def task_due(item: DueItem, today: date) -> date:
    return max(item.due_date - timedelta(days=TASK_LEAD_DAYS), today)


def when_text(due: date, today: date) -> str:
    days = (due - today).days
    if days < 0:
        return f"{due.isoformat()}, overdue by {-days} day{'s' if days != -1 else ''}"
    if days == 0:
        return f"{due.isoformat()}, today"
    return f"{due.isoformat()}, in {days} day{'s' if days != 1 else ''}"


def reviews_due(
    companies: Iterable[Any],
    facilities: Iterable[Any],
    open_renewal_deals: Mapping[uuid.UUID, uuid.UUID],
    today: date,
    s: Settings,
) -> list[DueItem]:
    """Facilities maturing within the renewal window and accounts whose annual review falls in the
    review window, overdue included (pure). `open_renewal_deals` maps a facility id to its open
    renewal deal. Soonest first."""
    by_id = {c.id: c for c in companies}
    out: list[DueItem] = []
    renewal_by = today + timedelta(days=s.renewal_window_days)
    for f in facilities:
        company = by_id.get(f.company_id)
        if company is None or f.maturity_date is None or f.maturity_date > renewal_by:
            continue
        out.append(
            DueItem(
                kind=MATURITY,
                company_id=company.id,
                company_name=name_of(company),
                rm_id=company.rm_id,
                currency=company.currency,
                due_date=f.maturity_date,
                days_left=(f.maturity_date - today).days,
                facility_id=f.id,
                product=f.product,
                sanctioned_limit=f.sanctioned_limit,
                open_renewal_deal_id=open_renewal_deals.get(f.id),
            )
        )
    review_by = today + timedelta(days=s.credit_review_window_days)
    for c in by_id.values():
        due = c.next_credit_review
        if due is None or due > review_by:
            continue
        out.append(
            DueItem(
                kind=ANNUAL_REVIEW,
                company_id=c.id,
                company_name=name_of(c),
                rm_id=c.rm_id,
                currency=c.currency,
                due_date=due,
                days_left=(due - today).days,
            )
        )
    out.sort(key=lambda i: (i.due_date, i.kind, i.company_name, str(i.target_id)))
    return out


def no_longer_due(
    kind: str, due_on: date | None, facility: Any | None, company: Any | None
) -> str | None:
    """Why a renewal or annual-review task asked for against `due_on` is obsolete now, or None
    while it is still current: the facility was renewed (its maturity moved) or is gone, or the
    annual review was recorded (the next review moved). A task for the new date has its own
    subject and is asked for separately. Pure."""
    if due_on is None:
        return None
    if kind == MATURITY:
        if facility is None:
            return "The facility no longer exists"
        if facility.maturity_date != due_on:
            moved = facility.maturity_date.isoformat() if facility.maturity_date else "none"
            return (
                f"The facility no longer matures on {due_on.isoformat()} (it was renewed; "
                f"maturity now {moved})"
            )
        return None
    if company is None:
        return "The account no longer exists"
    if company.next_credit_review != due_on:
        moved = company.next_credit_review.isoformat() if company.next_credit_review else "none"
        return (
            f"The annual review is no longer due on {due_on.isoformat()} (it was recorded; next "
            f"review {moved})"
        )
    return None


def may_start_deal(user: User, company: Any) -> bool:
    """The account's RM or an admin opens a renewal deal (deals belong to RMs)."""
    return user.role == Role.ADMIN or (user.role == Role.RM and company.rm_id == user.id)


def may_record_review(user: User) -> bool:
    return user.role in (Role.CREDIT_OFFICER, Role.ADMIN)


def may_ask_task(user: User, company: Any) -> bool:
    """CREATE_TASK proposer roles: the account's RM, a credit officer or an admin."""
    if user.role in (Role.CREDIT_OFFICER, Role.ADMIN):
        return True
    return user.role == Role.RM and company.rm_id == user.id


# ---------- database reads ----------


async def open_renewal_deals(
    session: AsyncSession, facility_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID]:
    out: dict[uuid.UUID, uuid.UUID] = {}
    for ids in batches(facility_ids):
        rows = await session.execute(
            select(Deal.renews_facility_id, Deal.id).where(
                Deal.renews_facility_id.in_(ids), Deal.stage.not_in(CLOSED_STAGES)
            )
        )
        out.update({fid: did for fid, did in rows.all() if fid is not None})
    return out


async def due_items(
    session: AsyncSession, companies: list[Company], today: date, s: Settings | None = None
) -> list[DueItem]:
    s = s or get_settings()
    # Only facilities maturing within the window can be due; the rest stay in the database.
    renewal_by = today + timedelta(days=s.renewal_window_days)
    facilities: list[Facility] = []
    for ids in batches(c.id for c in companies):
        facilities += await session.scalars(
            select(Facility).where(
                Facility.company_id.in_(ids),
                Facility.maturity_date.is_not(None),
                Facility.maturity_date <= renewal_by,
            )
        )
    deals = await open_renewal_deals(session, (f.id for f in facilities))
    return reviews_due(companies, facilities, deals, today, s)


@dataclass(frozen=True)
class ProposalInfo:
    state: ProposalState
    proposed_on: date | None = None
    approval_id: uuid.UUID | None = None


async def proposal_info(session: AsyncSession, keys: Iterable[str]) -> dict[str, ProposalInfo]:
    """Per subject key, whether a task was asked for: a live run is WAITING (with its pending
    approval, once drafted), any other run that did not fail is PROPOSED."""
    found: list[Any] = []
    for wanted in batches(keys):
        rows = await session.execute(
            select(AgentRun.subject_key, AgentRun.status, AgentRun.created_at, ApprovalItem.id)
            .outerjoin(
                ApprovalItem,
                (ApprovalItem.agent_run_id == AgentRun.id)
                & (ApprovalItem.status == ApprovalStatus.PENDING),
            )
            .where(
                AgentRun.agent_name == "proposal",
                AgentRun.subject_key.in_(wanted),
                AgentRun.status != AgentRunStatus.FAILED,
                runtime.not_orphaned(),
            )
        )
        found += rows.all()
    found.sort(key=lambda row: row[2])  # oldest first, across batches
    out: dict[str, ProposalInfo] = {}
    for key, run_status, created, approval_id in found:
        if key is None:
            continue
        if run_status in (AgentRunStatus.RUNNING, AgentRunStatus.AWAITING_APPROVAL):
            out[key] = ProposalInfo("WAITING", created.date(), approval_id)
        elif key not in out:
            out[key] = ProposalInfo("PROPOSED", created.date())
    return out


async def due_out(
    session: AsyncSession, user: User, companies: list[Company], today: date
) -> list[ReviewDueOut]:
    """The due list as the API shows it to `user` (who may see every company given)."""
    items = await due_items(session, companies, today)
    info = await proposal_info(session, (i.subject_key for i in items))
    by_id = {c.id: c for c in companies}
    out = []
    for i in items:
        company = by_id[i.company_id]
        asked = info.get(i.subject_key, ProposalInfo("NOT_PROPOSED"))
        out.append(
            ReviewDueOut(
                kind=i.kind,
                company_id=i.company_id,
                company_name=i.company_name,
                currency=i.currency,
                facility_id=i.facility_id,
                product=i.product,
                sanctioned_limit=i.sanctioned_limit,
                due_date=i.due_date,
                days_left=i.days_left,
                subject_key=i.subject_key,
                proposal_state=asked.state,
                proposed_on=asked.proposed_on,
                approval_id=asked.approval_id,
                open_renewal_deal_id=i.open_renewal_deal_id,
                can_propose_task=asked.state == "NOT_PROPOSED" and may_ask_task(user, company),
                can_start_renewal_deal=i.kind == MATURITY
                and i.open_renewal_deal_id is None
                and may_start_deal(user, company),
                can_record_review=i.kind == ANNUAL_REVIEW and may_record_review(user),
            )
        )
    return out


# ---------- actions ----------


class RenewalError(Exception):
    """A renewal deal or review that can't go ahead (409); the message says why."""


async def start_renewal_deal(
    session: AsyncSession, facility: Facility, company: Company, user: User, today: date
) -> Deal:
    """Open a renewal deal in QUALIFICATION for the facility (the caller holds the facility row
    lock). Same product, the current limit as the requested amount; owned by the account's RM."""
    if not may_start_deal(user, company):
        raise PermissionError("Only the account's RM or an admin opens a renewal deal")
    open_deal = (await open_renewal_deals(session, [facility.id])).get(facility.id)
    if open_deal is not None:
        raise RenewalError("A renewal deal for this facility is already open")
    title = f"Renewal: {PRODUCT_LABEL[facility.product]} for {name_of(company)}"
    expected = (
        facility.maturity_date
        if facility.maturity_date and facility.maturity_date > today
        else None
    )
    deal = Deal(
        id=uuid.uuid4(),
        company_id=company.id,
        title=title[:255],
        product=facility.product,
        stage=DealStage.QUALIFICATION,
        requested_amount=facility.sanctioned_limit,
        probability_pct=QUALIFICATION_PROBABILITY,
        expected_close=expected,
        owner_id=company.rm_id if user.role == Role.ADMIN else user.id,
        renews_facility_id=facility.id,
    )
    session.add(deal)
    await session.flush()
    await audit.record(
        session,
        action="deal.create",
        entity_type="deal",
        entity_id=deal.id,
        payload={
            "company_id": str(company.id),
            "amount": str(facility.sanctioned_limit),
            "renews_facility_id": str(facility.id),
            "stage": DealStage.QUALIFICATION.value,
        },
        actor_user_id=user.id,
    )
    return deal


async def close_prep_tasks(
    session: AsyncSession, kind: str, target_id: uuid.UUID, due_on: date | None
) -> list[uuid.UUID]:
    """Mark DONE the OPEN preparation tasks opened for the renewal or annual review due on
    `due_on` (the tasks approved CREATE_TASK proposals with that subject opened), now that the
    renewal is booked or the review recorded (`no_longer_due`). Found through the approvals, not
    the title, which a reviewer may reword. Returns their ids, for the caller's audit event."""
    if due_on is None:
        return []
    from app.agents.actions import derived_id  # local: actions imports the services

    items = list(
        await session.scalars(
            select(ApprovalItem)
            .join(AgentRun, AgentRun.id == ApprovalItem.agent_run_id)
            .where(
                AgentRun.agent_name == "proposal",
                AgentRun.subject_key == subject_key(kind, target_id, due_on),
                ApprovalItem.action_type == ActionType.CREATE_TASK,
                ApprovalItem.status.in_(
                    [ApprovalStatus.APPROVED, ApprovalStatus.EDITED_AND_APPROVED]
                ),
            )
        )
    )
    if not items:
        return []
    tasks = list(
        await session.scalars(
            select(Task)
            .where(
                Task.id.in_([derived_id(i, "task") for i in items]),
                Task.status == TaskStatus.OPEN,
                Task.source == TaskSource.AGENT,
            )
            .order_by(Task.id)
            .with_for_update()
        )
    )
    for task in tasks:
        task.status = TaskStatus.DONE
    if tasks:
        await session.flush()
    return [t.id for t in tasks]


async def record_credit_review(
    session: AsyncSession, company: Company, user: User, note: str, today: date
) -> date:
    """A credit officer records the annual review done: the next one moves to today plus
    `CREDIT_REVIEW_INTERVAL_MONTHS`, and the open preparation task for the review just done is
    marked DONE (`close_prep_tasks`). Audited as `company.credit_review`."""
    if not may_record_review(user):
        raise PermissionError("Only a credit officer or an admin records a credit review")
    before = company.next_credit_review
    after = fm.add_months(today, get_settings().credit_review_interval_months)
    company.next_credit_review = after
    closed = (
        await close_prep_tasks(session, ANNUAL_REVIEW, company.id, before)
        if before != after
        else []
    )
    await audit.record(
        session,
        action="company.credit_review",
        entity_type="company",
        entity_id=company.id,
        payload={
            "from": before.isoformat() if before else None,
            "to": after.isoformat(),
            "note": note,
            "reviewed_on": today.isoformat(),
            "tasks_closed": [str(t) for t in closed],
        },
        actor_user_id=user.id,
    )
    return after


def today_utc() -> date:
    return datetime.now(UTC).date()
