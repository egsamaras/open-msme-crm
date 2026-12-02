"""The row locks writers take on a company or facility before they write (and audit).

A portfolio scan holds the audit lock (taken at its first `audit.record`) while it inserts alerts
that reference companies and covenant tests that reference facilities; each insert's FK check
takes FOR KEY SHARE on the parent row. A writer locks that row first and takes the audit lock
after, so it must lock FOR NO KEY UPDATE: that still serialises writers on the row and doesn't
block the FK check. A plain FOR UPDATE would: the writer waits for the audit lock while the scan,
holding it, waits for the row, and the two deadlock.

Both re-read the row (`populate_existing`): a caller that loaded it earlier in the transaction
(a route's `account_or_404`, say) and then waited for the lock gets the values committed while it
waited, not the copy already in the session, so a check made after the lock (booking's "KYB is
flagged", say) never runs on a stale value. Any pending change is flushed first (autoflush).

Every route and applier that locks one of these rows goes through here, so the lock-order test
(`tests/test_lock_order.py`) exercises the statement they all run.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Company, Facility


async def lock_company(session: AsyncSession, company_id: uuid.UUID) -> Company | None:
    """The company, locked FOR NO KEY UPDATE for the rest of the transaction and re-read; None
    if missing."""
    return await session.scalar(
        select(Company)
        .where(Company.id == company_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )


async def lock_facility(session: AsyncSession, facility_id: uuid.UUID) -> Facility | None:
    """The facility, locked FOR NO KEY UPDATE for the rest of the transaction and re-read; None
    if missing."""
    return await session.scalar(
        select(Facility)
        .where(Facility.id == facility_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
