"""Agent kill switch: pause every agent, or one graph, with who, when and why (SPEC 4.1, rule 12).

A pause stops new runs: `runtime.create_run` refuses to start a paused agent (or any agent under
the global pause, scope `*`) with `AgentPaused`, which the API answers with 503. Approving or
editing and approving an item whose agent is paused answers 409, since applying it resumes the
graph; rejecting is always allowed. A run already under way is not killed: it goes on to its next
approval or its end. Every pause and resume writes a hash-chained audit event.
"""

import uuid
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import cards
from app.models import AgentControl
from app.models.base import utcnow
from app.services import audit

GLOBAL = "*"


class AgentPaused(Exception):
    """An agent can't start (or its approval can't be applied) while it is paused."""


class NotPaused(Exception):
    """Resuming a scope that isn't paused."""


def title(scope: str) -> str:
    if scope == GLOBAL:
        return "All agents"
    try:
        return cards.card(scope).title
    except LookupError:
        return scope


async def active(session: AsyncSession) -> dict[str, AgentControl]:
    """Every paused scope, by scope."""
    rows = await session.scalars(select(AgentControl).where(AgentControl.paused.is_(True)))
    return {r.scope: r for r in rows}


def blocker(paused: dict[str, AgentControl], scopes: Iterable[str]) -> AgentControl | None:
    """The first of `scopes` that is paused (list the global scope first so it wins)."""
    return next((paused[s] for s in scopes if s in paused), None)


def message(control: AgentControl, agent: str | None = None, *, with_reason: bool = True) -> str:
    """Why `agent` can't run, in plain words. `agent` differs from the control's scope when the
    agent starts the paused one (a portfolio scan starts early-warning reviews). `with_reason`
    False leaves out the admin's free-text reason, for callers who aren't signed in."""
    if control.scope == GLOBAL:
        text = "All agents are paused"
    elif agent is not None and agent != control.scope:
        text = f"{title(control.scope)} is paused, and {title(agent)} starts it"
    else:
        text = f"{title(control.scope)} is paused"
    return f"{text}: {control.reason.rstrip(' .')}" if with_reason else text


async def set_paused(
    session: AsyncSession, *, scope: str, paused: bool, reason: str, user_id: uuid.UUID
) -> AgentControl:
    """Pause or resume one scope and audit it. The caller commits. Pausing a paused scope again
    replaces its reason; resuming one that isn't paused raises `NotPaused`.

    A first pause of a scope inserts its row with ON CONFLICT DO NOTHING, so two admins pausing
    the same scope for the first time at once both succeed (the second waits for the first, then
    updates its row) instead of one hitting the primary key. Then the row is locked, so a pause and
    a resume of one scope are applied one after the other."""
    if paused:
        await session.execute(
            pg_insert(AgentControl)
            .values(scope=scope, paused=False, reason=reason, changed_by_id=user_id)
            .on_conflict_do_nothing(index_elements=[AgentControl.scope])
        )
    control = await session.scalar(
        select(AgentControl)
        .where(AgentControl.scope == scope)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if control is None or (not paused and not control.paused):
        raise NotPaused(
            "The global pause is not on" if scope == GLOBAL else f"{title(scope)} is not paused"
        )
    control.paused = paused
    control.reason = reason
    control.changed_by_id = user_id
    control.changed_at = utcnow()
    await session.flush()
    await audit.record(
        session,
        action="agent.paused" if paused else "agent.resumed",
        entity_type="agent_control",
        entity_id=scope,
        payload={"scope": scope, "reason": reason},
        actor_user_id=user_id,
    )
    return control
