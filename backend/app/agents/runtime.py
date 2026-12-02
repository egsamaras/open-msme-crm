"""Runs agent graphs: creates the AgentRun, streams node updates into its trace, records
interrupts, and resumes threads after a reviewer's decision (SPEC 4.1, rules 1 and 7)."""

import time
import uuid
from collections.abc import Callable
from typing import Any

from langgraph.graph import StateGraph
from langgraph.types import Command
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import cards
from app.agents.cards import AgentCard
from app.agents.checkpointer import get_checkpointer
from app.agents.context import AgentContext, Tracer, reset_context, set_context
from app.agents.hitl import APPROVED, approval_actions
from app.agents.llm import get_llm
from app.db.session import get_sessionmaker
from app.models import AgentRun
from app.models.base import utcnow
from app.models.enums import AgentRunStatus
from app.services import agent_controls
from app.services.agent_controls import GLOBAL, AgentPaused

GraphFactory = Callable[[], StateGraph[Any]]
_REGISTRY: dict[str, GraphFactory] = {}
_COMPILED: dict[tuple[str, int], Any] = {}
# Agents a graph starts as child runs: pausing one of them blocks the graph too, so it never
# half-runs (a portfolio scan that can't start its reviews doesn't start).
_STARTS: dict[str, tuple[str, ...]] = {}

TERMINAL = {AgentRunStatus.COMPLETED, AgentRunStatus.FAILED, AgentRunStatus.REJECTED}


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
) -> AgentRun:
    """The single place a run starts, so the kill switch is checked here: raises `AgentPaused`
    (503 in the API) while the agent, an agent it starts, or every agent is paused.

    `parent_checked` skips the check for a child run whose parent already passed it for the
    child's agent too (`pause_scopes` lists the agents a graph starts): the parent is a run under
    way, which a pause does not kill, so it finishes starting its children. They then stop at
    their approvals, which can't be applied while the agent is paused."""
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
    )
    session.add(run)
    await session.flush()
    return run


async def _flush(
    run_id: uuid.UUID,
    tracer: Tracer,
    status: AgentRunStatus | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    events = tracer.drain()
    async with get_sessionmaker()() as session:
        run = await session.get(AgentRun, run_id)
        assert run is not None
        if events:
            run.trace = [*run.trace, *events]  # reassign so SQLAlchemy sees the change
        if result is not None:
            run.result = result
        if status is not None:
            run.status = status
            if status in TERMINAL:
                run.finished_at = utcnow()
        await session.commit()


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
    FAILED with an `error` trace event, so a run never stays RUNNING."""
    tracer = Tracer()
    status = AgentRunStatus.RUNNING
    result: dict[str, Any] | None = None
    try:
        ctx = await _context(run_id, tracer)
        token = set_context(ctx)
        try:
            status, result = await _drive(run_id, ctx, graph_input)
        finally:
            reset_context(token)
    except Exception as e:
        tracer.add("error", error=type(e).__name__, message=str(e)[:500])
        status = AgentRunStatus.FAILED
    await _flush(run_id, tracer, status, result)
    return status


async def resume(
    run_id: uuid.UUID, *, decision: str, payload: dict[str, Any], reviewer_id: uuid.UUID
) -> AgentRunStatus:
    """Resume a paused run with a reviewer's decision. Only the approvals API calls this."""
    tracer = Tracer()
    tracer.add("resume", decision=decision, reviewer_id=str(reviewer_id))
    await _flush(run_id, tracer, AgentRunStatus.RUNNING)
    return await execute(run_id, Command(resume={"decision": decision, "payload": payload}))
