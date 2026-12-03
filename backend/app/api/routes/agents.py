import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import aliased
from sse_starlette.sse import EventSourceResponse

from app.agents import register, runtime
from app.agents.actions import edit_error, payload_schema
from app.api.deps import CurrentUser, SessionDep, require_roles
from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models import (
    AgentControl,
    AgentRun,
    ApprovalItem,
    AuditEvent,
    Company,
    OutboxMessage,
    User,
)
from app.models.base import utcnow
from app.models.enums import AgentRunStatus, ApprovalStatus, OutboxStatus, Role
from app.schemas.agents import (
    AgentControlIn,
    AgentControlOut,
    AgentRegisterOut,
    AgentRunDetail,
    AgentRunSummary,
    ApprovalCount,
    ApprovalOut,
    AuditEventOut,
    GuardWarning,
    ModelFingerprint,
    OutboxMessageOut,
    ResolveIn,
    SuggestedReviewer,
)
from app.services import agent_controls, audit, governance, outcomes
from app.services.access import account_or_404, visible_accounts, visible_runs
from app.services.agent_controls import GLOBAL, NotPaused
from app.services.approvals import (
    is_four_eyes,
    required_roles,
    review_blocker,
    reviewer_role,
    suggest_reviewer,
)
from app.services.preconditions import approve_blocker, approve_blockers
from app.services.proposals import AGENT as PROPOSAL_AGENT
from app.services.records import describe_records
from app.services.wording import count

router = APIRouter(tags=["agents"])

Initiator = aliased(User)
Reviewer = aliased(User)
Trigger = aliased(User)


# ---------- helpers ----------


def _run_summary(
    run: AgentRun, company_name: str | None, trigger_name: str | None
) -> AgentRunSummary:
    return AgentRunSummary(
        id=run.id,
        thread_id=run.thread_id,
        agent_name=run.agent_name,
        status=run.status,
        company_id=run.company_id,
        company_name=company_name,
        deal_id=run.deal_id,
        parent_run_id=run.parent_run_id,
        triggered_by_name=trigger_name,
        created_at=run.created_at,
        finished_at=run.finished_at,
    )


def _approvals_query() -> Any:
    return (
        select(
            ApprovalItem,
            AgentRun,
            Company.trading_name,
            Company.rm_id,
            Initiator.full_name,
            Reviewer.full_name,
            Trigger.full_name,
        )
        .join(AgentRun, AgentRun.id == ApprovalItem.agent_run_id)
        .outerjoin(Company, Company.id == AgentRun.company_id)
        .outerjoin(Initiator, Initiator.id == ApprovalItem.initiator_id)
        .outerjoin(Reviewer, Reviewer.id == ApprovalItem.reviewer_id)
        .outerjoin(Trigger, Trigger.id == AgentRun.triggered_by_id)
    )


def model_fingerprint(trace: list[dict[str, Any]]) -> ModelFingerprint | None:
    """From the run's latest `llm` trace event (already loaded with the run: no extra query)."""
    event = next((e for e in reversed(trace) if e.get("type") == "llm"), None)
    if event is None:
        return None
    return ModelFingerprint(
        provider=str(event.get("provider", "")),
        model=event.get("model"),
        prompt_id=event.get("prompt_id"),
        prompt_version=event.get("prompt_version"),
        prompt_hash=event.get("prompt_hash"),
    )


def guard_warnings(trace: list[dict[str, Any]]) -> list[GuardWarning]:
    """Every non-blocking guard finding in the run's trace (loaded with the run: no extra query).
    A blocking one never gets here: it fails the run before anything is proposed."""
    return [
        GuardWarning(
            guard=str(e.get("guard")), field=str(f.get("field")), reason=str(f.get("reason"))
        )
        for e in trace
        if e.get("type") == "guard" and not e.get("passed", True) and not e.get("blocking")
        for f in e.get("findings") or []
    ]


async def _approvals_out(session: SessionDep, rows: list[Any], user: User) -> list[ApprovalOut]:
    """Build the cards with a fixed number of queries, however many rows there are."""
    decided = [r[0].id for r in rows if r[0].status != ApprovalStatus.PENDING]
    results = await outcomes.applied_results(session, decided)
    holders = await outcomes.task_holders(
        session, {t for result in results.values() for t in outcomes.task_ids(result)}
    )
    blockers = {r[0].id: review_blocker(r[0], user) for r in rows}
    stale = await approve_blockers(session, [r[0] for r in rows])
    # The hand-off hint feeds the persona switch, so it exists only in development.
    hint = any(r[0].status == ApprovalStatus.PENDING and blockers[r[0].id] for r in rows)
    staff = list(await session.scalars(select(User))) if hint and get_settings().is_dev else []

    out = []
    for item, run, company_name, rm_id, initiator, reviewer, trigger in rows:
        blocker = blockers[item.id]
        suggested = (
            suggest_reviewer(item, run, rm_id, user, staff)
            if staff and blocker and item.status == ApprovalStatus.PENDING
            else None
        )
        result = results.get(item.id)
        out.append(
            ApprovalOut(
                id=item.id,
                action_type=item.action_type,
                status=item.status,
                proposed_payload=item.proposed_payload,
                edited_payload=item.edited_payload,
                company_id=run.company_id,
                company_name=company_name,
                initiator_id=item.initiator_id,
                initiator_name=initiator,
                reviewer_name=reviewer,
                review_note=item.review_note,
                created_at=item.created_at,
                resolved_at=item.resolved_at,
                required_roles=sorted(required_roles(item)),
                four_eyes=is_four_eyes(item),
                can_review=blocker is None,
                review_blocker=blocker,
                reviewer_role=reviewer_role(item),
                suggested_reviewer=(
                    SuggestedReviewer(
                        id=suggested.id, full_name=suggested.full_name, role=suggested.role
                    )
                    if suggested
                    else None
                ),
                outcome=outcomes.describe(
                    item.action_type, item.status, result, reviewer_name=reviewer, holders=holders
                ),
                outbox_message_id=outcomes.outbox_message_id(item.action_type, result),
                run=_run_summary(run, company_name, trigger),
                model_fingerprint=model_fingerprint(run.trace),
                guard_warnings=guard_warnings(run.trace),
                edits=governance.payload_edits(
                    item.action_type, item.proposed_payload, item.edited_payload
                ),
                origin=origin(run),
                approve_blocker=stale.get(item.id),
            )
        )
    return out


def origin(run: AgentRun) -> Literal["PERSON", "SYSTEM", "AGENT"]:
    """Who asked for a proposal: a person (they started the proposal graph themselves), a
    scheduled check (through the proposal graph), or an agent of its own accord."""
    if run.agent_name != PROPOSAL_AGENT:
        return "AGENT"
    if run.parent_run_id is None and run.triggered_by_id is not None:
        return "PERSON"
    return "SYSTEM"


async def _load_approval(session: SessionDep, approval_id: uuid.UUID, user: User) -> ApprovalOut:
    row = (
        await session.execute(
            _approvals_query().where(ApprovalItem.id == approval_id, visible_runs(user))
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such approval item")
    return (await _approvals_out(session, [row], user))[0]


# ---------- approvals ----------


@router.get(
    "/api/approvals", response_model=list[ApprovalOut], summary="List approval items you can see"
)
async def list_approvals(
    session: SessionDep,
    user: CurrentUser,
    state: str = Query(default="pending", pattern="^(pending|resolved|all)$"),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[ApprovalOut]:
    stmt = (
        _approvals_query()
        .where(visible_runs(user))
        .order_by(ApprovalItem.created_at.desc())
        .limit(limit)
    )
    if state == "pending":
        stmt = stmt.where(ApprovalItem.status == ApprovalStatus.PENDING)
    elif state == "resolved":
        stmt = stmt.where(ApprovalItem.status != ApprovalStatus.PENDING)
    rows = list((await session.execute(stmt)).all())
    return await _approvals_out(session, rows, user)


@router.get(
    "/api/approvals/count", response_model=ApprovalCount, summary="Count pending approval items"
)
async def count_approvals(session: SessionDep, user: CurrentUser) -> ApprovalCount:
    pending = list(
        await session.scalars(
            select(ApprovalItem)
            .join(AgentRun, AgentRun.id == ApprovalItem.agent_run_id)
            .where(ApprovalItem.status == ApprovalStatus.PENDING, visible_runs(user))
        )
    )
    return ApprovalCount(
        pending_for_me=sum(1 for i in pending if review_blocker(i, user) is None),
        pending_total=len(pending),
    )


@router.get(
    "/api/approvals/{approval_id}", response_model=ApprovalOut, summary="Get one approval item"
)
async def get_approval(
    approval_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> ApprovalOut:
    return await _load_approval(session, approval_id, user)


@router.post(
    "/api/approvals/{approval_id}/resolve",
    response_model=ApprovalOut,
    summary="Approve, edit-and-approve or reject a proposal",
)
async def resolve_approval(
    approval_id: uuid.UUID, body: ResolveIn, session: SessionDep, user: CurrentUser
) -> ApprovalOut:
    """Record the decision and resume the paused agent run, which applies the action (or not).

    - `APPROVE` with a `payload` that differs from the proposal is recorded as edited and
      approved; only the fields the action allows may change (422 otherwise).
    - `REJECT` needs a `note` saying why (422 without one). Rejecting always works.
    - 403 when you may not review it: the wrong role, or you started the run and the action
      is four-eyes.
    - 409 when it is already resolved; when approving and the item is stale (the card's
      `approve_blocker`); when approving while the agent is paused; and when approving a draft
      with guard warnings without `acknowledge_warnings` set.
    """
    # Lock the row so two reviewers can't both resolve it.
    locked = (
        await session.execute(
            select(ApprovalItem, AgentRun.trace, AgentRun.agent_name)
            .join(AgentRun, AgentRun.id == ApprovalItem.agent_run_id)
            .where(ApprovalItem.id == approval_id, visible_runs(user))
            .with_for_update(of=ApprovalItem)
        )
    ).first()
    if locked is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such approval item")
    item, trace, agent_name = locked
    if item.status != ApprovalStatus.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, "This item has already been resolved")
    blocker = review_blocker(item, user)
    if blocker:
        raise HTTPException(status.HTTP_403_FORBIDDEN, blocker)
    # Applying resumes the graph, so a paused agent's item can only be rejected for now.
    if body.decision == "APPROVE":
        control = agent_controls.blocker(await agent_controls.active(session), (GLOBAL, agent_name))
        if control is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"Agent paused. {agent_controls.message(control)}. You can reject it now, or "
                "approve it once the agent is resumed.",
            )

    if body.decision == "APPROVE":
        # A check on an editable field (a watchlist entry's review date) judges the edit.
        stale = await approve_blocker(session, item, edited=body.payload)
        if stale:
            raise HTTPException(status.HTTP_409_CONFLICT, stale)

    warnings = guard_warnings(trace)
    if body.decision == "APPROVE" and warnings and not body.acknowledge_warnings:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"The draft has {count(len(warnings), 'guard warning')}: read them, then approve "
            "with acknowledge_warnings set",
        )

    final = item.proposed_payload
    if body.decision == "REJECT":
        if not (body.note and body.note.strip()):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say why you're rejecting")
        new_status = ApprovalStatus.REJECTED
    else:
        new_status = ApprovalStatus.APPROVED
        if body.payload is not None:
            try:
                edited = payload_schema(item.action_type).model_validate(body.payload)
            except ValidationError as e:
                raise HTTPException(
                    status.HTTP_422_UNPROCESSABLE_CONTENT,
                    f"Edited payload is not valid: {e.errors()[0]['msg']}",
                ) from e
            edited_json = edited.model_dump(mode="json")
            error = await edit_error(session, item.action_type, item.proposed_payload, edited_json)
            if error:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error)
            if edited_json != item.proposed_payload:
                item.edited_payload = edited_json
                final = edited_json
                new_status = ApprovalStatus.EDITED_AND_APPROVED

    item.status = new_status
    item.reviewer_id = user.id
    item.review_note = body.note
    item.resolved_at = utcnow()
    await audit.record(
        session,
        action="approval.resolved",
        entity_type="approval_item",
        entity_id=item.id,
        payload={
            "decision": new_status.value,
            "action_type": item.action_type.value,
            "edited": item.edited_payload is not None,
            "note": body.note,
            "acknowledged_warnings": (
                [w.model_dump() for w in warnings] if new_status != ApprovalStatus.REJECTED else []
            ),
        },
        actor_user_id=user.id,
    )
    run_id = item.agent_run_id
    # The run leaves AWAITING_APPROVAL in the same transaction as the decision. If the resume
    # below never starts (a failed write, a stopped process), the run is a RUNNING orphan that
    # `runtime.fail_stale_runs` ends once it is `STALE_RUN_AFTER` old (the app's periodic sweep,
    # a cron job's, or the next start for its subject or deal), freeing its subject; left
    # AWAITING_APPROVAL with no PENDING item, nothing would ever free it (`INFLIGHT_INDEX`).
    await session.execute(
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == AgentRunStatus.AWAITING_APPROVAL)
        .values(status=AgentRunStatus.RUNNING, updated_at=utcnow())
    )
    await session.commit()

    await runtime.resume(run_id, decision=new_status.value, payload=final, reviewer_id=user.id)
    session.expire_all()
    await session.refresh(user)
    # Access was checked under the row lock; the answer stands even if the account moved since.
    row = (await session.execute(_approvals_query().where(ApprovalItem.id == approval_id))).one()
    return (await _approvals_out(session, [row], user))[0]


# ---------- outbox ----------


@router.get("/api/outbox", response_model=list[OutboxMessageOut])
async def list_outbox(
    session: SessionDep,
    user: CurrentUser,
    company_id: uuid.UUID | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[OutboxMessageOut]:
    """Simulated emails on accounts you can see, newest first. Nothing here was really sent."""
    stmt = (
        select(OutboxMessage, Company.trading_name)
        .outerjoin(Company, Company.id == OutboxMessage.company_id)
        .where(
            OutboxMessage.status == OutboxStatus.SIMULATED,
            visible_accounts(user, OutboxMessage.company_id),
        )
        .order_by(OutboxMessage.created_at.desc(), OutboxMessage.id)
        .limit(limit)
    )
    if company_id:
        stmt = stmt.where(OutboxMessage.company_id == company_id)
    return [
        OutboxMessageOut(
            id=m.id,
            company_id=m.company_id,
            company_name=name,
            recipient=m.to_address,
            subject=m.subject,
            body=m.body,
            status=m.status,
            created_at=m.created_at,
            approval_item_id=m.approval_item_id,
        )
        for m, name in (await session.execute(stmt)).all()
    ]


# ---------- agent runs ----------


@router.get(
    "/api/agent-runs", response_model=list[AgentRunSummary], summary="List agent runs you can see"
)
async def list_runs(
    session: SessionDep,
    user: CurrentUser,
    company_id: uuid.UUID | None = None,
    parent_run_id: uuid.UUID | None = None,
    agent_name: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[AgentRunSummary]:
    stmt = (
        select(AgentRun, Company.trading_name, Trigger.full_name)
        .outerjoin(Company, Company.id == AgentRun.company_id)
        .outerjoin(Trigger, Trigger.id == AgentRun.triggered_by_id)
        .where(visible_runs(user))
        .order_by(AgentRun.created_at.desc())
        .limit(limit)
    )
    if company_id:
        stmt = stmt.where(AgentRun.company_id == company_id)
    if parent_run_id:
        stmt = stmt.where(AgentRun.parent_run_id == parent_run_id)
    if agent_name:
        stmt = stmt.where(AgentRun.agent_name == agent_name)
    return [_run_summary(r, c, t) for r, c, t in (await session.execute(stmt)).all()]


@router.get(
    "/api/agent-runs/{run_id}",
    response_model=AgentRunDetail,
    summary="Get an agent run with its trace",
)
async def get_run(run_id: uuid.UUID, session: SessionDep, user: CurrentUser) -> AgentRunDetail:
    row = (
        await session.execute(
            select(AgentRun, Company.trading_name, Trigger.full_name)
            .outerjoin(Company, Company.id == AgentRun.company_id)
            .outerjoin(Trigger, Trigger.id == AgentRun.triggered_by_id)
            .where(AgentRun.id == run_id, visible_runs(user))
        )
    ).first()
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent run")
    run, company_name, trigger = row
    # Only citations the check accepted: a rejected id may name a record of another account.
    # A repaired attempt's answer was thrown away, so its citations are not records it used.
    cited = {
        uuid.UUID(c)
        for e in run.trace
        if e.get("type") == "llm" and e.get("outcome") != "repaired"
        for c in set(e.get("cited", [])) - set(e.get("rejected_citations", []))
    }
    approval_ids = list(
        await session.scalars(select(ApprovalItem.id).where(ApprovalItem.agent_run_id == run.id))
    )
    return AgentRunDetail(
        **_run_summary(run, company_name, trigger).model_dump(),
        trace=run.trace,
        result=run.result,
        cited_records=await describe_records(session, cited),
        approval_ids=approval_ids,
    )


@router.get(
    "/api/agent-runs/{run_id}/stream",
    response_class=EventSourceResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
    summary="Stream an agent run's trace as Server-Sent Events",
)
async def stream_run(
    run_id: uuid.UUID, request: Request, session: SessionDep, user: CurrentUser
) -> EventSourceResponse:
    """Server-Sent Events. `trace` events carry each trace event as it is written (JSON). The
    stream ends with one `status` event (`{"status": ...}`) once the run waits for approval or
    has finished, or with an `error` event if you lose access to the run meanwhile. It also
    stops after about 5 minutes; open it again to go on."""
    visible = select(AgentRun.id).where(AgentRun.id == run_id, visible_runs(user))
    if await session.scalar(visible) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent run")
    user_id = user.id
    await session.close()  # don't hold a connection for the life of the stream
    pause = {AgentRunStatus.AWAITING_APPROVAL, *runtime.TERMINAL}

    async def events() -> AsyncIterator[dict[str, str]]:
        sent = 0
        for _ in range(1200):  # stop after ~5 minutes regardless
            async with get_sessionmaker()() as s:
                # Check access on every poll: the account may change hands, or the user be
                # deactivated, while the stream is open.
                viewer = await s.get(User, user_id)
                run: AgentRun | None = None
                if viewer is not None and viewer.is_active:
                    run = await s.scalar(
                        select(AgentRun).where(AgentRun.id == run_id, visible_runs(viewer))
                    )
            if run is None:
                yield {"event": "error", "data": json.dumps({"detail": "No such agent run"})}
                return
            for event in run.trace[sent:]:
                yield {"event": "trace", "data": json.dumps(event)}
            sent = len(run.trace)
            if run.status in pause:
                yield {"event": "status", "data": json.dumps({"status": run.status.value})}
                return
            if await request.is_disconnected():
                return
            await asyncio.sleep(0.25)

    return EventSourceResponse(events())


# ---------- agent register ----------


@router.get("/api/agents/register", response_model=AgentRegisterOut)
async def agent_register(_: CurrentUser) -> AgentRegisterOut:
    """The model card of every registered agent. Any signed-in user: it holds no customer data."""
    return register.build()


# ---------- kill switch ----------


def _control_out(control: AgentControl, changed_by_name: str | None) -> AgentControlOut:
    return AgentControlOut(
        agent_name=None if control.scope == GLOBAL else control.scope,
        title=agent_controls.title(control.scope),
        paused=control.paused,
        reason=control.reason,
        changed_by_name=changed_by_name,
        changed_at=control.changed_at,
    )


@router.get("/api/agents/controls", response_model=list[AgentControlOut])
async def list_agent_controls(session: SessionDep, _: CurrentUser) -> list[AgentControlOut]:
    """The latest pause or resume of every scope ever paused, the global switch first."""
    rows = await session.execute(
        select(AgentControl, User.full_name).outerjoin(User, User.id == AgentControl.changed_by_id)
    )
    return [
        _control_out(c, name)
        for c, name in sorted(rows.all(), key=lambda r: (r[0].scope != GLOBAL, r[0].scope))
    ]


async def _set_paused(
    session: SessionDep, body: AgentControlIn, user: User, *, paused: bool
) -> AgentControlOut:
    if body.agent_name is not None and body.agent_name not in runtime.registry():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such agent")
    try:
        control = await agent_controls.set_paused(
            session,
            scope=body.agent_name or GLOBAL,
            paused=paused,
            reason=body.reason,
            user_id=user.id,
        )
    except NotPaused as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    await session.commit()
    return _control_out(control, user.full_name)


@router.post("/api/agents/controls/pause", response_model=AgentControlOut)
async def pause_agents(
    body: AgentControlIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.ADMIN))],
) -> AgentControlOut:
    """Kill switch: stop one agent (or, with no agent_name, every agent) from starting new runs
    and from applying approvals. Runs already under way go on to their next approval."""
    return await _set_paused(session, body, user, paused=True)


@router.post("/api/agents/controls/resume", response_model=AgentControlOut)
async def resume_agents(
    body: AgentControlIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.ADMIN))],
) -> AgentControlOut:
    """Lift a pause. Resuming one agent doesn't lift the global pause, and the reverse."""
    return await _set_paused(session, body, user, paused=False)


# ---------- development: demo agent ----------


@router.post(
    "/api/dev/agents/demo-followup/{company_id}",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_demo_followup(
    company_id: uuid.UUID,
    background: BackgroundTasks,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.RM))],
) -> AgentRunSummary:
    """Development only: run the demo agent, which proposes one follow-up task for approval."""
    if not get_settings().is_dev:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    company = await account_or_404(session, company_id, user)
    run = await runtime.create_run(
        session, agent_name="demo_followup", user_id=user.id, company_id=company_id
    )
    await audit.record(
        session,
        action="agent.started",
        entity_type="agent_run",
        entity_id=run.id,
        payload={"agent": run.agent_name, "company_id": str(company_id)},
        actor_user_id=user.id,
    )
    await session.commit()
    background.add_task(runtime.execute, run.id, {"company_id": str(company_id)})
    return _run_summary(run, company.trading_name, user.full_name)


# ---------- audit trail ----------


@router.get("/api/audit/events", response_model=list[AuditEventOut])
async def list_audit_events(
    session: SessionDep,
    _: Annotated[User, Depends(require_roles(Role.COMPLIANCE))],
    before_seq: int | None = None,
    limit: int = Query(default=100, ge=1, le=500),
) -> list[AuditEventOut]:
    stmt = (
        select(AuditEvent, User.full_name)
        .outerjoin(User, User.id == AuditEvent.actor_user_id)
        .order_by(AuditEvent.seq.desc())
        .limit(limit)
    )
    if before_seq is not None:
        stmt = stmt.where(AuditEvent.seq < before_seq)
    return [
        AuditEventOut(
            seq=e.seq,
            occurred_at=e.occurred_at,
            actor_name=name,
            actor_agent=e.actor_agent,
            action=e.action,
            entity_type=e.entity_type,
            entity_id=e.entity_id,
            payload=e.payload,
            hash=e.hash,
        )
        for e, name in (await session.execute(stmt)).all()
    ]


@router.get("/api/audit/count")
async def count_audit_events(
    session: SessionDep, _: Annotated[User, Depends(require_roles(Role.COMPLIANCE))]
) -> dict[str, int]:
    return {"total": int(await session.scalar(select(func.count()).select_from(AuditEvent)) or 0)}
