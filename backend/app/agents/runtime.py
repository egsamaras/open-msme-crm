"""Runs agent graphs: creates the AgentRun, streams node updates into its trace, records
interrupts, and resumes threads after a reviewer's decision (SPEC 4.1, rules 1 and 7)."""

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import timedelta
from typing import Any

from langgraph.graph import StateGraph
from langgraph.types import Command
from sqlalchemy import ColumnElement, event, or_, select
from sqlalchemy import update as sql_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.agents import cards
from app.agents.cards import AgentCard
from app.agents.checkpointer import get_checkpointer
from app.agents.context import AgentContext, Tracer, reset_context, set_context
from app.agents.hitl import APPROVED, approval_actions
from app.agents.llm import get_llm
from app.core.logging import error_fields, log_event, safe_text
from app.db.session import get_sessionmaker
from app.models import AgentRun, ApprovalItem, AuditEvent
from app.models.agents import INFLIGHT_INDEX
from app.models.base import utcnow
from app.models.enums import AgentRunStatus, ApprovalStatus
from app.services import agent_controls, audit
from app.services.agent_controls import GLOBAL, AgentPaused

GraphFactory = Callable[[], StateGraph[Any]]
_REGISTRY: dict[str, GraphFactory] = {}
_COMPILED: dict[tuple[str, int], Any] = {}
# Agents a graph starts as child runs: pausing one of them blocks the graph too, so it never
# half-runs (a portfolio scan that can't start its reviews doesn't start).
_STARTS: dict[str, tuple[str, ...]] = {}

TERMINAL = {AgentRunStatus.COMPLETED, AgentRunStatus.FAILED, AgentRunStatus.REJECTED}
APPROVED_STATUSES = (ApprovalStatus.APPROVED, ApprovalStatus.EDITED_AND_APPROVED)
# The audit events that say what became of an approved item: applied (`hitl.apply_node`), or
# never applied because its run failed (`record_apply_failures`).
APPLIED_EVENT = "approval.applied"
APPLY_FAILED_EVENT = "approval.apply_failed"

logger = logging.getLogger(__name__)

# A RUNNING run untouched this long was orphaned: the process stopped between committing the run
# and finishing `execute` (a restart, a kill), which `execute` can't catch. A live run is never
# left untouched that long: `execute` touches its run every `HEARTBEAT_EVERY` while it drives the
# graph (a model call can outlast STALE_RUN_AFTER: timeout x retries x repairs), and a process
# that queues runs before executing them one by one (a renewals job, a scan's child runs) keeps
# the queue touched with `keep_alive` until each one's turn.
STALE_RUN_AFTER = timedelta(minutes=30)
HEARTBEAT_EVERY = STALE_RUN_AFTER / 6
ORPHANED = "Orphaned"
# The review note on an approval item closed because its run failed (`close_orphaned_items`).
ORPHANED_ITEM_NOTE = (
    "Closed without a decision: the agent run that proposed this stopped before it could wait "
    "for one, so approving would have changed nothing. Ask again if it is still needed."
)

# Why an approved item's change was never made: its run failed after the decision, before the
# applier ran (`record_apply_failures`). The audit event `approval.apply_failed` carries it.
APPLY_FAILED_NOTE = (
    "Approved, but nothing was applied: the agent run failed before it could make the change. "
    "Ask again if it is still needed."
)


class ProposalInFlight(Exception):
    """A run of this agent about the same subject is still running or waiting for approval (409
    via the handler in `app/main.py`)."""

    def __init__(self, subject_key: str) -> None:
        super().__init__("A proposal for this is already waiting for approval.")
        self.subject_key = subject_key


def register_graph(
    name: str, *, card: AgentCard, starts: tuple[str, ...] = ()
) -> Callable[[GraphFactory], GraphFactory]:
    """Register a graph builder with its model card (`app/agents/cards.py`). `starts` names the
    agents it runs as child runs; pausing any of them stops this one from starting."""

    def register(factory: GraphFactory) -> GraphFactory:
        _REGISTRY[name] = factory
        _STARTS[name] = starts
        cards.register(name, card)
        return factory

    return register


def registry() -> dict[str, GraphFactory]:
    return dict(_REGISTRY)


def check_card(name: str, builder: StateGraph[Any]) -> None:
    """The graph's approval steps must propose exactly the actions its card declares."""
    declared = set(cards.card(name).proposes)
    built = approval_actions(builder)
    if built != declared:
        raise ValueError(
            f"Agent {name!r}: its approval steps propose {sorted(built)}, "
            f"its card declares {sorted(declared)}"
        )


def pause_scopes(name: str) -> tuple[str, ...]:
    """The kill-switch scopes that stop `name` from starting, the global one first."""
    return (GLOBAL, name, *_STARTS.get(name, ()))


async def start_blockers(session: AsyncSession, *, with_reason: bool = True) -> dict[str, str]:
    """Why each registered agent can't start right now, for the agents that can't. `with_reason`
    False leaves out the admins' free-text reasons (see `agent_controls.message`)."""
    paused = await agent_controls.active(session)
    out = {}
    for name in sorted(_REGISTRY):
        control = agent_controls.blocker(paused, pause_scopes(name))
        if control is not None:
            out[name] = agent_controls.message(control, name, with_reason=with_reason)
    return out


async def ensure_can_start(session: AsyncSession, name: str) -> None:
    control = agent_controls.blocker(await agent_controls.active(session), pause_scopes(name))
    if control is not None:
        raise AgentPaused(agent_controls.message(control, name))


def compiled_graph(name: str) -> Any:
    saver = get_checkpointer()
    key = (name, id(saver))
    if key not in _COMPILED:
        builder = _REGISTRY[name]()
        check_card(name, builder)
        _COMPILED[key] = builder.compile(checkpointer=saver)
    return _COMPILED[key]


async def create_run(
    session: AsyncSession,
    *,
    agent_name: str,
    user_id: uuid.UUID | None,
    company_id: uuid.UUID | None = None,
    deal_id: uuid.UUID | None = None,
    parent_run_id: uuid.UUID | None = None,
    parent_checked: bool = False,
    subject_key: str | None = None,
) -> AgentRun:
    """The single place a run starts, so the kill switch is checked here: raises `AgentPaused`
    (503 in the API) while the agent, an agent it starts, or every agent is paused.

    `parent_checked` skips the check for a child run whose parent already passed it for the
    child's agent too (`pause_scopes` lists the agents a graph starts): the parent is a run under
    way, which a pause does not kill, so it finishes starting its children. They then stop at
    their approvals, which can't be applied while the agent is paused.

    `subject_key` names what the run is about (`services.proposals`); while one run of the agent
    with the same key is running or waiting for approval, another raises `ProposalInFlight`."""
    if agent_name not in _REGISTRY:
        raise LookupError(f"Unknown agent {agent_name!r}")
    if parent_checked and parent_run_id is None:
        raise ValueError("parent_checked needs the parent run")
    if not parent_checked:
        await ensure_can_start(session, agent_name)
    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"{agent_name}:{uuid.uuid4()}",
        agent_name=agent_name,
        triggered_by_id=user_id,
        company_id=company_id,
        deal_id=deal_id,
        parent_run_id=parent_run_id,
        status=AgentRunStatus.RUNNING,
        trace=[],
        subject_key=subject_key,
    )
    # A savepoint, so a refused insert leaves the caller's transaction usable.
    try:
        async with session.begin_nested():
            session.add(run)
            await session.flush()
    except IntegrityError as e:
        if subject_key is not None and INFLIGHT_INDEX in str(e.orig):
            raise ProposalInFlight(subject_key) from None
        raise
    return run


def not_orphaned(older_than: timedelta = STALE_RUN_AFTER) -> ColumnElement[bool]:
    """A WHERE clause leaving out RUNNING runs untouched for `older_than`: the runs
    `fail_stale_runs` would fail. A read that treats a live run as holding its subject (the scan's
    watchlist candidates, the account's waiting requests, the review-due list) uses it, so a run a
    stopped process left does not hide the subject until some later sweep reaches it; the next
    `start` for the subject then sweeps it (`fail_stale_runs(subject_key=...)`)."""
    return or_(
        AgentRun.status != AgentRunStatus.RUNNING,
        AgentRun.updated_at >= utcnow() - older_than,
    )


async def fail_stale_runs(
    session: AsyncSession,
    *,
    subject_key: str | None = None,
    deal_id: uuid.UUID | None = None,
    older_than: timedelta = STALE_RUN_AFTER,
) -> list[uuid.UUID]:
    """Mark RUNNING runs not touched for `older_than` FAILED, with an error trace event, so an
    orphaned proposal run stops holding its subject (`INFLIGHT_INDEX`) and stops counting as
    asked for (`proposals.ever_proposed`). Their PENDING approval items are closed
    (`close_orphaned_items`). Only runs about `subject_key`, and only runs on `deal_id` (a credit
    memo run has no subject key), when given. The caller commits; `agent_run.orphaned` is
    logged then, never for a sweep that rolls back. Returns the ids it failed."""
    stmt = (
        select(AgentRun)
        .where(
            AgentRun.status == AgentRunStatus.RUNNING,
            AgentRun.updated_at < utcnow() - older_than,
        )
        .with_for_update(skip_locked=True)
    )
    if subject_key is not None:
        stmt = stmt.where(AgentRun.subject_key == subject_key)
    if deal_id is not None:
        stmt = stmt.where(AgentRun.deal_id == deal_id)
    failed = []
    for run in await session.scalars(stmt):
        event = Tracer()
        event.add(
            "error",
            error=ORPHANED,
            message=(
                f"The run stopped without finishing (no progress for "
                f"{int(older_than.total_seconds() // 60)} minutes); marked failed"
            ),
        )
        run.trace = [*run.trace, *event.drain()]
        run.status = AgentRunStatus.FAILED
        run.finished_at = utcnow()
        failed.append(run.id)
    if failed:
        await session.flush()
        await close_orphaned_items(session, failed)
        await record_apply_failures(session, failed)
        # Logged when the caller commits, never before: a start refused after the sweep (a
        # pause, "already proposed") rolls it back, and the runs are still RUNNING.
        session.info.setdefault(_ORPHANED_KEY, []).extend(failed)
    return failed


# `fail_stale_runs` notes the runs it failed on the session; `agent_run.orphaned` is logged once
# they are committed, and forgotten if the transaction rolls back instead.
_ORPHANED_KEY = "orphaned_run_ids"


@event.listens_for(Session, "after_commit")
def _log_committed_orphans(session: Session) -> None:
    failed = session.info.pop(_ORPHANED_KEY, None)
    if failed:
        log_event(
            logger,
            logging.WARNING,
            "agent_run.orphaned",
            count=len(failed),
            run_ids=[str(i) for i in failed],
        )


@event.listens_for(Session, "after_transaction_end")
def _forget_rolled_back_orphans(session: Session, transaction: SessionTransaction) -> None:
    # After a commit `after_commit` has already taken them; otherwise the outer transaction
    # rolled back (or closed uncommitted) and the runs were never failed.
    if transaction.parent is None and not transaction.nested:
        session.info.pop(_ORPHANED_KEY, None)


async def sweep_orphaned_runs() -> list[uuid.UUID]:
    """Fail every orphaned run (`fail_stale_runs`) in a session of its own, and commit. Run when
    the app starts, every `SWEEP_EVERY` while it runs (`sweep_periodically`) and at the start of
    each cron job, so a run orphaned by a crash and a quick restart (still fresh when the restart
    swept) is ended once it passes `STALE_RUN_AFTER`, with no later restart needed: a credit memo
    run (no subject key) is otherwise swept only when its deal asks for a new memo."""
    async with get_sessionmaker()() as session:
        failed = await fail_stale_runs(session)
        await session.commit()
    return failed


SWEEP_EVERY = HEARTBEAT_EVERY


async def sweep_periodically(every: timedelta = SWEEP_EVERY) -> None:
    """`sweep_orphaned_runs` every `every`, until cancelled (the FastAPI lifespan). A failed
    sweep is logged and the next one tries again."""
    while True:
        await asyncio.sleep(every.total_seconds())
        try:
            await sweep_orphaned_runs()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Sweeping orphaned agent runs failed; trying again later")


async def close_orphaned_items(session: AsyncSession, run_ids: Iterable[uuid.UUID]) -> int:
    """Close the PENDING approval items of these FAILED runs as REJECTED, with no reviewer and
    `ORPHANED_ITEM_NOTE`, each audited as `approval.resolved`. A failed run never resumes, so
    approving its item would apply nothing; closing it also keeps it from sitting beside a new
    proposal for the same subject. An item a reviewer holds at that moment is left to them (the
    approve check refuses it). The caller commits. Returns how many it closed."""
    ids = list(run_ids)
    if not ids:
        return 0
    items = list(
        await session.scalars(
            select(ApprovalItem)
            .where(
                ApprovalItem.agent_run_id.in_(ids),
                ApprovalItem.status == ApprovalStatus.PENDING,
            )
            .with_for_update(skip_locked=True)
        )
    )
    for item in items:
        item.status = ApprovalStatus.REJECTED
        item.review_note = ORPHANED_ITEM_NOTE
        item.resolved_at = utcnow()
        await audit.record(
            session,
            action="approval.resolved",
            entity_type="approval_item",
            entity_id=item.id,
            payload={
                "decision": ApprovalStatus.REJECTED.value,
                "action_type": item.action_type.value,
                "edited": False,
                "note": ORPHANED_ITEM_NOTE,
                "orphaned_run_id": str(item.agent_run_id),
                "acknowledged_warnings": [],
            },
        )
    if items:
        await session.flush()
    return len(items)


async def record_apply_failures(session: AsyncSession, run_ids: Iterable[uuid.UUID]) -> int:
    """For these FAILED runs, record `approval.apply_failed` (audited, `APPLY_FAILED_NOTE`) on
    each item a reviewer approved that has no `approval.applied` event: the run failed after the
    decision and before the applier ran (a restart, a failed resume, an applier that raised), so
    the approved change was never made. The card then says so (`outcomes.describe`) and the
    governance metrics count it apart from clean approvals. Once per item. The caller commits.
    Returns how many it recorded."""
    ids = list(run_ids)
    if not ids:
        return 0
    items = list(
        await session.scalars(
            select(ApprovalItem)
            .where(ApprovalItem.agent_run_id.in_(ids), ApprovalItem.status.in_(APPROVED_STATUSES))
            .order_by(ApprovalItem.id)
            .with_for_update()
        )
    )
    if not items:
        return 0
    done = set(
        await session.scalars(
            select(AuditEvent.entity_id).where(
                AuditEvent.action.in_([APPLIED_EVENT, APPLY_FAILED_EVENT]),
                AuditEvent.entity_type == "approval_item",
                AuditEvent.entity_id.in_([str(i.id) for i in items]),
            )
        )
    )
    missed = [i for i in items if str(i.id) not in done]
    for item in missed:
        await audit.record(
            session,
            action=APPLY_FAILED_EVENT,
            entity_type="approval_item",
            entity_id=item.id,
            payload={
                "action_type": item.action_type.value,
                "decision": item.status.value,
                "failed_run_id": str(item.agent_run_id),
                "note": APPLY_FAILED_NOTE,
            },
        )
    if missed:
        await session.flush()
    return len(missed)


async def _close_items_if_failed(run_id: uuid.UUID) -> None:
    """After `execute`: when the run ended FAILED (here, or swept while this process drove it),
    close any item it left PENDING (`close_orphaned_items`) and record any approved item it never
    applied (`record_apply_failures`)."""
    async with get_sessionmaker()() as session:
        run = await session.get(AgentRun, run_id)
        if run is None or run.status != AgentRunStatus.FAILED:
            return
        closed = await close_orphaned_items(session, [run_id])
        missed = await record_apply_failures(session, [run_id])
        if closed or missed:
            await session.commit()


async def touch(run_ids: Iterable[uuid.UUID]) -> None:
    """Mark these runs, where still RUNNING, as alive now (their `updated_at`), so the orphan sweep
    (`fail_stale_runs`) leaves them alone."""
    ids = list(run_ids)
    if not ids:
        return
    async with get_sessionmaker()() as session:
        await session.execute(
            sql_update(AgentRun)
            .where(AgentRun.id.in_(ids), AgentRun.status == AgentRunStatus.RUNNING)
            .values(updated_at=utcnow())
        )
        await session.commit()


@contextlib.asynccontextmanager
async def keep_alive(
    run_ids: Iterable[uuid.UUID], every: timedelta = HEARTBEAT_EVERY
) -> AsyncIterator[None]:
    """While the block runs, touch these runs every `every`: a run this process will still drive
    (queued behind others, or inside a slow model call) is live, not orphaned."""
    ids = list(run_ids)

    async def beat() -> None:
        while True:
            await asyncio.sleep(every.total_seconds())
            try:
                await touch(ids)
            except Exception:  # a missed beat only risks a later sweep; never stop the work
                logger.exception("Could not touch agent runs %s", ids)

    task = asyncio.create_task(beat()) if ids else None
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def _claim(run_id: uuid.UUID) -> tuple[AgentRunStatus | None, str | None]:
    """Take the run for `execute`: under the row lock, a RUNNING run is touched (so the sweep
    skips it) and RUNNING is returned. A run that is no longer RUNNING (the orphan sweep failed it
    while it was queued) is left as it is and its status returned; None when there is no run.
    Also returns the run's agent, for its log lines."""
    async with get_sessionmaker()() as session:
        run = await session.get(AgentRun, run_id, with_for_update=True)
        if run is None:
            return None, None
        if run.status != AgentRunStatus.RUNNING:
            return run.status, run.agent_name
        run.updated_at = utcnow()
        agent_name = run.agent_name
        await session.commit()
        return AgentRunStatus.RUNNING, agent_name


async def _flush(
    run_id: uuid.UUID,
    tracer: Tracer,
    status: AgentRunStatus | None = None,
    result: dict[str, Any] | None = None,
) -> AgentRunStatus:
    """Write the tracer's events, and `status` and `result` if given. Returns the run's status
    as committed: FAILED, not `status`, when the run had already failed elsewhere."""
    # Taken off the tracer only once committed, so a failed write loses no events.
    pending = len(tracer.events)
    events = tracer.events[:pending]
    async with get_sessionmaker()() as session:
        run = await session.get(AgentRun, run_id, with_for_update=True)
        assert run is not None
        if run.status == AgentRunStatus.FAILED and status not in (None, AgentRunStatus.FAILED):
            # Failed elsewhere while this process drove it (the orphan sweep): it stays FAILED,
            # so a run shown as failed never comes back to life.
            note = Tracer()
            note.add(
                "error",
                error="AlreadyFailed",
                message=f"Finished as {status.value} after it was marked failed; kept failed",
            )
            events += note.drain()
            status, result = None, None
        if events:
            run.trace = [*run.trace, *events]  # reassign so SQLAlchemy sees the change
        if result is not None:
            run.result = result
        if status is not None:
            run.status = status
            if status in TERMINAL:
                run.finished_at = utcnow()
        kept = run.status
        await session.commit()
    del tracer.events[:pending]
    return kept


async def _context(run_id: uuid.UUID, tracer: Tracer) -> AgentContext:
    """The context a run's nodes see. Builds the LLM provider, so it can raise."""
    async with get_sessionmaker()() as session:
        run = await session.get(AgentRun, run_id)
        assert run is not None
        return AgentContext(
            run_id=run.id,
            thread_id=run.thread_id,
            agent_name=run.agent_name,
            user_id=run.triggered_by_id,
            llm=get_llm(),
            tracer=tracer,
        )


async def _drive(
    run_id: uuid.UUID, ctx: AgentContext, graph_input: dict[str, Any] | Command[Any]
) -> tuple[AgentRunStatus, dict[str, Any] | None]:
    """Stream the graph until it ends or pauses; return the run's new status and its `result`."""
    graph = compiled_graph(ctx.agent_name)
    config = {"configurable": {"thread_id": ctx.thread_id}}
    last = time.perf_counter()
    async for chunk in graph.astream(graph_input, config, stream_mode="updates"):
        for node, update in chunk.items():
            now = time.perf_counter()
            if node == "__interrupt__":
                for intr in update:
                    ctx.tracer.add("interrupt", **dict(intr.value))
            else:
                ctx.tracer.add("node", node=node, ms=int((now - last) * 1000))
            last = now
        await _flush(run_id, ctx.tracer)
    snapshot = await graph.aget_state(config)
    # A graph may publish what it produced (a briefing, a draft memo) under `result`.
    result = snapshot.values.get("result")
    if snapshot.next:
        return AgentRunStatus.AWAITING_APPROVAL, result
    decisions = [a.get("decision") for a in (snapshot.values.get("approvals") or {}).values()]
    rejected = bool(decisions) and not any(d in APPROVED for d in decisions)
    return (AgentRunStatus.REJECTED if rejected else AgentRunStatus.COMPLETED), result


async def execute(run_id: uuid.UUID, graph_input: dict[str, Any] | Command[Any]) -> AgentRunStatus:
    """Run (or resume) a graph until it finishes or pauses at an interrupt.

    Every failure, building the LLM provider and compiling the graph included, ends the run
    FAILED with an `error` trace event, so a run never stays RUNNING. A run that is no longer
    RUNNING when its turn comes (failed by the orphan sweep while queued) is not run: its status
    is returned as it is. Never raises, so a caller driving a queue of runs carries on."""
    try:
        claimed, graph = await _claim(run_id)
    except Exception:  # left RUNNING: the orphan sweep ends it once it goes stale
        logger.exception("Could not claim agent run %s", run_id)
        return AgentRunStatus.FAILED
    if claimed != AgentRunStatus.RUNNING:
        return claimed or AgentRunStatus.FAILED
    if not isinstance(graph_input, Command):
        log_event(logger, logging.INFO, "agent_run.started", run_id=str(run_id), graph=graph)
    started = time.perf_counter()
    tracer = Tracer()
    status = AgentRunStatus.RUNNING
    result: dict[str, Any] | None = None
    error: Exception | None = None
    async with keep_alive([run_id]):
        try:
            ctx = await _context(run_id, tracer)
            token = set_context(ctx)
            try:
                status, result = await _drive(run_id, ctx, graph_input)
            finally:
                reset_context(token)
        except Exception as e:
            tracer.add("error", error=type(e).__name__, message=safe_text(str(e), 500))
            status = AgentRunStatus.FAILED
            error = e
    try:
        # What the run is now, which the log line reports: FAILED if it failed elsewhere meanwhile.
        status = await _flush(run_id, tracer, status, result)
    except Exception as e:
        # e.g. the in-flight index refusing AWAITING_APPROVAL: end the run FAILED instead.
        logger.exception("Could not record the end of agent run %s", run_id)
        tracer.add("error", error=type(e).__name__, message=safe_text(str(e), 500))
        try:
            await _flush(run_id, tracer, AgentRunStatus.FAILED)
        except Exception:
            logger.exception("Could not mark agent run %s failed", run_id)
        status = AgentRunStatus.FAILED
        error = error or e
    try:
        await _close_items_if_failed(run_id)
    except Exception:  # left PENDING: the approve check still refuses it
        logger.exception("Could not close the approval items of agent run %s", run_id)
    _log_end(run_id, graph, status, error, started)
    return status


_END_EVENTS = {
    AgentRunStatus.AWAITING_APPROVAL: "agent_run.interrupted",
    AgentRunStatus.COMPLETED: "agent_run.completed",
    AgentRunStatus.REJECTED: "agent_run.rejected",
    AgentRunStatus.FAILED: "agent_run.failed",
}


def _log_end(
    run_id: uuid.UUID,
    graph: str | None,
    status: AgentRunStatus,
    error: Exception | None,
    started: float,
) -> None:
    """How `execute` left the run: ids, the status and the time only (never results or trace)."""
    fields: dict[str, Any] = {
        "run_id": str(run_id),
        "graph": graph,
        "ms": int((time.perf_counter() - started) * 1000),
    }
    if status == AgentRunStatus.FAILED:
        if error is not None:
            fields |= error_fields(error)
        else:  # it finished, but had been marked failed meanwhile (`_flush`)
            fields |= {"error_type": "AlreadyFailed", "error": "Marked failed while it ran"}
        log_event(logger, logging.WARNING, "agent_run.failed", **fields)
    else:
        log_event(logger, logging.INFO, _END_EVENTS.get(status, "agent_run.ended"), **fields)


async def resume(
    run_id: uuid.UUID, *, decision: str, payload: dict[str, Any], reviewer_id: uuid.UUID
) -> AgentRunStatus:
    """Resume a paused run with a reviewer's decision. Only the approvals API calls this."""
    tracer = Tracer()
    tracer.add("resume", decision=decision, reviewer_id=str(reviewer_id))
    if await _flush(run_id, tracer, AgentRunStatus.RUNNING) != AgentRunStatus.RUNNING:
        # Failed elsewhere meanwhile (the orphan sweep): it stays failed and is not run.
        log_event(
            logger,
            logging.WARNING,
            "agent_run.resume_refused",
            run_id=str(run_id),
            decision=decision,
            reviewer_id=str(reviewer_id),
            status=AgentRunStatus.FAILED.value,
        )
        return AgentRunStatus.FAILED
    log_event(
        logger,
        logging.INFO,
        "agent_run.resumed",
        run_id=str(run_id),
        decision=decision,
        reviewer_id=str(reviewer_id),
    )
    return await execute(run_id, Command(resume={"decision": decision, "payload": payload}))
