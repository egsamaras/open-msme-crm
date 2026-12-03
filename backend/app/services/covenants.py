"""Covenant testing calendar and waivers (SPEC 4.2, graph 3).

A covenant on a facility is tested on calendar dates: each quarter-end (QUARTERLY, the default
when a stored covenant has no frequency) or 31 December (ANNUAL), after the facility started.
A covenant booked or changed by a credit decision carries `effective_from` (the booking day): it
is tested only on dates whose whole period starts on or after that day, so new or tighter terms
are never tested against months that ran under the old ones (or before the drawdown). Seeded
covenants have none and are tested from the facility's start.
Each test looks at the monthly snapshots of its period (3 or 12 months ending on the test date),
summed into one period by `financial_math.aggregate_period`. A missing month leaves the test
NOT_TESTABLE ("waiting for accounts"); a ratio that can't be computed does too.

A breached test inside an approved waiver's window (`valid_from <= test_date <= valid_until`, same
facility and covenant) is WAIVED. The portfolio scan records every due test (`record`) and raises
COVENANT_BREACH from the latest testable test of each covenant only when it is BREACHED, so there
is one alert per test period and a waived period raises none.

The scan works its tests out before it writes them, so a waiver approved or a renewal booked in
between would be overwritten by a stale result. Everything that changes what a test should say
(the scan's write, the waiver applier, booking) takes `lock_scan` first, and the scan checks its
results against the waivers and covenants it reads under that lock (`reconcile`) before writing.

`due_tests` is pure; the rest read or write the database.
"""

import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CovenantTest, CovenantWaiver, Facility, FinancialSnapshot
from app.models.enums import CovenantFrequency, CovenantTestStatus, PeriodType
from app.services import audit
from app.services import financial_math as fm

METRIC_LABEL = {
    "DSCR": "DSCR",
    "DEBT_TO_EQUITY": "Debt to equity",
    "DEBT_TO_EBITDA": "Debt to EBITDA",
    "CURRENT_RATIO": "Current ratio",
}
STATUS_LABEL = {
    CovenantTestStatus.PASSED: "passed",
    CovenantTestStatus.BREACHED: "breached",
    CovenantTestStatus.WAIVED: "breached, waived",
    CovenantTestStatus.NOT_TESTABLE: "not testable (waiting for accounts)",
}


class WaiverLike(Protocol):
    @property
    def id(self) -> uuid.UUID: ...
    @property
    def facility_id(self) -> uuid.UUID: ...
    @property
    def covenant_key(self) -> str: ...
    @property
    def valid_from(self) -> date: ...
    @property
    def valid_until(self) -> date: ...


@dataclass(frozen=True)
class PeriodTest:
    id: uuid.UUID
    facility_id: uuid.UUID
    covenant_key: str
    test_date: date
    metric: str
    operator: str
    threshold: Decimal
    frequency: str
    value: Decimal | None
    status: CovenantTestStatus
    waiver_id: uuid.UUID | None
    snapshot_ids: tuple[uuid.UUID, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "id": str(self.id),
            "facility_id": str(self.facility_id),
            "covenant_key": self.covenant_key,
            "test_date": self.test_date.isoformat(),
            "metric": self.metric,
            "operator": self.operator,
            "threshold": str(self.threshold),
            "value": None if self.value is None else str(self.value),
            "status": self.status.value,
            "waiver_id": str(self.waiver_id) if self.waiver_id else None,
        }


def threshold_text(threshold: Any) -> str:
    return format(Decimal(str(threshold)).normalize(), "f")


def covenant_key(covenant: dict[str, Any]) -> str:
    """`DSCR>=1.25`: names one covenant of a facility (tests, waivers, subject keys)."""
    return f"{covenant['metric']}{covenant['operator']}{threshold_text(covenant['threshold'])}"


def frequency_of(covenant: dict[str, Any]) -> CovenantFrequency:
    """A stored covenant's test frequency; one without is tested quarterly."""
    return CovenantFrequency(covenant.get("frequency") or CovenantFrequency.QUARTERLY)


EFFECTIVE_FROM = "effective_from"


def effective_from(covenant: dict[str, Any]) -> date | None:
    """The day a booked covenant took effect, or None (tested from the facility's start)."""
    raw = covenant.get(EFFECTIVE_FROM)
    return date.fromisoformat(str(raw)) if raw else None


def period_start(test_date: date, frequency: CovenantFrequency) -> date:
    """The first day of the period a test on `test_date` looks at."""
    first = fm.add_months(test_date, -(fm.period_months(frequency.value) - 1))
    return first.replace(day=1)


def scheduled_dates(facility: Facility, covenant: dict[str, Any], until: date) -> list[date]:
    """The covenant's test dates up to `until`, oldest first: after the facility's start and, for
    a covenant with `effective_from`, only those whose whole period starts on or after it."""
    frequency = frequency_of(covenant)
    dates = fm.covenant_test_dates(facility.start_date, frequency.value, until)
    since = effective_from(covenant)
    if since is None:
        return dates
    return [d for d in dates if period_start(d, frequency) >= since]


def next_test_date(facility: Facility, covenant: dict[str, Any], today: date) -> date:
    """The covenant's first test date after today (`scheduled_dates`' rule)."""
    frequency = frequency_of(covenant)
    since = effective_from(covenant)
    on = fm.next_test_date(facility.start_date, frequency.value, today)
    while since is not None and period_start(on, frequency) < since:
        on = fm.next_test_date(facility.start_date, frequency.value, on)
    return on


def row_id(facility_id: uuid.UUID, key: str, test_date: date) -> uuid.UUID:
    """The id of a test row, derived so recording it again finds the same row."""
    return uuid.uuid5(facility_id, f"{key}:{test_date.isoformat()}")


def covering_waiver[W: WaiverLike](
    waivers: Iterable[W], facility_id: uuid.UUID, key: str, on: date
) -> W | None:
    """A waiver of this covenant whose window includes `on`."""
    return next(
        (
            w
            for w in waivers
            if w.facility_id == facility_id
            and w.covenant_key == key
            and w.valid_from <= on <= w.valid_until
        ),
        None,
    )


def active_waiver[W: WaiverLike](
    waivers: Iterable[W], facility_id: uuid.UUID, key: str, today: date
) -> W | None:
    """The waiver of this covenant still in force today (its window has not ended), latest end
    first."""
    live = [
        w
        for w in waivers
        if w.facility_id == facility_id and w.covenant_key == key and w.valid_until >= today
    ]
    return max(live, key=lambda w: w.valid_until) if live else None


def due_tests(
    facility: Facility,
    snapshots: Sequence[FinancialSnapshot],
    waivers: Iterable[WaiverLike],
    today: date,
) -> list[PeriodTest]:
    """Every test of every covenant on `facility` dated on or before `today`, oldest first.

    `snapshots` are the company's monthly snapshots (any order)."""
    by_month = {
        (s.period_end.year, s.period_end.month): s
        for s in snapshots
        if s.period_type == PeriodType.MONTHLY
    }
    waivers = list(waivers)
    out: list[PeriodTest] = []
    for covenant in facility.covenants or []:
        key = covenant_key(covenant)
        frequency = frequency_of(covenant)
        threshold = Decimal(str(covenant["threshold"]))
        months = fm.period_months(frequency.value)
        for on in scheduled_dates(facility, covenant, today):
            period = []
            for back in range(months - 1, -1, -1):
                d = fm.add_months(on, -back)
                found = by_month.get((d.year, d.month))
                if found is None:
                    break
                period.append(found)
            value: Decimal | None = None
            status = CovenantTestStatus.NOT_TESTABLE
            waiver_id = None
            if len(period) == months:
                ratios = fm.snapshot_ratios(fm.aggregate_period(period), months_in_period=months)
                value = ratios.metric(covenant["metric"])
                passes = fm.covenant_passes(value, covenant["operator"], threshold)
                if passes is True:
                    status = CovenantTestStatus.PASSED
                elif passes is False:
                    status = CovenantTestStatus.BREACHED
                    waiver = covering_waiver(waivers, facility.id, key, on)
                    if waiver is not None:
                        status = CovenantTestStatus.WAIVED
                        waiver_id = waiver.id
            out.append(
                PeriodTest(
                    id=row_id(facility.id, key, on),
                    facility_id=facility.id,
                    covenant_key=key,
                    test_date=on,
                    metric=covenant["metric"],
                    operator=covenant["operator"],
                    threshold=threshold,
                    frequency=frequency.value,
                    value=value,
                    status=status,
                    waiver_id=waiver_id,
                    snapshot_ids=tuple(s.id for s in period) if len(period) == months else (),
                )
            )
    return out


def latest_testable(tests: Iterable[PeriodTest]) -> dict[str, PeriodTest]:
    """Per covenant key, the latest test that could be tested (not NOT_TESTABLE)."""
    out: dict[str, PeriodTest] = {}
    for t in sorted(tests, key=lambda t: t.test_date):
        if t.status != CovenantTestStatus.NOT_TESTABLE:
            out[t.covenant_key] = t
    return out


def row(result: PeriodTest, tested_at: datetime) -> CovenantTest:
    return CovenantTest(
        id=result.id,
        facility_id=result.facility_id,
        covenant_key=result.covenant_key,
        test_date=result.test_date,
        metric=result.metric,
        operator=result.operator,
        threshold=result.threshold,
        value=result.value,
        status=result.status,
        waiver_id=result.waiver_id,
        tested_at=tested_at,
    )


async def lock_scan(session: AsyncSession) -> None:
    """The portfolio scan's write lock (released at commit or rollback). The scan holds it while it
    writes signals and covenant tests; the waiver applier and booking take it before changing a
    waiver or a facility's covenants, so neither lands between the scan's check and its write.
    Take it before any other lock in the transaction (row locks, the audit chain's), so the
    order is the same everywhere."""
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtext('ews_scan'))"))


def reconcile(
    results: Iterable[dict[str, Any]],
    facilities: dict[uuid.UUID, Facility],
    waivers: Iterable[WaiverLike],
) -> list[dict[str, Any]]:
    """The scan's test results (`PeriodTest.as_json`) checked against the facilities and waivers as
    they are now: a result for a facility that is gone, or for a test the covenant's current terms
    no longer schedule (`in_force_for`: a renewal changed them), is dropped (the stored row stays
    as history); a BREACHED result a waiver now covers becomes WAIVED with that waiver. Pure."""
    waivers = list(waivers)
    out = []
    for r in results:
        facility = facilities.get(uuid.UUID(r["facility_id"]))
        on = date.fromisoformat(r["test_date"])
        if facility is None or not in_force_for(facility, r["covenant_key"], on):
            continue
        if r["status"] == CovenantTestStatus.BREACHED.value:
            waiver = covering_waiver(waivers, facility.id, r["covenant_key"], on)
            if waiver is not None:
                r = {**r, "status": CovenantTestStatus.WAIVED.value, "waiver_id": str(waiver.id)}
        out.append(r)
    return out


def _state(
    value: Decimal | None, status: CovenantTestStatus, waiver_id: uuid.UUID | None
) -> dict[str, Any]:
    # At the column's scale (Numeric(10, 4)), so a value read back from the table and one just
    # worked out read the same in the audit trail.
    return {
        "value": None if value is None else str(value.quantize(Decimal("0.0001"))),
        "status": status.value,
        "waiver_id": str(waiver_id) if waiver_id else None,
    }


async def record(
    session: AsyncSession,
    results: Iterable[dict[str, Any]],
    *,
    actor_agent: str | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """Write test results (`PeriodTest.as_json`) to `covenant_tests`: new rows are added, rows whose
    value or status changed are updated (and `tested_at` moves). Idempotent. Each added row and
    each change is audited as `covenant.tested` (old and new value, status and waiver; SPEC 4.1
    rule 7), by `actor_agent` (the scan) for `actor_user_id` (who started it).

    A row WAIVED under a waiver that still exists is never set back to BREACHED by a result worked
    out without it: only the waiver's removal undoes a waiver."""
    added = changed = 0
    now = datetime.now(UTC)
    for r in results:
        rid = uuid.UUID(r["id"])
        value = None if r["value"] is None else Decimal(r["value"])
        status = CovenantTestStatus(r["status"])
        waiver_id = uuid.UUID(r["waiver_id"]) if r["waiver_id"] else None
        existing = await session.get(CovenantTest, rid)
        before: dict[str, Any] | None
        if existing is None:
            session.add(
                CovenantTest(
                    id=rid,
                    facility_id=uuid.UUID(r["facility_id"]),
                    covenant_key=r["covenant_key"],
                    test_date=date.fromisoformat(r["test_date"]),
                    metric=r["metric"],
                    operator=r["operator"],
                    threshold=Decimal(r["threshold"]),
                    value=value,
                    status=status,
                    waiver_id=waiver_id,
                    tested_at=now,
                )
            )
            await session.flush()
            added += 1
            before = None
        elif (
            existing.status == CovenantTestStatus.WAIVED
            and existing.waiver_id is not None
            and status == CovenantTestStatus.BREACHED
            and waiver_id is None
            and await session.get(CovenantWaiver, existing.waiver_id) is not None
        ):
            continue
        elif (existing.value, existing.status, existing.waiver_id) != (value, status, waiver_id):
            before = _state(existing.value, existing.status, existing.waiver_id)
            existing.value = value
            existing.status = status
            existing.waiver_id = waiver_id
            existing.tested_at = now
            changed += 1
        else:
            continue
        await audit.record(
            session,
            action="covenant.tested",
            entity_type="covenant_test",
            entity_id=rid,
            payload={
                "facility_id": r["facility_id"],
                "covenant_key": r["covenant_key"],
                "test_date": r["test_date"],
                "from": before,
                "to": _state(value, status, waiver_id),
            },
            actor_agent=actor_agent,
            actor_user_id=actor_user_id,
        )
    await session.flush()
    return {"added": added, "changed": changed}


async def waivers_for(
    session: AsyncSession, facility_ids: Iterable[uuid.UUID] | None = None
) -> list[CovenantWaiver]:
    stmt = select(CovenantWaiver)
    if facility_ids is not None:
        stmt = stmt.where(CovenantWaiver.facility_id.in_(list(facility_ids)))
    return list(await session.scalars(stmt))


async def later_testable_test(session: AsyncSession, test: CovenantTest) -> CovenantTest | None:
    """The latest testable test (not NOT_TESTABLE) of the same covenant dated after `test`, or None
    when `test` is the covenant's latest testable test."""
    return await session.scalar(
        select(CovenantTest)
        .where(
            CovenantTest.facility_id == test.facility_id,
            CovenantTest.covenant_key == test.covenant_key,
            CovenantTest.test_date > test.test_date,
            CovenantTest.status != CovenantTestStatus.NOT_TESTABLE,
        )
        .order_by(CovenantTest.test_date.desc())
        .limit(1)
    )


def superseded_reason(later: CovenantTest | None) -> str | None:
    """Why a waiver can't be asked for (or applied on) a test that isn't the covenant's latest
    testable test. A waiver runs from its test's date, so one asked on an older breach would also
    waive every later breach up to its end date, and resolve their alerts, without the reviewer
    having seen them. Only the latest testable test can be waived."""
    if later is None:
        return None
    return (
        f"A later test of this covenant is on record ({later.test_date.isoformat()}, "
        f"{STATUS_LABEL[CovenantTestStatus(later.status)]}); only the latest test can be waived"
    )


def describe(t: PeriodTest | CovenantTest) -> str:
    """`DSCR 1.0400 against >= 1.25 (breached)`, for evidence and messages."""
    status = STATUS_LABEL[CovenantTestStatus(t.status)]
    threshold = threshold_text(t.threshold)
    if t.value is None:
        return f"{METRIC_LABEL.get(t.metric, t.metric)} against {t.operator} {threshold} ({status})"
    return (
        f"{METRIC_LABEL.get(t.metric, t.metric)} {t.value} against {t.operator} {threshold} "
        f"({status})"
    )


def covenant_on(facility: Facility, key: str) -> dict[str, Any] | None:
    return next((c for c in facility.covenants or [] if covenant_key(c) == key), None)


def in_force_for(facility: Facility, key: str, test_date: date) -> bool:
    """Whether the covenant `key` as the facility carries it now schedules a test on
    `test_date`. A recorded test the current terms no longer cover (the covenant left the
    facility, a renewal changed its frequency, or it was re-added later with a new
    `effective_from`) came from superseded terms: it is history, not a breach to act on."""
    covenant = covenant_on(facility, key)
    return covenant is not None and test_date in scheduled_dates(facility, covenant, test_date)


def not_in_force_reason(facility: Facility, key: str, test_date: date) -> str | None:
    """Why a recorded test of `key` no longer counts (`in_force_for`), or None when it does."""
    if covenant_on(facility, key) is None:
        return "The covenant is no longer on the facility"
    if not in_force_for(facility, key, test_date):
        return "The covenant's current terms no longer cover this test (it was renewed since)"
    return None
