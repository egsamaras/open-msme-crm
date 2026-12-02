"""Credit watchlist: when the scan proposes an account, and when one may come off (SPEC 4.2).

Reasons to be on the watchlist (deterministic, no model):
- a covenant's latest testable test is BREACHED and not waived (no age needed);
- an unresolved HIGH or CRITICAL early-warning alert detected at least `WATCHLIST_PERSIST_DAYS`
  ago.

`candidates` (pure) turns reasons into proposals: a STANDARD account with reasons goes to REMEDIAL
if any reason is CRITICAL, else to WATCH; a WATCH account past its review date with reasons goes
to REMEDIAL. An account and level already proposed within `WATCHLIST_REPROPOSE_DAYS` (or still
waiting) is skipped. Every change goes through an approval (PLACE_ON_WATCHLIST or
REMOVE_FROM_WATCHLIST, four-eyes, a credit officer).

An account may come off only when nothing that would put it on is still there: no unresolved HIGH
or CRITICAL alert, whatever its age, and no unwaived breached latest test (`exit_blockers`).

A credit officer records a watchlist review held (`record_review`, audited): it sets the next
review date (and may reword the plan), so a WATCH account reviewed on time is not proposed for
REMEDIAL just because its first review date passed.

The RM's review task follows the entry: one OPEN agent task titled `Watchlist review: ...`, due on
the review date. Placing (or moving the level), recording a review and removing the account each
close the open one (DONE) first; placing and recording a review then open one for the new date.
"""

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.core.config import Settings
from app.models import (
    AgentRun,
    AuditEvent,
    Company,
    CovenantTest,
    EarlyWarningSignal,
    Facility,
    Task,
    User,
)
from app.models.enums import (
    AgentRunStatus,
    CovenantTestStatus,
    EwsStatus,
    EwsTrigger,
    Severity,
    TaskSource,
    TaskStatus,
    WatchStatus,
)
from app.services import audit, covenants
from app.services.access import can_hold

SERIOUS = (Severity.HIGH, Severity.CRITICAL)
REVIEW_MAX_DAYS = 366  # the next review of a watchlist entry: after today, at most a year ahead
SUBJECT_PREFIX = "watch"  # `watch:{company_id}:{level}`; removals use `watch_exit:`
# The outcome of a proposal run whose evidence reload refused it (`proposal.gather_evidence`).
SKIPPED = "skipped"
REVIEW_TASK_PREFIX = "Watchlist review:"
_TASK_NS = uuid.UUID("5b0e7c8e-2f4a-4d0b-9a61-3c1f7e9d2a47")

LEVEL_LABEL = {
    WatchStatus.STANDARD: "Standard",
    WatchStatus.WATCH: "Watch",
    WatchStatus.REMEDIAL: "Remedial",
}

TRIGGER_LABEL = {
    EwsTrigger.CASHFLOW_DROP: "Cash-flow drop",
    EwsTrigger.UTILIZATION_SPIKE: "Utilisation near the limit",
    EwsTrigger.BOUNCED_CHEQUES: "Bounced cheques",
    EwsTrigger.DOC_EXPIRY: "Licence or CR expiry",
    EwsTrigger.COVENANT_BREACH: "Covenant breach",
    EwsTrigger.VALUATION_STALE: "Valuation out of date",
}

# The action plan the scan proposes; the reviewer may reword it.
PLAN_TEMPLATE = "Monthly call; obtain management accounts; review covenant position"
SCAN_NOTE = "Raised by the portfolio scan."


@dataclass(frozen=True)
class Reason:
    """Why an account belongs on the watchlist; `id` is the alert or covenant test."""

    company_id: uuid.UUID
    id: uuid.UUID
    kind: Literal["signal", "covenant_test"]
    severity: Severity
    label: str
    value: str
    on: date


@dataclass(frozen=True)
class Candidate:
    company_id: uuid.UUID
    from_level: WatchStatus
    level: WatchStatus
    reasons: tuple[Reason, ...]

    @property
    def subject_key(self) -> str:
        return subject_key(self.company_id, self.level)


def subject_key(company_id: uuid.UUID | str, level: WatchStatus | str) -> str:
    return f"{SUBJECT_PREFIX}:{company_id}:{WatchStatus(level).value}"


def level_moved(current: WatchStatus | None, from_level: WatchStatus) -> str | None:
    """Why a watchlist change proposed against `from_level` is stale: the account moved to
    another level while it waited (approving it would move the account from a level nobody
    proposed it from). None when the level is still the one it was proposed against."""
    if current is None:
        return "The account no longer exists"
    if current != from_level:
        return (
            f"The account moved to {LEVEL_LABEL[current]} while this waited (it was proposed "
            f"from {LEVEL_LABEL[from_level]})"
        )
    return None


LEVEL_EVENT = "company.watch_status"  # audited by the PLACE and REMOVE appliers on every move


async def last_level_change(session: AsyncSession, company_id: uuid.UUID) -> int | None:
    """The audit sequence number of the account's latest watchlist level change
    (`LEVEL_EVENT`), or None if its level never changed through the app. A watchlist proposal
    records it (`level_change_seq`) so a move that later came back is still seen."""
    return await session.scalar(
        select(AuditEvent.seq)
        .where(
            AuditEvent.action == LEVEL_EVENT,
            AuditEvent.entity_type == "company",
            AuditEvent.entity_id == str(company_id),
        )
        .order_by(AuditEvent.seq.desc())
        .limit(1)
    )


async def last_level_changes(
    session: AsyncSession, company_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """`last_level_change` for many accounts in one query; an account whose level never changed
    is left out."""
    ids = {str(c) for c in company_ids}
    if not ids:
        return {}
    rows = await session.execute(
        select(AuditEvent.entity_id, func.max(AuditEvent.seq))
        .where(
            AuditEvent.action == LEVEL_EVENT,
            AuditEvent.entity_type == "company",
            AuditEvent.entity_id.in_(ids),
        )
        .group_by(AuditEvent.entity_id)
    )
    return {uuid.UUID(str(entity)): int(seq) for entity, seq in rows.all() if entity}


LEVEL_CHANGED = (
    "The account's watchlist level changed since this was asked (it moved and came back), so "
    "what it rested on was judged again since"
)


def level_changed_since(payload: Mapping[str, Any], last: int | None) -> str | None:
    """Why a watchlist change is stale although the level matches its `from_level`: the level
    moved and came back while it waited (an A-B-A sequence; a removal approved in between judged
    the account's alerts and breaches cleared, say). It compares the level change the proposal
    recorded (`level_change_seq`) with the latest. A payload without that field (drafted before
    it existed) has no record to compare, so only `level_moved` applies to it."""
    if "level_change_seq" not in payload:
        return None
    asked = payload.get("level_change_seq")
    if (int(asked) if asked is not None else None) != last:
        return LEVEL_CHANGED
    return None


def review_date_passed(review_date: date | str | None, today: date) -> str | None:
    """Why a watchlist entry can't be approved with this next review date: it is today or
    earlier (the review task would be due already and the next scan would treat the entry as
    overdue). The date is set when the entry is proposed, so one that waited long can pass."""
    try:
        when = (
            review_date if isinstance(review_date, date) else date.fromisoformat(str(review_date))
        )
    except ValueError:
        return "Give the next review date"
    if when <= today:
        return (
            f"The proposed review date ({when.isoformat()}) has passed. Change it to a later "
            "date, or reject this."
        )
    return None


def review_date_too_far(review_date: date | str | None, today: date) -> str | None:
    """Why a watchlist entry can't be approved with this next review date: it is more than
    `REVIEW_MAX_DAYS` ahead (the same yearly bound the request route, the proposal loader and
    `record_review` keep; a later date would shield a WATCH account from escalation for years).
    None when it is within the bound or unreadable (`review_date_passed` reports that)."""
    try:
        when = (
            review_date if isinstance(review_date, date) else date.fromisoformat(str(review_date))
        )
    except ValueError:
        return None
    if when > today + timedelta(days=REVIEW_MAX_DAYS):
        return "The next review must be within a year"
    return None


def signal_reasons(signals: Iterable[Any], today: date, persist_days: int | None) -> list[Reason]:
    """Unresolved HIGH or CRITICAL alerts, detected at least `persist_days` ago (any age when
    None: what blocks a removal)."""
    out = []
    for sig in signals:
        if sig.status == EwsStatus.RESOLVED or sig.severity not in SERIOUS:
            continue
        detected = sig.detected_at.date()
        if persist_days is not None and detected > today - timedelta(days=persist_days):
            continue
        out.append(
            Reason(
                company_id=sig.company_id,
                id=sig.id,
                kind="signal",
                severity=sig.severity,
                label=f"{TRIGGER_LABEL[sig.trigger]} alert",
                value=f"{sig.severity.value.lower()}, open since {detected.isoformat()}",
                on=detected,
            )
        )
    return out


def breach_reasons(tests: Iterable[tuple[uuid.UUID, CovenantTest]]) -> list[Reason]:
    """Breached latest tests, as (company id, test) pairs from `breached_latest_tests`."""
    return [
        Reason(
            company_id=company_id,
            id=t.id,
            kind="covenant_test",
            severity=Severity.HIGH,
            label=f"Covenant test on {t.test_date.isoformat()}",
            value=covenants.describe(t),
            on=t.test_date,
        )
        for company_id, t in tests
    ]


def proposed_level(
    current: WatchStatus, review_date: date | None, reasons: list[Reason], today: date
) -> WatchStatus | None:
    """The level the scan proposes for an account, or None to leave it."""
    if not reasons:
        return None
    if current == WatchStatus.STANDARD:
        if any(r.severity == Severity.CRITICAL for r in reasons):
            return WatchStatus.REMEDIAL
        return WatchStatus.WATCH
    if current == WatchStatus.WATCH and review_date is not None and review_date < today:
        return WatchStatus.REMEDIAL
    return None


def candidates(
    companies: Iterable[Any],
    reasons: Iterable[Reason],
    recent_subjects: set[str],
    today: date,
) -> list[Candidate]:
    """Accounts the scan proposes for the watchlist (pure). `companies` need `id`,
    `watch_status` and `watch_review_date`; `recent_subjects` are the subject keys proposed within
    the re-propose window or still waiting."""
    by_company: dict[uuid.UUID, list[Reason]] = {}
    for r in reasons:
        by_company.setdefault(r.company_id, []).append(r)
    out = []
    for c in sorted(companies, key=lambda c: str(c.id)):
        found = sorted(by_company.get(c.id, []), key=lambda r: (r.kind, str(r.id)))
        level = proposed_level(WatchStatus(c.watch_status), c.watch_review_date, found, today)
        if level is None or subject_key(c.id, level) in recent_subjects:
            continue
        out.append(Candidate(c.id, WatchStatus(c.watch_status), level, tuple(found)))
    return out


# ---------- database reads ----------


async def breached_latest_tests(
    session: AsyncSession, company_id: uuid.UUID | None = None
) -> list[tuple[uuid.UUID, CovenantTest]]:
    """Per covenant still on its facility, the latest testable recorded test its current terms
    schedule (`covenants.in_force_for`), where it is BREACHED (a waived one is WAIVED). As
    (company id, test) pairs."""
    stmt = (
        select(Facility, CovenantTest)
        .join(CovenantTest, CovenantTest.facility_id == Facility.id)
        .where(CovenantTest.status != CovenantTestStatus.NOT_TESTABLE)
        .order_by(CovenantTest.test_date)
    )
    if company_id is not None:
        stmt = stmt.where(Facility.company_id == company_id)
    latest: dict[tuple[uuid.UUID, str], tuple[Facility, CovenantTest]] = {}
    for facility, test in (await session.execute(stmt)).all():
        # A test the covenant's current terms don't schedule (it left the facility, or a renewal
        # changed its frequency or re-added it) is superseded history: skip it before taking the
        # latest, so an old breach never stands in for the current terms.
        if covenants.in_force_for(facility, test.covenant_key, test.test_date):
            latest[(facility.id, test.covenant_key)] = (facility, test)
    return [
        (facility.company_id, test)
        for facility, test in latest.values()
        if test.status == CovenantTestStatus.BREACHED
    ]


async def open_serious_signals(
    session: AsyncSession, company_id: uuid.UUID | None = None
) -> list[EarlyWarningSignal]:
    stmt = select(EarlyWarningSignal).where(
        EarlyWarningSignal.status != EwsStatus.RESOLVED,
        EarlyWarningSignal.severity.in_(SERIOUS),
    )
    if company_id is not None:
        stmt = stmt.where(EarlyWarningSignal.company_id == company_id)
    return list(await session.scalars(stmt.order_by(EarlyWarningSignal.detected_at)))


async def reasons(
    session: AsyncSession, s: Settings, today: date, company_id: uuid.UUID | None = None
) -> list[Reason]:
    """Every reason to be on the watchlist now (one account, or all)."""
    signals = await open_serious_signals(session, company_id)
    tests = await breached_latest_tests(session, company_id)
    return breach_reasons(tests) + signal_reasons(signals, today, s.watchlist_persist_days)


async def recent_subjects(session: AsyncSession, s: Settings, today: date) -> set[str]:
    """Watchlist subject keys proposed (and not failed) within the re-propose window, plus any
    still running or waiting, however old. A RUNNING run untouched for `STALE_RUN_AFTER` (left by
    a stopped process) doesn't count (`runtime.not_orphaned`), nor does a run that proposed
    nothing: one whose evidence reload refused it (`proposal.gather_evidence`, say the scan's rule
    no longer picked the account once a review was recorded) ends COMPLETED with the outcome
    "skipped" and no approval item, so no reviewer ever saw it."""
    since = datetime.combine(
        today - timedelta(days=s.watchlist_repropose_days), datetime.min.time(), tzinfo=UTC
    )
    live = (AgentRunStatus.RUNNING, AgentRunStatus.AWAITING_APPROVAL)
    rows = await session.scalars(
        select(AgentRun.subject_key).where(
            AgentRun.agent_name == "proposal",
            AgentRun.subject_key.startswith(f"{SUBJECT_PREFIX}:"),
            AgentRun.status != AgentRunStatus.FAILED,
            or_(AgentRun.created_at >= since, AgentRun.status.in_(live)),
            or_(
                AgentRun.status != AgentRunStatus.COMPLETED,
                func.coalesce(AgentRun.result["outcome"].astext, "") != SKIPPED,
            ),
            # A run a stopped process left RUNNING holds nothing: `start_child` sweeps it.
            runtime.not_orphaned(),
        )
    )
    return {k for k in rows if k}


async def exit_blockers(session: AsyncSession, company: Company) -> list[str]:
    """Why the account can't come off the watchlist now; empty if it can."""
    if company.watch_status == WatchStatus.STANDARD:
        return ["The account is not on the watchlist"]
    out = []
    signals = await open_serious_signals(session, company.id)
    if signals:
        n = len(signals)
        out.append(
            f"{n} high or critical alert{'s are' if n != 1 else ' is'} still open; resolve "
            f"{'them' if n != 1 else 'it'} first"
        )
    tests = await breached_latest_tests(session, company.id)
    if tests:
        n = len(tests)
        out.append(
            f"{n} covenant{'s' if n != 1 else ''} breached {'their' if n != 1 else 'its'} latest "
            "test and no waiver covers it"
        )
    return out


async def scan_entry_stale(
    session: AsyncSession,
    company: Company,
    payload: dict[str, Any],
    today: date,
    applied_level: str | None = None,
) -> str | None:
    """Why a portfolio scan's PLACE_ON_WATCHLIST entry no longer rests on what the scan saw, or
    None (always None for a person's request: no `scan` premise). An escalation from WATCH was
    proposed because the review date passed: a watchlist review recorded since moved the date, so
    the reviewed account is not escalated (SPEC 4.2). And an entry none of whose reasons is still
    there (the breach waived, the alerts resolved) has nothing left to place the account for; an
    entry with no reasons at all never had one (the scan only proposes an account with reasons).

    A covenant reason is the id of its latest breached test, and each test date has its own row,
    so a covenant still in breach on a later test (the next quarter's figures came in) is the same
    reason: covenant reasons match by (facility, covenant), not by test row.

    The scan's rule must also still pick the level it proposed (`proposed_level`): a STANDARD
    account goes to REMEDIAL only for a CRITICAL reason, so an entry whose critical alert was
    resolved, or refreshed to HIGH, since is stale even while a HIGH reason is still open.
    `payload` is the proposed (unedited) payload; `applied_level` is the level about to be
    applied (a reviewer's edit), and the rule check covers only the scan's own level, so a
    reviewer's deliberate level edit still stands."""
    if not payload.get("scan"):
        return None
    if WatchStatus(payload["from_level"]) == WatchStatus.WATCH:
        raw = payload.get("premise_review_date")
        premise = date.fromisoformat(str(raw)) if raw else None
        if company.watch_review_date != premise:
            return "A watchlist review was recorded since this escalation was proposed"
    gone = "None of the reasons the scan found is still there (resolved or waived since)"
    asked = {str(i) for i in payload.get("reason_ids") or []}
    if not asked:
        return gone
    from app.core.config import get_settings  # local: settings are read at call time

    tests = await breached_latest_tests(session, company.id)
    signals = await open_serious_signals(session, company.id)
    current = breach_reasons(tests) + signal_reasons(
        signals, today, get_settings().watchlist_persist_days
    )
    if not await _still_there(session, asked, current, tests):
        return gone
    if not payload.get("level"):
        return None
    level = WatchStatus(payload["level"])
    if applied_level is not None and WatchStatus(applied_level) != level:
        return None  # the reviewer chose the level; the scan's rule does not bind it
    rule = proposed_level(
        WatchStatus(payload["from_level"]), company.watch_review_date, current, today
    )
    if rule is not None and rule != level:
        return f"The scan's rule now picks {LEVEL_LABEL[rule]}, not {LEVEL_LABEL[level]}"
    return None


async def _still_there(
    session: AsyncSession,
    asked: set[str],
    current: list[Reason],
    tests: list[tuple[uuid.UUID, CovenantTest]],
) -> bool:
    """Whether any reason the scan found is still a current reason (see `scan_entry_stale`)."""
    if asked & {str(r.id) for r in current}:
        return True
    asked_ids = []
    for raw_id in asked:
        try:
            asked_ids.append(uuid.UUID(raw_id))
        except ValueError:
            continue
    if asked_ids and tests:
        rows = await session.execute(
            select(CovenantTest.facility_id, CovenantTest.covenant_key).where(
                CovenantTest.id.in_(asked_ids)
            )
        )
        asked_covenants = {(facility_id, key) for facility_id, key in rows}
        if asked_covenants & {(t.facility_id, t.covenant_key) for _, t in tests}:
            return True
    return False


# ---------- the RM's review task ----------


def review_task_title(company: Company, level: WatchStatus) -> str:
    name = company.trading_name or company.legal_name
    return f"{REVIEW_TASK_PREFIX} {name} ({LEVEL_LABEL[level]})"[:255]


def review_task_id(company_id: uuid.UUID, level: WatchStatus, review_date: date) -> uuid.UUID:
    """The review task a recorded review opens: one per account, level and date, so recording
    the same date twice reopens the same task rather than adding another."""
    return uuid.uuid5(_TASK_NS, f"{company_id}:{level.value}:{review_date.isoformat()}")


async def close_review_tasks(session: AsyncSession, company_id: uuid.UUID) -> list[uuid.UUID]:
    """Mark the account's OPEN watchlist review tasks (agent tasks titled `Watchlist review:`)
    DONE; returns their ids, for the caller's audit event."""
    tasks = list(
        await session.scalars(
            select(Task)
            .where(
                Task.company_id == company_id,
                Task.status == TaskStatus.OPEN,
                Task.source == TaskSource.AGENT,
                Task.title.startswith(REVIEW_TASK_PREFIX),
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


async def open_review_task(
    session: AsyncSession, company: Company, task_id: uuid.UUID
) -> uuid.UUID:
    """Open (merge) the RM's review task for the account's current level and review date,
    assigned to the RM when they can hold the account, else unassigned."""
    assert company.watch_review_date is not None
    rm = await session.get(User, company.rm_id) if company.rm_id else None
    await session.merge(
        Task(
            id=task_id,
            company_id=company.id,
            assignee_id=rm.id if rm is not None and can_hold(rm, company) else None,
            title=review_task_title(company, company.watch_status),
            due_date=company.watch_review_date,
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )
    return task_id


class ReviewRefused(Exception):
    """A watchlist review that can't be recorded (409); the message says why."""


async def record_review(
    session: AsyncSession,
    company: Company,
    user: User,
    *,
    review_date: date,
    action_plan: str | None,
    note: str,
    today: date,
) -> None:
    """Record a watchlist review held (the caller holds the company row lock and has checked the
    role): the next review moves to `review_date` and the plan is reworded when given. The open
    review task is closed and one due on the new date opened. Audited as `company.watch_review`.
    The level does not change: that goes through an approval."""
    if company.watch_status == WatchStatus.STANDARD:
        raise ReviewRefused("The account is not on the watchlist")
    if not today < review_date <= today + timedelta(days=REVIEW_MAX_DAYS):
        raise ReviewRefused("The next review must be after today and within a year")
    before = {
        "review_date": company.watch_review_date.isoformat() if company.watch_review_date else None,
        "action_plan": company.watch_plan,
    }
    company.watch_review_date = review_date
    if action_plan:
        company.watch_plan = action_plan
    closed = await close_review_tasks(session, company.id)
    task_id = await open_review_task(
        session, company, review_task_id(company.id, company.watch_status, review_date)
    )
    await audit.record(
        session,
        action="company.watch_review",
        entity_type="company",
        entity_id=company.id,
        payload={
            "level": company.watch_status.value,
            "from": before,
            "to": {"review_date": review_date.isoformat(), "action_plan": company.watch_plan},
            "note": note,
            "reviewed_on": today.isoformat(),
            "task_id": str(task_id),
            "closed_task_ids": [str(i) for i in closed if i != task_id],
        },
        actor_user_id=user.id,
    )
