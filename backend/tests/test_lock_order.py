"""A portfolio scan and the writes that lock a company or facility row can't deadlock.

The scan holds the audit lock (taken at its first `audit.record`) while it inserts alerts that
reference companies and covenant tests that reference facilities; each insert's FK check takes
FOR KEY SHARE on the parent row. The writers lock that row first and take the audit lock after,
so they lock it FOR NO KEY UPDATE: it still serialises them, and doesn't block the FK check.

Every route and applier locks through `services.locks` (screening through it too), so the test
runs the statement they all run; a guard below fails if one locks a company or facility row
inline instead, where a revert to a plain FOR UPDATE would go unseen.
"""

import ast
import uuid
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.models import Company, Facility
from app.services import locks, screening

NAKHEEL = sid("company", "nakheel-dates")
FALCON = sid("company", "falcon-steel")
FALCON_FACILITY = sid("facility", "falcon-steel", "second")


async def _fk_check(
    session: AsyncSession, model: type[Company] | type[Facility], row_id: uuid.UUID
) -> None:
    """What an FK check on an insert takes on the parent row."""
    stmt = select(model.id).where(model.id == row_id).with_for_update(read=True, key_share=True)
    assert await session.scalar(stmt) == row_id


async def test_a_writers_row_lock_does_not_block_a_scans_fk_check() -> None:
    sm = get_sessionmaker()
    async with sm() as writer, sm() as scan:
        try:
            # Screening's lock, and the shared locks every applier and the renewal and review
            # routes take (`services.locks`).
            await screening.lock_company(writer, NAKHEEL)
            assert (await locks.lock_company(writer, FALCON)) is not None
            assert (await locks.lock_facility(writer, FALCON_FACILITY)) is not None
            # With FOR UPDATE these would wait (and, holding the audit lock, deadlock).
            await scan.execute(text("SET LOCAL lock_timeout = '2s'"))
            await _fk_check(scan, Company, NAKHEEL)
            await _fk_check(scan, Company, FALCON)
            await _fk_check(scan, Facility, FALCON_FACILITY)
        finally:
            await scan.rollback()
            await writer.rollback()


async def test_writers_still_queue_behind_each_other() -> None:
    """FOR NO KEY UPDATE still serialises two writers on the same row."""
    import pytest
    from sqlalchemy.exc import DBAPIError

    sm = get_sessionmaker()
    async with sm() as first, sm() as second:
        try:
            await screening.lock_company(first, NAKHEEL)
            await second.execute(text("SET LOCAL lock_timeout = '200ms'"))
            with pytest.raises(DBAPIError):
                await screening.lock_company(second, NAKHEEL)
        finally:
            await second.rollback()
            await first.rollback()


APP = Path(__file__).resolve().parent.parent / "app"
# The covenant waiver applier and booking lock a facility FOR UPDATE, but only after the scan
# lock (`covenants.lock_scan`), so they never run while a scan is writing.
INLINE_ALLOWED = {("agents/actions.py", "_apply_covenant_waiver"), ("services/credit.py", "book")}


def _names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _inline_row_locks() -> list[tuple[str, str, int]]:
    """Every company or facility row lock written outside `services.locks`: a
    `.with_for_update(...)` on a statement naming Company or Facility, or a
    `session.get(Company | Facility, ..., with_for_update=...)`."""
    found = []
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP).as_posix()
        if rel == "services/locks.py":
            continue
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for call in ast.walk(fn):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr == "with_for_update":
                    named = _names(call.func.value)
                elif call.func.attr == "get" and any(
                    k.arg == "with_for_update" for k in call.keywords
                ):
                    named = _names(call.args[0]) if call.args else set()
                else:
                    continue
                if named & {"Company", "Facility"} and (rel, fn.name) not in INLINE_ALLOWED:
                    found.append((rel, fn.name, call.lineno))
    return found


def test_company_and_facility_rows_are_locked_through_the_shared_helper() -> None:
    assert _inline_row_locks() == []
