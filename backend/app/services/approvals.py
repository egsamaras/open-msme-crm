"""Who may review an approval item (SPEC 4.1, rule 2)."""

import uuid
from collections.abc import Iterable

from app.models import AgentRun, ApprovalItem, User
from app.models.enums import (
    AGENT_ALSO_PROPOSES,
    FOUR_EYES_ROLES,
    PROPOSER_ROLES,
    ActionType,
    ApprovalStatus,
    Role,
)
from app.services.access import can_see_run

ROUTINE_ROLES = frozenset({Role.RM, Role.ADMIN})

ROLE_NAMES = {
    Role.RM: "relationship manager",
    Role.CREDIT_OFFICER: "credit officer",
    Role.COMPLIANCE: "compliance officer",
    Role.ADMIN: "admin",
}


def roles_for(action: ActionType) -> frozenset[Role]:
    """The roles that may review a proposal of `action` (the agent register reads this too)."""
    return FOUR_EYES_ROLES.get(action, ROUTINE_ROLES)


def four_eyes_for(action: ActionType) -> bool:
    """Whether the reviewer of `action` must be someone other than the run's initiator."""
    return action in FOUR_EYES_ROLES


def proposer_roles_for(action: ActionType) -> frozenset[Role]:
    """The roles that may ask for `action` themselves (the `proposal` graph); empty if only an
    agent proposes it. An RM may ask only on an account they hold."""
    return PROPOSER_ROLES.get(action, frozenset())


def human_initiated(action: ActionType) -> bool:
    """Whether proposals of `action` are asked for by a person, so their approved-as-drafted rate
    says nothing about an agent's judgement. CREATE_TASK is not: agents propose most tasks."""
    return action in PROPOSER_ROLES and action not in AGENT_ALSO_PROPOSES


def required_roles(item: ApprovalItem) -> frozenset[Role]:
    return roles_for(item.action_type)


def is_four_eyes(item: ApprovalItem) -> bool:
    return four_eyes_for(item.action_type)


def review_blocker(item: ApprovalItem, user: User) -> str | None:
    """None if `user` may review `item`, otherwise the reason they can't."""
    if item.status != ApprovalStatus.PENDING:
        return "This item has already been resolved."
    roles = required_roles(item)
    if user.role not in roles:
        names = sorted(ROLE_NAMES[r] for r in roles if r != Role.ADMIN)
        return f"Needs a {' or '.join(names)} to review."
    if is_four_eyes(item) and item.initiator_id == user.id:
        return "Four-eyes rule: you started this run, so someone else must review it."
    return None


def reviewer_role(item: ApprovalItem) -> Role | None:
    """The role a reviewer needs besides admin (who may review anything), or None if any role
    may."""
    roles = [r for r in required_roles(item) if r != Role.ADMIN]
    return roles[0] if len(roles) == 1 else None


def suggest_reviewer(
    item: ApprovalItem,
    run: AgentRun,
    account_rm_id: uuid.UUID | None,
    user: User,
    users: Iterable[User],
) -> User | None:
    """Someone else who could review `item` now: active, sees the account, isn't `user` (nor, for
    four-eyes items, the run's initiator), and passes `review_blocker`. The account's RM first,
    then the specific role before admin, then by name, so the answer is stable."""
    excluded: set[uuid.UUID | None] = {user.id}
    if is_four_eyes(item):
        excluded |= {item.initiator_id, run.triggered_by_id}
    candidates = sorted(
        users,
        key=lambda u: (u.id != account_rm_id, u.role == Role.ADMIN, u.full_name, str(u.id)),
    )
    for candidate in candidates:
        if (
            candidate.is_active
            and candidate.id not in excluded
            and can_see_run(candidate, run, account_rm_id)
            and review_blocker(item, candidate) is None
        ):
            return candidate
    return None
