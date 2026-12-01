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
from app.models.enums import ActionType, ApprovalStatus, DealStage
from app.services.wording import count

# Result keys that hold the id of a task the applier created.
TASK_KEYS = ("task_id", "rm_task_id", "credit_review_task_id", "credit_decision_task_id")


async def applied_results(
    session: AsyncSession, item_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """The applier's result for each item that has one, in one query."""
    ids = [str(i) for i in item_ids]
    if not ids:
        return {}
    rows = await session.execute(
        select(AuditEvent.entity_id, AuditEvent.payload).where(
            AuditEvent.action == "approval.applied",
            AuditEvent.entity_type == "approval_item",
            AuditEvent.entity_id.in_(ids),
        )
    )
    return {
        uuid.UUID(entity_id): dict(payload.get("result") or {})
        for entity_id, payload in rows.all()
        if entity_id
    }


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
    if action == ActionType.CREATE_TASK:
        return f"Task created{_for(holders, result, 'task_id')}"
    if action == ActionType.SEND_EMAIL:
        return "Simulated email saved to the outbox"
    if action == ActionType.ESCALATE_EWS:
        # Results stored before `signals_moved` existed fall back to every signal named.
        n = len(result.get("signals_moved", result.get("signals_investigating")) or [])
        call = _for(holders, result, "rm_task_id")
        moved = f"{count(n, 'alert')} moved to Investigating" if n else "No open alerts to move"
        return f"{moved}; call task created{call}"
    if action == ActionType.SUBMIT_CAM:
        if result.get("skipped"):
            return "Nothing changed: the deal had moved on while the memo waited"
        officer = f"; {reviewer_name} is the credit officer" if reviewer_name else ""
        return f"Deal moved to {_stage(result['deal_stage'])}{officer}"
    if action == ActionType.FLAG_KYB:
        follow_up = _for(holders, result, "task_id")
        return f"KYB flagged and the document rejected; follow-up task{follow_up}"
    if action == ActionType.UPDATE_KYB_RECORD:
        changes = len(result.get("changes") or [])
        if changes == 0:
            return "KYB record confirmed with no changes; document verified"
        return f"KYB record updated ({count(changes, 'change')}); document verified"
    return None


def outbox_message_id(action: ActionType, result: Mapping[str, Any] | None) -> uuid.UUID | None:
    if action != ActionType.SEND_EMAIL or not result or not result.get("outbox_message_id"):
        return None
    return uuid.UUID(result["outbox_message_id"])
