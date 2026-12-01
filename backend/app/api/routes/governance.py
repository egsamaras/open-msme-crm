from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.api.deps import SessionDep, require_roles
from app.models import User
from app.models.enums import Role
from app.schemas.governance import GovernanceMetricsOut
from app.services import governance

router = APIRouter(tags=["governance"])


@router.get("/api/governance/metrics", response_model=GovernanceMetricsOut)
async def governance_metrics(
    session: SessionDep,
    _: Annotated[User, Depends(require_roles(Role.COMPLIANCE))],
    days: int | None = Query(
        default=None, ge=1, le=3650, description="Only the last N days; omit for all time"
    ),
) -> GovernanceMetricsOut:
    """Override and rejection analytics across every account (compliance and admin only): no
    customer data, only counts, durations, field names and token totals."""
    return await governance.metrics(session, days)
