"""Development-only demo controls. Every route answers 404 outside development."""

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import CurrentUser, SessionDep
from app.core.config import get_settings
from app.schemas.common import TourStatus, UserOut
from app.services import demo


def _dev_only() -> None:
    if not get_settings().is_dev:
        raise HTTPException(status.HTTP_404_NOT_FOUND)


# Router-level, so it runs before authentication: outside development even a signed-out caller
# gets 404, not 401.
router = APIRouter(prefix="/api/dev", tags=["dev"], dependencies=[Depends(_dev_only)])


@router.post("/reset", response_model=UserOut)
async def reset_demo(session: SessionDep, user: CurrentUser) -> UserOut:
    """Development only: delete all data, agent runs, approvals and the audit trail, then seed
    again. You stay signed in as the same persona, which this returns."""
    try:
        fresh = await demo.reset_demo(session, user.id)
    except demo.ResetBusy as e:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "An agent is still running; try again in a moment"
        ) from e
    except LookupError as e:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(e)) from e
    return UserOut.model_validate(fresh)


@router.get("/tour", response_model=TourStatus)
async def tour_status(session: SessionDep, _: CurrentUser) -> TourStatus:
    """Development only: which steps of the README's five-minute tour have been done."""
    return await demo.tour_status(session)
