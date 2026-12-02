"""What a decided approval did, in one short past-tense sentence. Deterministic, no LLM.

The applier's result is stored in the `approval.applied` audit event of the item (see
`app/agents/hitl.py`); this module reads it back and words it per action type.
"""

import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditEvent, Task, User
from app.models.enums import ActionType, ApprovalStatus, DealStage, KybStatus, WatchStatus
from app.services.wording import count

# The CLEAR_KYB_FLAG applier's skip when a match was confirmed while the clear waited.
CONFIRMED_HIT_SKIP = "An owner has a confirmed screening hit, so the flag stays"

# Result keys that hold the id of a task the applier created.
TASK_KEYS = ("task_id", "rm_task_id", "credit_review_task_id", "credit_decision_task_id")


# An approved item whose run failed before the applier ran (`runtime.record_apply_failures`):
# its result is `{FAILED_KEY: note}`.
APPLY_FAILED_EVENT = "approval.apply_failed"
FAILED_KEY = "failed"


async def applied_results(
    session: AsyncSession, item_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """The applier's result for each item that has one, in one query; `{"failed": note}` for an
    approved item its run never applied (`approval.apply_failed`)."""
    ids = [str(i) for i in item_ids]
    if not ids:
        return {}
    rows = await session.execute(
        select(AuditEvent.entity_id, AuditEvent.action, AuditEvent.payload).where(
            AuditEvent.action.in_(["approval.applied", APPLY_FAILED_EVENT]),
            AuditEvent.entity_type == "approval_item",
            AuditEvent.entity_id.in_(ids),
        )
    )
    out: dict[uuid.UUID, dict[str, Any]] = {}
    for entity_id, action, payload in rows.all():
        if not entity_id:
            continue
        key = uuid.UUID(entity_id)
        if action == APPLY_FAILED_EVENT:
            out.setdefault(key, {FAILED_KEY: str(payload.get("note") or "the run failed")})
        else:
            out[key] = dict(payload.get("result") or {})  # an applied result wins
    return out


def task_ids(result: Mapping[str, Any]) -> set[uuid.UUID]:
    return {uuid.UUID(result[k]) for k in TASK_KEYS if result.get(k)}


async def task_holders(
    session: AsyncSession, ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, str | None]:
    """Each task's assignee's name (None if unassigned), in one query."""
    wanted = set(ids)
    if not wanted:
        return {}
    rows = await session.execute(
        select(Task.id, User.full_name)
        .outerjoin(User, User.id == Task.assignee_id)
        .where(Task.id.in_(wanted))
    )
    return {task_id: name for task_id, name in rows.all()}


def _for(holders: Mapping[uuid.UUID, str | None], result: Mapping[str, Any], key: str) -> str:
    task = result.get(key)
    name = holders.get(uuid.UUID(task)) if task else None
    return f" for {name}" if name else ", unassigned"


def _stage(value: str) -> str:
    return DealStage(value).value.replace("_", " ").capitalize()


def describe(
    action: ActionType,
    status: ApprovalStatus,
    result: Mapping[str, Any] | None,
    *,
    reviewer_name: str | None,
    holders: Mapping[uuid.UUID, str | None],
) -> str | None:
    """The sentence for a decided item, or None while it's pending or if nothing was applied
    (the run failed before the applier ran)."""
    if status == ApprovalStatus.REJECTED:
        return "Rejected: nothing was changed"
    if status == ApprovalStatus.PENDING or result is None:
        return None
    if result.get(FAILED_KEY):
        return "Approved, but nothing was applied: the run failed. Ask again"
    if action == ActionType.CREATE_TASK:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        return f"Task created{_for(holders, result, 'task_id')}"
    if action == ActionType.SEND_EMAIL:
        return "Simulated email saved to the outbox"
    if action == ActionType.ESCALATE_EWS:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        # Results stored before `signals_moved` existed fall back to every signal named.
        n = len(result.get("signals_moved", result.get("signals_investigating")) or [])
        call = _for(holders, result, "rm_task_id")
        moved = f"{count(n, 'alert')} moved to Investigating" if n else "No open alerts to move"
        return f"{moved}; call task created{call}"
    if action == ActionType.SUBMIT_CAM:
        if result.get("skipped") == "owner screening is open":
            return "Nothing changed: an owner's screening opened while the memo waited"
        if str(result.get("skipped", "")).startswith("The amount asked for changed"):
            return "Nothing changed: the amount asked for changed while the memo waited"
        if result.get("skipped"):
            return "Nothing changed: the deal had moved on while the memo waited"
        officer = f"; {reviewer_name} is the credit officer" if reviewer_name else ""
        return f"Deal moved to {_stage(result['deal_stage'])}{officer}"
    if action == ActionType.FLAG_KYB:
        follow_up = _for(holders, result, "task_id")
        return f"KYB flagged and the document rejected; follow-up task{follow_up}"
    if action == ActionType.UPDATE_KYB_RECORD:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        changes = len(result.get("changes") or [])
        if changes == 0:
            return "KYB record confirmed with no changes; document verified"
        screened = len(result.get("screened") or [])
        added = f"; {count(screened, 'new owner')} screened" if screened else ""
        return f"KYB record updated ({count(changes, 'change')}); document verified{added}"
    if action == ActionType.CLEAR_KYB_FLAG:
        if result.get("skipped") == CONFIRMED_HIT_SKIP:
            return "Nothing changed: an owner's screening hit was confirmed, so the flag stays"
        if result.get("skipped"):
            # The applier's own reason: no longer flagged, or flagged again for a new reason.
            return f"Nothing changed: {_skip_reason(result['skipped'])}"
        now = _kyb(result["kyb_status"])
        proposed = result.get("proposed_status")
        if proposed and proposed != result["kyb_status"]:
            return (
                f"Cleared the KYB flag; the account is now {now} "
                f"(proposed {_kyb(proposed)}; documents changed)"
            )
        return f"Cleared the KYB flag; the account is now {now}"
    if action == ActionType.RESOLVE_SCREENING_HIT:
        if result.get("skipped"):
            # Resolved already, or the result is gone (the owner was removed).
            return f"Nothing changed: {_skip_reason(result['skipped'])}"
        if result.get("status") == "CONFIRMED_HIT":
            follow_up = _for(holders, result, "task_id")
            return f"Confirmed as a true match; the account is flagged; follow-up task{follow_up}"
        return "Cleared as a false positive"
    if action == ActionType.PLACE_ON_WATCHLIST:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        level = _level(result["watch_status"])
        was = f" (from {_level(result['from'])})" if result.get("from") else ""
        return f"Placed on {level}{was}; review task{_for(holders, result, 'task_id')}"
    if action == ActionType.REMOVE_FROM_WATCHLIST:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        was = f" (was {_level(result['from'])})" if result.get("from") else ""
        return f"Taken off the watchlist{was}"
    if action == ActionType.REQUEST_COVENANT_WAIVER:
        if result.get("skipped"):
            return f"Nothing changed: {_lower_first(result['skipped'])}"
        tests = int(result.get("tests_waived") or 0)
        alerts = len(result.get("signals_resolved") or [])
        return (
            f"Waived until {result['valid_until']}; {count(tests, 'test')} waived, "
            f"{count(alerts, 'alert')} resolved"
        )
    return None


def _level(value: str) -> str:
    return WatchStatus(value).value.capitalize()


def _lower_first(text: str) -> str:
    return text[:1].lower() + text[1:]


# Advice for the reviewer in an applier's skip message, which no longer applies once decided.
REVIEWER_ADVICE = (" Reject this and ask again.",)


def _skip_reason(text: str) -> str:
    """An applier's skip message as the clause after "Nothing changed: ", without the advice to
    the reviewer it may end with, or a closing full stop."""
    for advice in REVIEWER_ADVICE:
        text = text.removesuffix(advice)
    return _lower_first(text.rstrip("."))


def _kyb(value: str) -> str:
    return KybStatus(value).value.replace("_", " ").capitalize()


def outbox_message_id(action: ActionType, result: Mapping[str, Any] | None) -> uuid.UUID | None:
    if action != ActionType.SEND_EMAIL or not result or not result.get("outbox_message_id"):
        return None
    return uuid.UUID(result["outbox_message_id"])
