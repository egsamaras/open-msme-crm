"""Which accounts a user may see (SPEC 4.1, rule 10). The single source of truth.

Relationship managers see only accounts assigned to them. Credit officers, compliance and admins
see the whole bank, because second-person review has to cover all of it. Out-of-scope records are
reported as missing (404), so their existence doesn't leak.
"""

import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentRun, Company, User
from app.models.enums import Role

# Proposal runs about a screening result (`services.proposals.subject_key_for`). RMs never see
# them, even on their own accounts: screening details stay with compliance, credit and admin
# (SPEC 4.1, rule 10), so an account's RM can't be tipped off.
SCREENING_SUBJECT_PREFIX = "screening"


def visible_accounts(user: User, company_id: Any = Company.id) -> ColumnElement[bool]:
    """SQL condition on a company id column: rows of accounts `user` may see."""
    if user.role != Role.RM:
        return true()
    condition: ColumnElement[bool] = company_id.in_(
        select(Company.id).where(Company.rm_id == user.id)
    )
    return condition


def visible_runs(user: User) -> ColumnElement[bool]:
    """Runs on visible accounts. A run with no account (a scan) belongs to whoever started it.
    RMs never see screening runs (`SCREENING_SUBJECT_PREFIX`)."""
    if user.role != Role.RM:
        return true()
    return and_(
        or_(
            visible_accounts(user, AgentRun.company_id),
            and_(AgentRun.company_id.is_(None), AgentRun.triggered_by_id == user.id),
        ),
        or_(
            AgentRun.subject_key.is_(None),
            ~AgentRun.subject_key.startswith(f"{SCREENING_SUBJECT_PREFIX}:"),
        ),
    )


def is_screening_run(run: AgentRun) -> bool:
    return (run.subject_key or "").startswith(f"{SCREENING_SUBJECT_PREFIX}:")


def sees_screening(user: User) -> bool:
    """Whether `user` may see screening details (results, list entries, owner names in the
    screening gate): compliance, credit and admin."""
    return user.role != Role.RM


def can_see(user: User, company: Company) -> bool:
    return user.role != Role.RM or company.rm_id == user.id


def can_see_run(user: User, run: AgentRun, account_rm_id: uuid.UUID | None) -> bool:
    """Python twin of `visible_runs` for one run, given the RM of its account (if any)."""
    if user.role != Role.RM:
        return True
    if is_screening_run(run):
        return False
    if run.company_id is None:
        return run.triggered_by_id == user.id
    return account_rm_id == user.id


def can_hold(user: User | None, company: Company) -> bool:
    """Whether `user` may be given a task on the account: they exist, are active and may see it."""
    return user is not None and user.is_active and can_see(user, company)


def passes_to_rm(assignee: User | None, company: Company) -> bool:
    """Whether a task held by `assignee` passes to the account's RM: it has no assignee, or its
    assignee is an RM who no longer has the account. Anyone else's task stays theirs, even once
    they are inactive: only they or an admin may update it."""
    return assignee is None or (assignee.role == Role.RM and not can_see(assignee, company))


def passes_to_rm_sql(holder: Any) -> ColumnElement[bool]:
    """SQL twin of `passes_to_rm`, for a query that joins Company and outer-joins `holder` (the
    task's assignee, a User alias)."""
    return or_(
        holder.id.is_(None),
        and_(holder.role == Role.RM, Company.rm_id.is_distinct_from(holder.id)),
    )


async def account_or_404(
    session: AsyncSession, company_id: uuid.UUID, user: User, detail: str = "No such account"
) -> Company:
    company = await session.get(Company, company_id)
    if company is None or not can_see(user, company):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail)
    return company
