"""Security register on the account (SPEC 4.2; logic in `services/collateral.py`).

Anyone who can see the account reads its security and coverage; the account's RM, a credit
officer or an admin adds, revalues or releases an item. A hidden account answers 404.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import CurrentUser, SessionDep, require_roles
from app.core.config import get_settings
from app.models import Collateral, User
from app.models.base import utcnow
from app.schemas.crm import CollateralIn, CollateralOverview, CollateralPatch
from app.services import collateral
from app.services.access import account_or_404

router = APIRouter(tags=["collateral"])

EditUser = Annotated[User, Depends(require_roles(*collateral.EDIT_ROLES))]


def _unprocessable(e: collateral.CollateralError) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "; ".join(e.problems))


@router.get("/api/accounts/{company_id}/collateral", response_model=CollateralOverview)
async def get_collateral(
    company_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> CollateralOverview:
    """The account's security, its coverage of the sanctioned limits and stale valuations."""
    company = await account_or_404(session, company_id, user)
    return await collateral.overview(
        session, company, user, utcnow().date(), get_settings().collateral_valuation_max_months
    )


@router.post(
    "/api/accounts/{company_id}/collateral",
    response_model=CollateralOverview,
    status_code=status.HTTP_201_CREATED,
)
async def add_collateral(
    company_id: uuid.UUID, data: CollateralIn, session: SessionDep, user: EditUser
) -> CollateralOverview:
    """Add an item of security (audited)."""
    company = await account_or_404(session, company_id, user)
    today = utcnow().date()
    try:
        await collateral.create(session, company, data, user, today)
    except collateral.CollateralError as e:
        raise _unprocessable(e) from None
    await session.commit()
    return await collateral.overview(
        session, company, user, today, get_settings().collateral_valuation_max_months
    )


@router.patch("/api/collateral/{collateral_id}", response_model=CollateralOverview)
async def update_collateral(
    collateral_id: uuid.UUID, data: CollateralPatch, session: SessionDep, user: EditUser
) -> CollateralOverview:
    """Revalue an item, record its charge or release it (audited)."""
    item = await session.get(Collateral, collateral_id, with_for_update=True)
    if item is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such collateral")
    company = await account_or_404(session, item.company_id, user, "No such collateral")
    today = utcnow().date()
    try:
        await collateral.update(session, item, data, user, today)
    except collateral.CollateralError as e:
        raise _unprocessable(e) from None
    await session.commit()
    return await collateral.overview(
        session, company, user, today, get_settings().collateral_valuation_max_months
    )
