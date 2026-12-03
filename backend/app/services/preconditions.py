"""Whether an approval item may still be approved now (SPEC 4.1, rule 1).

Some proposals can go stale while they wait: a flag cleared another way leaves nothing to clear,
and a flag clearance asked for against one FLAG_KYB decision goes stale when the account was
flagged again for a new reason (or a new flag waits for a decision): the reviewer never saw that
reason in the clearance request,
a screening match resolved another way leaves nothing to decide, a covenant waiver whose test is
no longer breached (or whose end date has passed) waives nothing, and an account can't come off
the watchlist while a high alert or an unwaived covenant breach is still there. An early-warning
escalation whose alerts were all resolved since (a covenant waiver resolves the breach alerts it
covers) escalates nothing. A watchlist
change proposed against one level goes stale when the account moved to another while it waited
(two levels can wait side by side, so approving the older one must not move the account back), or
when the level moved and came back while it waited (the latest level change it recorded is no
longer the latest: a removal approved in between judged the reasons cleared), and
a watchlist entry whose next review date has passed (or is more than a year ahead) can't be
approved as drafted (the reviewer edits the date or rejects). A portfolio scan's entry goes stale
when what it rested on changed: a WATCH-to-REMEDIAL escalation once a watchlist review was recorded
since (the date it found passed has moved), and any scan entry once none of its reasons is still
there. A KYB register update can't remove an owner whose screening has a
confirmed hit or an open match (the owner's results would go with them). A renewal or
annual-review task goes stale once the facility was renewed or the review recorded (its date
moved). And credit can't
go forward while an owner's screening is open: a credit memo is not approved while an owner at or
above the UBO threshold is PENDING or HIT on either list (the screening gate).
Whatever the action, an item whose agent run is no longer waiting for it (the run failed after
proposing, or the orphan sweep ended it) can't be approved: approving resumes the run, and a run
that isn't waiting applies nothing.
`approve_blockers` says why approving would make no sense, for the cards (Approve disabled with
the reason) and for the resolve route (409). Rejecting is always allowed. Appliers check again
and skip on a race.
"""

import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    AgentRun,
    ApprovalItem,
    BeneficialOwner,
    Company,
    CovenantTest,
    Deal,
    EarlyWarningSignal,
    Facility,
    ScreeningResult,
)
from app.models.enums import (
    ActionType,
    AgentRunStatus,
    ApprovalStatus,
    CovenantTestStatus,
    EwsStatus,
    KybStatus,
    ScreeningResultStatus,
    WatchStatus,
)
from app.services import covenants, renewals, watchlist
from app.services.screening import gate_blockers


def _cited_signals(payload: Mapping[str, Any] | None) -> list[uuid.UUID] | None:
    """The signal ids an ESCALATE_EWS payload cites, or None when they can't be read (a malformed
    edit: the resolve route refuses it, 422)."""
    try:
        return [uuid.UUID(str(s)) for s in (payload or {})["signal_ids"]]
    except (KeyError, TypeError, ValueError):
        return None


def _company(item: ApprovalItem) -> uuid.UUID:
    return uuid.UUID(str(item.proposed_payload["company_id"]))


def _flag_query(
    company_ids: Iterable[uuid.UUID], statuses: Iterable[ApprovalStatus]
) -> Select[ApprovalItem]:
    return (
        select(ApprovalItem)
        .join(AgentRun, AgentRun.id == ApprovalItem.agent_run_id)
        .where(
            AgentRun.company_id.in_(list(company_ids)),
            ApprovalItem.action_type == ActionType.FLAG_KYB,
            ApprovalItem.status.in_(list(statuses)),
        )
    )


APPROVED = (ApprovalStatus.APPROVED, ApprovalStatus.EDITED_AND_APPROVED)


async def last_flag_approval(session: AsyncSession, company_id: uuid.UUID) -> ApprovalItem | None:
    """The most recently approved FLAG_KYB item on the account, if any."""
    return await session.scalar(
        _flag_query([company_id], APPROVED).order_by(ApprovalItem.resolved_at.desc()).limit(1)
    )


def flag_reason(flag: ApprovalItem) -> str:
    """A short line saying what a FLAG_KYB item flagged, for a refusal message."""
    payload = flag.edited_payload or flag.proposed_payload or {}
    reason = str(payload.get("reason") or "").strip()
    if not reason:
        details = [
            str(d.get("detail") or d.get("kind") or "")
            for d in payload.get("discrepancies") or []
            if isinstance(d, dict)
        ]
        reason = "; ".join(d for d in details if d)
    if not reason:
        return "a new KYB discrepancy"
    return reason if len(reason) <= 200 else reason[:197].rstrip() + "..."


def flag_moved(asked: Any, last: ApprovalItem | None) -> bool:
    """Whether the latest approved flag is no longer the one a clearance was asked against."""
    last_id = last.id if last is not None else None
    asked_id = uuid.UUID(str(asked)) if asked else None
    return last_id != asked_id


def reflagged_message(last: ApprovalItem) -> str:
    return (
        "The account was flagged again since this was asked (new reason: "
        f"{flag_reason(last)}), so this clearance no longer covers it. Reject this and ask again."
    )


async def approve_blockers(
    session: AsyncSession,
    items: Iterable[ApprovalItem],
    edits: Mapping[uuid.UUID, dict[str, Any]] | None = None,
) -> dict[uuid.UUID, str | None]:
    """The reason each pending item can't be approved, or None; one query per action type that
    has a precondition, however many items. `edits` holds a reviewer's edited payload about to be
    approved (the resolve route): a check on an editable field (a watchlist entry's review date)
    then leaves it to `actions.edit_error`, which checks the edited value."""
    pending = [i for i in items if i.status == ApprovalStatus.PENDING]
    out: dict[uuid.UUID, str | None] = {i.id: None for i in pending}
    edits = edits or {}
    clears = [i for i in pending if i.action_type == ActionType.CLEAR_KYB_FLAG]
    if clears:
        ids = {_company(i) for i in clears}
        rows = await session.execute(
            select(Company.id, Company.kyb_status).where(Company.id.in_(ids))
        )
        statuses = {company_id: kyb for company_id, kyb in rows.all()}
        hits = set(
            await session.scalars(
                select(ScreeningResult.company_id).where(
                    ScreeningResult.company_id.in_(ids),
                    ScreeningResult.status == ScreeningResultStatus.CONFIRMED_HIT,
                )
            )
        )
        last_flags: dict[uuid.UUID, ApprovalItem] = {}
        flag_rows = await session.execute(
            _flag_query(ids, APPROVED)
            .add_columns(AgentRun.company_id)
            .order_by(ApprovalItem.resolved_at.desc())
        )
        for flag, flag_company in flag_rows.all():
            last_flags.setdefault(flag_company, flag)
        waiting_flags = set(
            await session.scalars(
                select(AgentRun.company_id)
                .join(ApprovalItem, ApprovalItem.agent_run_id == AgentRun.id)
                .where(
                    AgentRun.company_id.in_(ids),
                    ApprovalItem.action_type == ActionType.FLAG_KYB,
                    ApprovalItem.status == ApprovalStatus.PENDING,
                )
            )
        )
        for i in clears:
            last = last_flags.get(_company(i))
            if statuses.get(_company(i)) != KybStatus.FLAGGED:
                out[i.id] = (
                    "The account is not flagged any more, so there is nothing to clear. "
                    "You can reject this."
                )
            elif _company(i) in hits:
                out[i.id] = (
                    "An owner has a confirmed screening hit, so the flag stays. You can reject "
                    "this."
                )
            elif last is not None and flag_moved(i.proposed_payload.get("flag_approval_id"), last):
                out[i.id] = reflagged_message(last)
            elif _company(i) in waiting_flags:
                out[i.id] = (
                    "A new KYB flag on this account is waiting for a decision. Decide that "
                    "first; if it is approved, reject this and ask again."
                )

    resolves = [i for i in pending if i.action_type == ActionType.RESOLVE_SCREENING_HIT]
    if resolves:
        result_ids = {uuid.UUID(str(i.proposed_payload["result_id"])) for i in resolves}
        result_rows = await session.execute(
            select(ScreeningResult.id, ScreeningResult.status).where(
                ScreeningResult.id.in_(result_ids)
            )
        )
        found: dict[uuid.UUID, ScreeningResultStatus] = {}
        for result_id, result_status in result_rows.all():
            found[result_id] = result_status
        for i in resolves:
            now = found.get(uuid.UUID(str(i.proposed_payload["result_id"])))
            if now is None:
                out[i.id] = "The screening result no longer exists. You can reject this."
            elif now != ScreeningResultStatus.POSSIBLE_MATCH:
                out[i.id] = (
                    f"The match was resolved another way ({now.value}). You can reject this."
                )

    tasks = [
        i
        for i in pending
        if i.action_type == ActionType.CREATE_TASK and i.proposed_payload.get("kind")
    ]
    for i in tasks:
        # Few at a time (one per maturity or review date), so one check each.
        why = await renewal_task_stale(session, i.proposed_payload)
        if why:
            out[i.id] = f"{why}, so this task is no longer due. You can reject this."

    waivers = [i for i in pending if i.action_type == ActionType.REQUEST_COVENANT_WAIVER]
    if waivers:
        out.update(await _waiver_blockers(session, waivers))

    escalations = [i for i in pending if i.action_type == ActionType.ESCALATE_EWS]
    if escalations:
        # Signal ids are locked (`actions.LOCKED_FIELDS`), so read them from the stored payload,
        # never from a reviewer's edit: an edit that changes them is refused as such (422) by
        # `actions.edit_error`, not reported here as resolved alerts.
        cited = {i.id: _cited_signals(i.edited_payload or i.proposed_payload) for i in escalations}
        all_ids = {s for ids in cited.values() for s in ids or ()}
        unresolved = (
            set(
                await session.scalars(
                    select(EarlyWarningSignal.id).where(
                        EarlyWarningSignal.id.in_(all_ids),
                        EarlyWarningSignal.status != EwsStatus.RESOLVED,
                    )
                )
            )
            if all_ids
            else set()
        )
        for i in escalations:
            signal_ids = cited[i.id]
            if signal_ids is not None and not set(signal_ids) & unresolved:
                out[i.id] = (
                    "The alerts it escalates were resolved since (a covenant waiver approved, "
                    "say), so there is nothing left to escalate. You can reject this."
                )

    entries = [i for i in pending if i.action_type == ActionType.PLACE_ON_WATCHLIST]
    if entries:
        companies = {
            c.id: c
            for c in await session.scalars(
                select(Company).where(Company.id.in_({_company(i) for i in entries}))
            )
        }
        changes = await watchlist.last_level_changes(session, companies)
        today = datetime.now(UTC).date()
        for i in entries:
            company = companies.get(_company(i))
            moved = watchlist.level_moved(
                company.watch_status if company else None,
                WatchStatus(i.proposed_payload["from_level"]),
            ) or (
                watchlist.level_changed_since(i.proposed_payload, changes.get(company.id))
                if company is not None
                else None
            )
            if moved:
                out[i.id] = f"{moved}. You can reject this."
            elif company is not None and (
                stale := await watchlist.scan_entry_stale(
                    session,
                    company,
                    i.proposed_payload,
                    today,
                    (edits.get(i.id) or i.edited_payload or i.proposed_payload).get("level"),
                )
            ):
                out[i.id] = f"{stale}. You can reject this."
            elif i.id in edits:
                pass  # approved with an edited date: `actions.edit_error` checks it (422)
            elif passed := watchlist.review_date_passed(
                (i.edited_payload or i.proposed_payload).get("review_date"), today
            ) or watchlist.review_date_too_far(
                (i.edited_payload or i.proposed_payload).get("review_date"), today
            ):
                out[i.id] = passed

    exits = [i for i in pending if i.action_type == ActionType.REMOVE_FROM_WATCHLIST]
    for i in exits:
        # Few at a time (one live removal per account), so one check each.
        company = await session.get(Company, _company(i))
        moved = (
            watchlist.level_moved(
                company.watch_status, WatchStatus(i.proposed_payload["from_level"])
            )
            or watchlist.level_changed_since(
                i.proposed_payload, await watchlist.last_level_change(session, company.id)
            )
            if company
            else None
        )
        blockers = await watchlist.exit_blockers(session, company) if company else ["No account"]
        if moved:
            out[i.id] = f"{moved}. You can reject this."
        elif blockers:
            out[i.id] = f"{blockers[0]}. You can reject this."

    updates = [i for i in pending if i.action_type == ActionType.UPDATE_KYB_RECORD]
    for i in updates:
        # Few at a time (one per uploaded register), so one check each.
        payload = edits.get(i.id) or i.edited_payload or i.proposed_payload
        try:
            names = [str(o["full_name"]) for o in payload["owners"]]
        except (KeyError, TypeError):
            continue  # a malformed edit: the resolve route refuses it (422)
        removed = await kyb_removed_with_screening(session, _company(i), names)
        if removed:
            out[i.id] = f"{removed}. You can reject this."

    memos = [i for i in pending if i.action_type == ActionType.SUBMIT_CAM]
    if memos:
        ids = {_company(i) for i in memos}
        owners: dict[uuid.UUID, list[BeneficialOwner]] = {c: [] for c in ids}
        for owner in await session.scalars(
            select(BeneficialOwner).where(BeneficialOwner.company_id.in_(ids))
        ):
            owners[owner.company_id].append(owner)
        deals = {
            str(d.id): d
            for d in await session.scalars(
                select(Deal).where(
                    Deal.id.in_(
                        {
                            uuid.UUID(str(i.proposed_payload["deal_id"]))
                            for i in memos
                            if i.proposed_payload.get("deal_id")
                        }
                    )
                )
            )
        }
        threshold = get_settings().ubo_threshold_pct
        for i in memos:
            gate = gate_blockers(owners[_company(i)], threshold, show_names=False)
            deal = deals.get(str(i.proposed_payload.get("deal_id")))
            moved = (
                cam_amount_moved(i.proposed_payload.get("requested_amount"), deal)
                if deal is not None
                else None
            )
            if gate:
                out[i.id] = (
                    f"{gate[0]}. A credit memo can't be approved while an owner with "
                    f"{threshold:.0f}% or more is pending or a hit on sanctions or PEP screening."
                )
            elif moved:
                out[i.id] = f"{moved}. You can reject this and draft the memo again."

    # Last, as it overrides every other reason: approving resumes the run, so an item whose run
    # is not waiting for it (the run failed, or the orphan sweep ended it) would be marked
    # approved with nothing applied.
    run_ids = {i.agent_run_id for i in pending if i.agent_run_id is not None}
    if run_ids:
        run_rows = await session.execute(
            select(AgentRun.id, AgentRun.status).where(AgentRun.id.in_(run_ids))
        )
        run_status = {run_id: run_state for run_id, run_state in run_rows.all()}
        for i in pending:
            run_state = run_status.get(i.agent_run_id)
            if run_state is not None and run_state != AgentRunStatus.AWAITING_APPROVAL:
                out[i.id] = RUN_NOT_WAITING
    return out


RUN_NOT_WAITING = (
    "The agent run that proposed this is no longer waiting for a decision (it stopped or "
    "failed), so approving would change nothing. You can reject this and ask again."
)


def cam_amount_moved(appraised: Any, deal: Deal) -> str | None:
    """Why a memo that appraised `appraised` no longer fits the deal: the amount asked for
    changed since it was drafted. None when it still fits (or the memo recorded no amount)."""
    if appraised is None or Decimal(str(appraised)) == deal.requested_amount:
        return None
    return (
        f"The amount asked for changed from {Decimal(str(appraised)):,.2f} to "
        f"{deal.requested_amount:,.2f} after the memo was drafted, so its ratios and grade are "
        "for the old amount"
    )


async def renewal_task_stale(session: AsyncSession, payload: Mapping[str, Any]) -> str | None:
    """Why a renewal or annual-review CREATE_TASK (`kind` set; `kind`, `facility_id` and `due_on`
    are locked for the reviewer) is obsolete: `renewals.no_longer_due`. None for any other task."""
    kind = payload.get("kind")
    if not kind:
        return None
    raw_due = payload.get("due_on")
    due_on = date.fromisoformat(str(raw_due)) if raw_due else None
    facility_id = payload.get("facility_id")
    facility = await session.get(Facility, uuid.UUID(str(facility_id))) if facility_id else None
    company = await session.get(Company, uuid.UUID(str(payload["company_id"])))
    return renewals.no_longer_due(str(kind), due_on, facility, company)


async def kyb_removed_with_screening(
    session: AsyncSession, company_id: uuid.UUID, kept_names: Iterable[str]
) -> str | None:
    """Why a KYB register update can't remove the owners it leaves out: one of them has a
    confirmed screening hit or an open possible match, which removing the owner would delete with
    them (the history of a confirmed hit, or a match compliance has not decided). No names, as
    the reason shows on cards an RM may see. None when the removal is safe."""
    kept = {n.casefold() for n in kept_names}
    rows = await session.execute(
        select(BeneficialOwner.full_name, ScreeningResult.status)
        .join(ScreeningResult, ScreeningResult.owner_id == BeneficialOwner.id)
        .where(
            BeneficialOwner.company_id == company_id,
            ScreeningResult.status.in_(
                [ScreeningResultStatus.CONFIRMED_HIT, ScreeningResultStatus.POSSIBLE_MATCH]
            ),
        )
    )
    statuses = {status for name, status in rows.all() if name.casefold() not in kept}
    if ScreeningResultStatus.CONFIRMED_HIT in statuses:
        return (
            "The update removes an owner with a confirmed screening hit, which would erase the "
            "hit from the record"
        )
    if ScreeningResultStatus.POSSIBLE_MATCH in statuses:
        return "The update removes an owner whose screening match compliance has not resolved yet"
    return None


async def _waiver_blockers(
    session: AsyncSession, items: list[ApprovalItem]
) -> dict[uuid.UUID, str | None]:
    """A covenant waiver goes stale when its test is no longer breached, the covenant left the
    facility (or its current terms no longer cover the test), a later test of the covenant was
    recorded (it would be waived unseen), its end date has passed, or another waiver of the
    covenant came into force."""
    today = datetime.now(UTC).date()
    test_ids = {uuid.UUID(str(i.proposed_payload["covenant_test_id"])) for i in items}
    facility_ids = {uuid.UUID(str(i.proposed_payload["facility_id"])) for i in items}
    tests = {
        t.id: t
        for t in await session.scalars(select(CovenantTest).where(CovenantTest.id.in_(test_ids)))
    }
    facilities = {
        f.id: f
        for f in await session.scalars(select(Facility).where(Facility.id.in_(facility_ids)))
    }
    waivers = await covenants.waivers_for(session, facility_ids)
    out: dict[uuid.UUID, str | None] = {}
    for i in items:
        payload = i.edited_payload or i.proposed_payload
        test = tests.get(uuid.UUID(str(payload["covenant_test_id"])))
        facility = facilities.get(uuid.UUID(str(payload["facility_id"])))
        key = str(payload["covenant_key"])
        until = date.fromisoformat(str(payload["valid_until"]))
        if test is None or facility is None:
            out[i.id] = "The facility or its covenant test no longer exists. You can reject this."
        elif test.status != CovenantTestStatus.BREACHED:
            out[i.id] = (
                f"The test is {test.status.value.lower().replace('_', ' ')} now, so there is "
                "nothing to waive. You can reject this."
            )
        elif (why := covenants.not_in_force_reason(facility, key, test.test_date)) is not None:
            out[i.id] = f"{why}. You can reject this."
        elif (
            why := covenants.superseded_reason(await covenants.later_testable_test(session, test))
        ) is not None:
            out[i.id] = f"{why}. You can reject this and ask again on the latest test."
        elif until <= today:
            out[i.id] = (
                f"The waiver would have ended on {until.isoformat()}. You can reject this and "
                "ask again."
            )
        elif (active := covenants.active_waiver(waivers, facility.id, key, today)) is not None:
            out[i.id] = (
                f"A waiver of this covenant is already in force until "
                f"{active.valid_until.isoformat()}. You can reject this."
            )
        else:
            out[i.id] = None
    return out


async def approve_blocker(
    session: AsyncSession, item: ApprovalItem, edited: dict[str, Any] | None = None
) -> str | None:
    edits = {item.id: edited} if edited else None
    return (await approve_blockers(session, [item], edits)).get(item.id)
