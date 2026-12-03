"""Reviews and renewals due (SPEC 5). The due list, a renewal deal, and the annual review done.

Preparation tasks are asked for through the proposal routes (`api/routes/proposals.py`). Nothing
here renews a facility: a renewal deal goes through the credit memo, the credit officer's decision
and booking like any deal.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select

from app.api.deps import CurrentUser, SessionDep, require_roles
from app.api.routes.accounts import get_account
from app.api.routes.deals import _detail as deal_detail
from app.models import Company, User
from app.models.enums import Role
from app.schemas.crm import (
    AccountDetail,
    CreditReviewIn,
    DealDetail,
    ReviewDueOut,
    WatchlistReviewIn,
)
from app.services import locks, renewals, watchlist
from app.services.access import account_or_404, visible_accounts

router = APIRouter(tags=["renewals"])


@router.get("/api/renewals", response_model=list[ReviewDueOut])
async def list_reviews_due(
    session: SessionDep, user: CurrentUser, company_id: uuid.UUID | None = None
) -> list[ReviewDueOut]:
    """Facilities maturing within RENEWAL_WINDOW_DAYS and annual credit reviews within
    CREDIT_REVIEW_WINDOW_DAYS, overdue included, on the accounts you can see. Soonest first."""
    if company_id is not None:
        companies = [await account_or_404(session, company_id, user)]
    else:
        companies = list(await session.scalars(select(Company).where(visible_accounts(user))))
    return await renewals.due_out(session, user, companies, renewals.today_utc())


@router.post(
    "/api/facilities/{facility_id}/renewal-deal",
    response_model=DealDetail,
    status_code=status.HTTP_201_CREATED,
)
async def start_renewal_deal(
    facility_id: uuid.UUID,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.RM))],
) -> DealDetail:
    """Open a renewal deal in Qualification for the facility: same product, the current limit as
    the requested amount. The account's RM or an admin. 409 while one is open. Booking it later
    updates the facility in place."""
    facility = await locks.lock_facility(session, facility_id)
    if facility is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such facility")
    company = await account_or_404(session, facility.company_id, user, "No such facility")
    try:
        deal = await renewals.start_renewal_deal(
            session, facility, company, user, renewals.today_utc()
        )
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from None
    except renewals.RenewalError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    await session.commit()
    return await deal_detail(session, deal.id, user)


@router.post("/api/accounts/{company_id}/credit-review", response_model=AccountDetail)
async def record_credit_review(
    company_id: uuid.UUID,
    body: CreditReviewIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.CREDIT_OFFICER))],
) -> AccountDetail:
    """Record the annual credit review done (a credit officer or admin). The next review moves to
    today plus CREDIT_REVIEW_INTERVAL_MONTHS. Audited as `company.credit_review`."""
    company = await locks.lock_company(session, company_id)
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")
    await account_or_404(session, company_id, user)
    await renewals.record_credit_review(session, company, user, body.note, renewals.today_utc())
    await session.commit()
    return await get_account(company_id, session, user)


@router.post("/api/accounts/{company_id}/watchlist-review", response_model=AccountDetail)
async def record_watchlist_review(
    company_id: uuid.UUID,
    body: WatchlistReviewIn,
    session: SessionDep,
    user: Annotated[User, Depends(require_roles(Role.CREDIT_OFFICER))],
) -> AccountDetail:
    """Record a watchlist review held (a credit officer or admin): the next review moves to the
    date given, at most a year ahead, and the plan may be reworded. The level stays (changing it
    goes through an approval). 409 when the account is not on the watchlist. Audited as
    `company.watch_review`."""
    company = await locks.lock_company(session, company_id)
    if company is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such account")
    await account_or_404(session, company_id, user)
    try:
        await watchlist.record_review(
            session,
            company,
            user,
            review_date=body.review_date,
            action_plan=body.action_plan,
            note=body.note,
            today=renewals.today_utc(),
        )
    except watchlist.ReviewRefused as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
    await session.commit()
    return await get_account(company_id, session, user)
