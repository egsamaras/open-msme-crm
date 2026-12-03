"""Changes a person asks for, each approved by a second person (SPEC 4.1, rule 1).

Thin routes: `app/services/proposals.py` checks the request and starts the `proposal` graph
(`app/agents/graphs/proposal.py`), which drafts the rationale and proposes the change for
approval. The id is in the path, so `tests/test_access.py` sees every route.
"""

import uuid
from datetime import timedelta

from fastapi import APIRouter, BackgroundTasks, HTTPException, status
from pydantic import BaseModel

from app.agents import runtime
from app.api.deps import CurrentUser, SessionDep
from app.core.config import get_settings
from app.models import User
from app.models.enums import ActionType
from app.schemas.agents import (
    AgentRunSummary,
    ClearKybFlagIn,
    CovenantWaiverIn,
    PrepTaskIn,
    PrepTaskRequest,
    ResolveScreeningHitIn,
    WatchlistExitIn,
    WatchlistIn,
)
from app.services import proposals

router = APIRouter(tags=["proposals"])


@router.post(
    "/api/accounts/{company_id}/proposals/clear-kyb-flag",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a KYB flag to be cleared",
)
async def propose_clear_kyb_flag(
    company_id: uuid.UUID,
    body: ClearKybFlagIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for a flagged account's KYB flag to be cleared. The account's RM, compliance or an
    admin may ask; a compliance officer or admin other than the requester approves. The status
    it goes to (Verified, or Pending renewal if a key document is close to expiry) is worked out
    from the documents in force, not chosen."""
    return await _start(session, user, background, ActionType.CLEAR_KYB_FLAG, company_id, body)


@router.post(
    "/api/screening-results/{result_id}/proposal",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a screening match decision",
)
async def propose_screening_decision(
    result_id: uuid.UUID,
    body: ResolveScreeningHitIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for a possible screening match to be recorded as a true match or a false positive.
    A compliance officer or admin asks; another compliance officer or admin approves. Hidden
    from RMs, like every screening detail."""
    return await _start(
        session, user, background, ActionType.RESOLVE_SCREENING_HIT, result_id, body
    )


@router.post(
    "/api/covenant-tests/{test_id}/waiver-proposal",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a covenant waiver",
)
async def propose_covenant_waiver(
    test_id: uuid.UUID,
    body: CovenantWaiverIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for a breached covenant test to be waived until a date (after today, at most
    COVENANT_WAIVER_MAX_DAYS ahead). The waiver covers this test and the covenant's later breached
    tests up to that day. The account's RM, a credit officer or an admin may ask; a credit officer
    or admin other than the requester approves, and may only shorten it."""
    today = proposals.today()
    longest = today + timedelta(days=get_settings().covenant_waiver_max_days)
    if not today < body.valid_until <= longest:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"The waiver must end after today and no later than {longest.isoformat()}.",
        )
    return await _start(
        session, user, background, ActionType.REQUEST_COVENANT_WAIVER, test_id, body
    )


@router.post(
    "/api/accounts/{company_id}/proposals/watchlist",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for an account to go on the watchlist",
)
async def propose_watchlist(
    company_id: uuid.UUID,
    body: WatchlistIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for the account to go on the watchlist (WATCH or REMEDIAL) with an action plan and a
    next review date. The account's RM, a credit officer or an admin may ask; a credit officer or
    admin other than the requester approves, and may change the level, plan and date."""
    today = proposals.today()
    if not today < body.review_date <= today + timedelta(days=proposals.WATCH_REVIEW_MAX_DAYS):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "The next review must be after today and within a year.",
        )
    return await _start(session, user, background, ActionType.PLACE_ON_WATCHLIST, company_id, body)


@router.post(
    "/api/accounts/{company_id}/proposals/watchlist-exit",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for an account to come off the watchlist",
)
async def propose_watchlist_exit(
    company_id: uuid.UUID,
    body: WatchlistExitIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for the account to come off the watchlist. Refused while a high or critical alert is
    open or a covenant's latest test is breached and not waived. The account's RM, a credit
    officer or an admin may ask; a credit officer or admin other than the requester approves."""
    return await _start(
        session, user, background, ActionType.REMOVE_FROM_WATCHLIST, company_id, body
    )


@router.post(
    "/api/facilities/{facility_id}/proposals/renewal-task",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a renewal preparation task",
)
async def propose_renewal_task(
    facility_id: uuid.UUID,
    body: PrepTaskIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for a task to prepare the renewal pack of a facility maturing within
    RENEWAL_WINDOW_DAYS. The title, due date (14 days before maturity) and assignee (the account's
    RM) are fixed. Once per facility and maturity date. The account's RM, a credit officer or an
    admin may ask; the account's RM or an admin approves, as for other tasks."""
    request = PrepTaskRequest(kind="MATURITY", note=body.note)
    return await _start(session, user, background, ActionType.CREATE_TASK, facility_id, request)


@router.post(
    "/api/accounts/{company_id}/proposals/review-task",
    response_model=AgentRunSummary,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask for a credit review preparation task",
)
async def propose_review_task(
    company_id: uuid.UUID,
    body: PrepTaskIn,
    background: BackgroundTasks,
    session: SessionDep,
    user: CurrentUser,
) -> AgentRunSummary:
    """Ask for a task to prepare the annual credit review falling within
    CREDIT_REVIEW_WINDOW_DAYS. Once per account and review date. Who asks and approves as for the
    renewal task."""
    request = PrepTaskRequest(kind="ANNUAL_REVIEW", note=body.note)
    return await _start(session, user, background, ActionType.CREATE_TASK, company_id, request)


async def _start(
    session: SessionDep,
    user: User,
    background: BackgroundTasks,
    action: ActionType,
    target_id: uuid.UUID,
    body: BaseModel,
) -> AgentRunSummary:
    run = await proposals.start(session, user, action, target_id, body)
    await session.commit()
    company_id = run.company_id
    assert company_id is not None
    background.add_task(
        runtime.execute, run.id, proposals.graph_input(action, target_id, company_id, body)
    )
    company_name = (await proposals.company_name(session, company_id)) or None
    return AgentRunSummary(
        id=run.id,
        thread_id=run.thread_id,
        agent_name=run.agent_name,
        status=run.status,
        company_id=run.company_id,
        company_name=company_name,
        deal_id=None,
        triggered_by_name=user.full_name,
        created_at=run.created_at,
        finished_at=None,
    )
