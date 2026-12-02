"""Covenant schedule of a facility (SPEC 4.2, graph 3; logic in `services/covenants.py`).

Anyone who can see the account reads the schedule: each covenant's terms, frequency, recorded
tests, next test date, the waiver in force and a waiver request waiting for approval. Tests are
recorded by the portfolio scan. Asking for a waiver is in `routes/proposals.py`.
"""

import uuid
from datetime import timedelta

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app.api.deps import CurrentUser, SessionDep
from app.core.config import get_settings
from app.models import CovenantTest, Facility, User
from app.models.base import utcnow
from app.models.enums import ActionType, CovenantTestStatus
from app.schemas.crm import (
    CovenantScheduleItem,
    CovenantScheduleOut,
    CovenantTestOut,
    CovenantWaiverOut,
    OpenProposalOut,
)
from app.services import covenants, proposals
from app.services.access import account_or_404, visible_runs

router = APIRouter(tags=["covenants"])


@router.get("/api/facilities/{facility_id}/covenants", response_model=CovenantScheduleOut)
async def covenant_schedule(
    facility_id: uuid.UUID, session: SessionDep, user: CurrentUser
) -> CovenantScheduleOut:
    """The facility's covenant schedule. A facility on a hidden account answers 404."""
    facility = await session.get(Facility, facility_id)
    if facility is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    # Same reply as a missing facility, so the id gives nothing away.
    company = await account_or_404(session, facility.company_id, user, "Not found")
    today = utcnow().date()
    tests: dict[str, list[CovenantTest]] = {}
    for t in await session.scalars(
        select(CovenantTest)
        .where(CovenantTest.facility_id == facility.id)
        .order_by(CovenantTest.test_date.desc())
    ):
        tests.setdefault(t.covenant_key, []).append(t)
    # Per covenant, its latest testable test: the only one a waiver can be asked for.
    latest = {
        key: next((t.id for t in rows if t.status != CovenantTestStatus.NOT_TESTABLE), None)
        for key, rows in tests.items()
    }
    waivers = await covenants.waivers_for(session, [facility.id])
    approvers = {w.approved_by_id for w in waivers if w.approved_by_id is not None}
    names = dict(
        (await session.execute(select(User.id, User.full_name).where(User.id.in_(approvers)))).all()
        if approvers
        else []
    )
    live = {
        p["subject_key"]: OpenProposalOut.model_validate(p)
        for p in await proposals.open_proposals(session, visible_runs(user), company.id)
        if p["action"] == ActionType.REQUEST_COVENANT_WAIVER
    }
    items = []
    for c in facility.covenants or []:
        key = covenants.covenant_key(c)
        frequency = covenants.frequency_of(c)
        active = covenants.active_waiver(waivers, facility.id, key, today)
        subject = proposals.subject_key_for(
            ActionType.REQUEST_COVENANT_WAIVER, facility_id=facility.id, covenant_key=key
        )
        items.append(
            CovenantScheduleItem(
                covenant_key=key,
                metric=c["metric"],
                operator=c["operator"],
                threshold=covenants.threshold_text(c["threshold"]),
                frequency=frequency,
                next_test_date=covenants.next_test_date(facility, c, today),
                tests=[
                    CovenantTestOut(
                        id=t.id,
                        test_date=t.test_date,
                        value=t.value,
                        status=t.status,
                        waiver_id=t.waiver_id,
                        in_force=covenants.in_force_for(facility, key, t.test_date),
                        latest=t.id == latest.get(key),
                    )
                    for t in tests.get(key, [])
                ],
                active_waiver=(
                    CovenantWaiverOut(
                        id=active.id,
                        valid_from=active.valid_from,
                        valid_until=active.valid_until,
                        approved_by_name=(
                            names.get(active.approved_by_id) if active.approved_by_id else None
                        ),
                        approval_item_id=active.approval_item_id,
                        note=active.note,
                    )
                    if active is not None
                    else None
                ),
                open_proposal=live.get(subject),
            )
        )
    return CovenantScheduleOut(
        facility_id=facility.id,
        company_id=company.id,
        product=facility.product,
        covenants=items,
        can_request_waiver=proposals.may_propose(user, ActionType.REQUEST_COVENANT_WAIVER, company),
        waiver_max_until=today + timedelta(days=get_settings().covenant_waiver_max_days),
    )
