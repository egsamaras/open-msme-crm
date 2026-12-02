"""Owner screening against the fictional test list (SPEC 4.2; logic in `services/screening.py`).

Screening details (results, list entries) are for compliance, credit and admin; an RM sees only
each owner's PEP and sanctions status on the account. Compliance (or an admin) runs screening on
demand; resolving a match goes through the proposal graph (`routes/proposals.py`).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import SessionDep, require_roles
from app.core.config import get_settings
from app.models import BeneficialOwner, Company, ScreeningResult, User
from app.models.enums import ActionType, Role
from app.schemas.crm import OpenProposalOut, OwnerOut, ScreeningOverview, ScreeningResultOut
from app.services import proposals, screening
from app.services.access import account_or_404, visible_runs

router = APIRouter(tags=["screening"])

DETAIL_ROLES = (Role.COMPLIANCE, Role.CREDIT_OFFICER, Role.ADMIN)
DetailUser = Annotated[User, Depends(require_roles(*DETAIL_ROLES))]
RunUser = Annotated[User, Depends(require_roles(Role.COMPLIANCE, Role.ADMIN))]


async def _results_out(
    session: AsyncSession, user: User, rows: list[ScreeningResult]
) -> list[ScreeningResultOut]:
    if not rows:
        return []
    owners = {
        o.id: o
        for o in await session.scalars(
            select(BeneficialOwner).where(BeneficialOwner.id.in_({r.owner_id for r in rows}))
        )
    }
    names = dict(
        (
            await session.execute(
                select(User.id, User.full_name).where(
                    User.id.in_({r.resolved_by_id for r in rows if r.resolved_by_id})
                )
            )
        ).all()
    )
    live: dict[uuid.UUID, OpenProposalOut] = {}
    for company_id in {r.company_id for r in rows}:
        for p in await proposals.open_proposals(session, visible_runs(user), company_id):
            prefix, _, target = p["subject_key"].partition(":")
            if prefix == proposals.SUBJECT_PREFIX[ActionType.RESOLVE_SCREENING_HIT]:
                live[uuid.UUID(target)] = OpenProposalOut.model_validate(p)
    return [
        ScreeningResultOut(
            id=r.id,
            company_id=r.company_id,
            owner_id=r.owner_id,
            owner_name=owners[r.owner_id].full_name,
            ownership_pct=owners[r.owner_id].ownership_pct,
            list_type=r.list_type,
            entry_id=r.entry_id,
            entry_name=r.entry_name,
            score=r.score,
            matched_fields=r.matched_fields or {},
            status=r.status,
            screened_at=r.screened_at,
            resolved_by_name=names.get(r.resolved_by_id) if r.resolved_by_id else None,
            resolved_at=r.resolved_at,
            approval_item_id=r.approval_item_id,
            open_proposal=live.get(r.id),
        )
        for r in rows
        if r.owner_id in owners
    ]


async def _overview(session: AsyncSession, company: Company, user: User) -> ScreeningOverview:
    settings = get_settings()
    owners = list(
        await session.scalars(
            select(BeneficialOwner)
            .where(BeneficialOwner.company_id == company.id)
            .order_by(BeneficialOwner.ownership_pct.desc(), BeneficialOwner.full_name)
        )
    )
    rows = list(
        await session.scalars(
            select(ScreeningResult)
            .where(ScreeningResult.company_id == company.id)
            .order_by(ScreeningResult.screened_at.desc(), ScreeningResult.score.desc())
        )
    )
    return ScreeningOverview(
        list_label=screening.LIST_LABEL,
        match_score=settings.screening_match_score,
        owners=[
            OwnerOut.model_validate(
                {
                    **{c: getattr(o, c) for c in OwnerOut.model_fields if hasattr(o, c)},
                    "is_ubo": o.ownership_pct >= settings.ubo_threshold_pct,
                }
            )
            for o in owners
        ],
        results=await _results_out(session, user, rows),
    )


@router.get("/api/accounts/{company_id}/screening", response_model=ScreeningOverview)
async def get_screening(
    company_id: uuid.UUID, session: SessionDep, user: DetailUser
) -> ScreeningOverview:
    """Owners' screening statuses and every match against the fictional test list."""
    company = await account_or_404(session, company_id, user)
    return await _overview(session, company, user)


@router.post("/api/accounts/{company_id}/screening", response_model=ScreeningOverview)
async def run_screening(
    company_id: uuid.UUID, session: SessionDep, user: RunUser
) -> ScreeningOverview:
    """Screen every owner of the account again (deterministic, audited). New possible matches
    wait for a compliance decision; matches already resolved stay as they are."""
    company = await account_or_404(session, company_id, user)
    await screening.screen_company(
        session,
        company.id,
        actor_user_id=user.id,
        threshold=get_settings().screening_match_score,
        reason="run on demand",
    )
    await session.commit()
    return await _overview(session, company, user)


@router.get("/api/screening-results/{result_id}", response_model=ScreeningResultOut)
async def get_screening_result(
    result_id: uuid.UUID, session: SessionDep, user: DetailUser
) -> ScreeningResultOut:
    row = await session.get(ScreeningResult, result_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such screening result")
    await account_or_404(session, row.company_id, user, "No such screening result")
    return (await _results_out(session, user, [row]))[0]
