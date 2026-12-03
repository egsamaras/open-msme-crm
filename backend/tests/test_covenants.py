"""Covenant testing calendar and waivers (banking depth, step E).

Covenants are tested on calendar quarter-ends (or 31 December) against the period's monthly
figures. A breached test raises COVENANT_BREACH once per period. An RM asks for a waiver through
the `proposal` graph; a credit officer other than the requester approves it (four-eyes). The
waiver marks the breached tests in its window WAIVED and resolves their alerts, so the scan does
not raise them again and the escalate-on-HIGH rule leaves them alone.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import date, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.seed import sid
from app.main import create_app
from app.models import (
    AgentRun,
    AuditEvent,
    CovenantTest,
    CovenantWaiver,
    EarlyWarningSignal,
    Facility,
)
from app.models.base import utcnow
from app.models.enums import (
    CovenantTestStatus,
    EwsStatus,
    EwsTrigger,
    PeriodType,
    Severity,
)
from app.services import covenants, ews_rules, proposals
from tests.conftest import assert_guards_passed, login

PEARL = sid("company", "pearl-bay")  # Layla's; its term loan's DSCR covenant breaches
PEARL_TL = sid("facility", "pearl-bay", "second")
KEY = "DSCR>=1.25"
NOTE = "A late contract payment cut the quarter's EBITDA; the client expects it in January."


# ---------- the calendar (pure) ----------


def _month(year: int, month: int, ebitda: str) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        period_end=date(year, month, 28),
        period_type=PeriodType.MONTHLY,
        ebitda=D(ebitda),
        interest_expense=D("10"),
        principal_repayment=D("40"),
        total_debt=D("1000"),
        total_equity=D("500"),
        current_assets=D("200"),
        current_liabilities=D("100"),
    )


def _facility(*covenant: dict[str, Any], start: date = date(2026, 1, 15)) -> Any:
    return SimpleNamespace(id=uuid.uuid4(), start_date=start, covenants=list(covenant))


DSCR = {"metric": "DSCR", "operator": ">=", "threshold": "1.25"}


def _waiver(facility: Any, start: date, until: date) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        facility_id=facility.id,
        covenant_key=KEY,
        valid_from=start,
        valid_until=until,
    )


def test_covenant_key_and_default_frequency() -> None:
    assert covenants.covenant_key(DSCR) == KEY
    assert covenants.covenant_key({**DSCR, "threshold": 1.5}) == "DSCR>=1.5"
    assert covenants.frequency_of(DSCR).value == "QUARTERLY"
    assert covenants.frequency_of({**DSCR, "frequency": "ANNUAL"}).value == "ANNUAL"


def test_a_quarter_with_a_missing_month_waits_for_accounts() -> None:
    fac = _facility(DSCR)
    # July to November: the June quarter lacks April and May; September's quarter is complete.
    months = [_month(2026, m, "50") for m in (7, 8, 9, 10, 11)]
    tests = covenants.due_tests(fac, months, [], date(2026, 12, 2))
    assert [(t.test_date, t.status) for t in tests] == [
        (date(2026, 3, 31), CovenantTestStatus.NOT_TESTABLE),
        (date(2026, 6, 30), CovenantTestStatus.NOT_TESTABLE),
        (date(2026, 9, 30), CovenantTestStatus.BREACHED),
    ]
    assert tests[0].value is None and tests[0].snapshot_ids == ()
    # Summed over the quarter: 150 / (30 + 120) = 1.0.
    assert tests[-1].value == D("1.0000") and len(tests[-1].snapshot_ids) == 3
    # One row per facility, covenant and test date, whoever records it.
    assert tests[-1].id == covenants.row_id(fac.id, KEY, date(2026, 9, 30))
    assert covenants.latest_testable(tests) == {KEY: tests[-1]}


def test_an_annual_covenant_needs_twelve_months() -> None:
    fac = _facility({**DSCR, "frequency": "ANNUAL"}, start=date(2024, 6, 1))
    months = [_month(2026, m, "50") for m in range(6, 12)]
    tests = covenants.due_tests(fac, months, [], date(2026, 12, 2))
    assert [t.test_date for t in tests] == [date(2024, 12, 31), date(2025, 12, 31)]
    assert {t.status for t in tests} == {CovenantTestStatus.NOT_TESTABLE}
    assert covenants.latest_testable(tests) == {}


def test_a_covenant_is_tested_only_on_periods_starting_after_it_took_effect() -> None:
    # Started in January; the 1.5 covenant came in with a renewal booked on 10 August.
    tight = {**DSCR, "threshold": "1.5", "effective_from": "2026-08-10"}
    fac = _facility(DSCR, tight)
    months = [_month(2026, m, "70") for m in range(1, 13)]
    tests = covenants.due_tests(fac, months, [], date(2027, 1, 5))
    by_key: dict[str, list[date]] = {}
    for t in tests:
        by_key.setdefault(t.covenant_key, []).append(t.test_date)
    # The old-style covenant is tested from the start; the new one only from the first quarter
    # wholly after 10 August (October to December), never on June or September.
    assert by_key[KEY] == [
        date(2026, 3, 31),
        date(2026, 6, 30),
        date(2026, 9, 30),
        date(2026, 12, 31),
    ]
    assert by_key["DSCR>=1.5"] == [date(2026, 12, 31)]
    assert covenants.next_test_date(fac, tight, date(2026, 8, 10)) == date(2026, 12, 31)
    assert covenants.next_test_date(fac, DSCR, date(2026, 8, 10)) == date(2026, 9, 30)
    # On the first of a quarter, that quarter counts.
    on_the_day = {**DSCR, "effective_from": "2026-07-01"}
    assert covenants.scheduled_dates(fac, on_the_day, date(2026, 12, 31)) == [
        date(2026, 9, 30),
        date(2026, 12, 31),
    ]
    annual = {**DSCR, "frequency": "ANNUAL", "effective_from": "2026-01-01"}
    assert covenants.scheduled_dates(
        _facility(annual, start=date(2025, 6, 1)), annual, date(2027, 1, 1)
    ) == [date(2026, 12, 31)]


def test_a_renewal_keeps_the_date_of_an_unchanged_covenant_and_dates_a_new_one() -> None:
    from app.services.credit import _booked_covenants

    old = {**DSCR, "frequency": "QUARTERLY"}
    fac = cast(Facility, SimpleNamespace(covenants=[old]))
    decision = cast(
        Any,
        SimpleNamespace(
            covenants=[
                {**DSCR, "frequency": "QUARTERLY"},
                {
                    "metric": "CURRENT_RATIO",
                    "operator": ">=",
                    "threshold": "1.2",
                    "frequency": "QUARTERLY",
                },
            ]
        ),
    )
    booked = _booked_covenants(decision, fac, date(2026, 12, 2))
    assert "effective_from" not in booked[0]  # unchanged: still tested from the start
    assert booked[1]["effective_from"] == "2026-12-02"
    # A tighter threshold is a different covenant: it takes effect on the renewal.
    tighter = cast(Any, SimpleNamespace(covenants=[{**DSCR, "threshold": "1.5"}]))
    assert _booked_covenants(tighter, fac, date(2026, 12, 2))[0]["effective_from"] == "2026-12-02"
    # A new facility's covenants all take effect on the booking day.
    assert _booked_covenants(decision, None, date(2026, 12, 2))[0]["effective_from"] == "2026-12-02"


def test_a_test_from_superseded_terms_is_not_in_force() -> None:
    quarterly = {**DSCR, "frequency": "QUARTERLY"}
    fac = _facility(quarterly, start=date(2025, 1, 10))
    q3 = date(2026, 9, 30)
    assert covenants.in_force_for(fac, KEY, q3)
    assert covenants.not_in_force_reason(fac, KEY, q3) is None
    # Renewed on 2 December as ANNUAL: same key, but its schedule no longer has the Q3 date
    # (nor the December 2026 one, whose year started under the old terms).
    fac.covenants = [{**DSCR, "frequency": "ANNUAL", "effective_from": "2026-12-02"}]
    assert not covenants.in_force_for(fac, KEY, q3)
    assert not covenants.in_force_for(fac, KEY, date(2025, 12, 31))
    assert covenants.in_force_for(fac, KEY, date(2027, 12, 31))
    reason = covenants.not_in_force_reason(fac, KEY, q3)
    assert reason is not None and "current terms" in reason
    # Dropped, then re-added by a later renewal: the old quarterly rows stay history.
    fac.covenants = [{**quarterly, "effective_from": "2026-12-02"}]
    assert not covenants.in_force_for(fac, KEY, q3)
    assert covenants.in_force_for(fac, KEY, date(2027, 3, 31))
    fac.covenants = []
    assert covenants.not_in_force_reason(fac, KEY, q3) == (
        "The covenant is no longer on the facility"
    )


def test_a_decided_waiver_says_what_it_did() -> None:
    from app.models.enums import ActionType, ApprovalStatus
    from app.services import outcomes

    def say(result: dict[str, Any]) -> str | None:
        return outcomes.describe(
            ActionType.REQUEST_COVENANT_WAIVER,
            ApprovalStatus.APPROVED,
            result,
            reviewer_name=None,
            holders={},
        )

    done = {
        "waiver_id": str(uuid.uuid4()),
        "valid_until": "2027-03-31",
        "tests_waived": 2,
        "signals_resolved": [str(uuid.uuid4())],
    }
    assert say(done) == "Waived until 2027-03-31; 2 tests waived, 1 alert resolved"
    assert say({"skipped": "A waiver is in force until 2027-01-31"}) == (
        "Nothing changed: a waiver is in force until 2027-01-31"
    )


def test_a_waiver_covers_breached_tests_in_its_window_only() -> None:
    fac = _facility(DSCR, start=date(2025, 12, 1))
    months = [_month(2026, m, "50") for m in range(1, 12)]
    today = date(2026, 12, 2)
    waiver = _waiver(fac, date(2026, 6, 30), date(2026, 8, 31))
    tests = {t.test_date: t for t in covenants.due_tests(fac, months, [waiver], today)}
    assert tests[date(2026, 3, 31)].status == CovenantTestStatus.BREACHED
    assert tests[date(2026, 6, 30)].status == CovenantTestStatus.WAIVED
    assert tests[date(2026, 6, 30)].waiver_id == waiver.id
    # The waiver ended before the next test date, so the September test breaches again.
    assert tests[date(2026, 9, 30)].status == CovenantTestStatus.BREACHED
    # A passing period is never "waived".
    good = [_month(2026, m, "100") for m in range(1, 12)]
    wide = _waiver(fac, date(2026, 1, 1), date(2026, 12, 31))
    tested = [t for t in covenants.due_tests(fac, good, [wide], today) if t.value is not None]
    assert {t.status for t in tested} == {CovenantTestStatus.PASSED}
    # Waivers of another covenant or facility don't count.
    other = SimpleNamespace(**{**vars(wide), "covenant_key": "DSCR>=1.5"})
    elsewhere = SimpleNamespace(**{**vars(wide), "facility_id": uuid.uuid4()})
    tested = covenants.due_tests(fac, months, [other, elsewhere], today)
    assert {t.status for t in tested if t.value is not None} == {CovenantTestStatus.BREACHED}
    assert covenants.active_waiver([waiver, wide], fac.id, KEY, today) is wide
    assert covenants.active_waiver([waiver], fac.id, KEY, today) is None


def _breaches(fac: Any, months: list[Any], waivers: list[Any], today: date) -> list[Any]:
    inp = ews_rules.CompanyInputs(
        company=cast(Any, SimpleNamespace(id=uuid.uuid4(), currency="BHD")),
        snapshots=months,
        facilities=[SimpleNamespace(id=fac.id, product=SimpleNamespace(value="TERM_LOAN"))],
    )
    inp.covenant_tests = covenants.due_tests(fac, months, waivers, today)
    return ews_rules.covenant_breaches(inp, get_settings())


def test_the_alert_follows_the_latest_testable_period_and_respects_waivers() -> None:
    fac = _facility(DSCR, start=date(2025, 12, 1))
    months = [_month(2026, m, "50") for m in range(1, 12)]
    today = date(2026, 12, 2)
    [found] = _breaches(fac, months, [], today)
    test_id = covenants.row_id(fac.id, KEY, date(2026, 9, 30))
    assert found.trigger == EwsTrigger.COVENANT_BREACH and found.severity == Severity.HIGH
    assert found.source_record_ids == [fac.id, test_id]
    assert found.metrics["period"] == "2026-09-30" and found.metrics["covenant_key"] == KEY
    # Waived for the September quarter: no alert, and an earlier breached quarter doesn't count.
    waiver = _waiver(fac, date(2026, 9, 30), date(2026, 12, 15))
    assert _breaches(fac, months, [waiver], today) == []
    # Once the waiver has lapsed, the next breached period alerts again.
    december = [*months, _month(2026, 12, "50")]
    [again] = _breaches(fac, december, [waiver], date(2027, 1, 5))
    assert again.metrics["period"] == "2026-12-31"
    assert again.source_record_ids[1] == covenants.row_id(fac.id, KEY, date(2026, 12, 31))


def test_results_worked_out_before_a_waiver_or_renewal_are_checked_before_writing() -> None:
    """The scan writes results it worked out earlier: `reconcile` checks them against the
    waivers and covenants as they are when it writes."""
    fac = _facility(DSCR, start=date(2025, 12, 1))
    months = [_month(2026, m, "50") for m in range(1, 12)]
    today = date(2026, 12, 2)
    stale = [t.as_json() for t in covenants.due_tests(fac, months, [], today)]
    september = next(r for r in stale if r["test_date"] == "2026-09-30")
    assert september["status"] == "BREACHED"
    # A waiver approved since covers September: written WAIVED with that waiver, not BREACHED.
    waiver = _waiver(fac, date(2026, 9, 30), date(2027, 1, 31))
    now = {r["test_date"]: r for r in covenants.reconcile(stale, {fac.id: fac}, [waiver])}
    assert now["2026-09-30"]["status"] == "WAIVED"
    assert now["2026-09-30"]["waiver_id"] == str(waiver.id)
    assert now["2026-06-30"]["status"] == "BREACHED"  # outside the window
    assert september["status"] == "BREACHED"  # the input is left as it was
    # A renewal made the covenant ANNUAL from today: the quarterly results are history now.
    renewed = SimpleNamespace(
        id=fac.id,
        start_date=fac.start_date,
        covenants=[{**DSCR, "frequency": "ANNUAL", "effective_from": today.isoformat()}],
    )
    assert covenants.reconcile(stale, {fac.id: renewed}, []) == []
    # A facility that is gone records nothing.
    assert covenants.reconcile(stale, {}, []) == []


# ---------- seeded tests, schedule and waivers (API) ----------


@pytest.fixture
async def other() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


async def _reset(session: AsyncSession) -> None:
    await session.execute(
        update(CovenantTest)
        .where(CovenantTest.status == CovenantTestStatus.WAIVED)
        .values(status=CovenantTestStatus.BREACHED, waiver_id=None)
    )
    await session.execute(delete(CovenantWaiver))
    await session.execute(
        delete(AgentRun).where(AgentRun.agent_name.in_([proposals.AGENT, "ews_scan", "ews_review"]))
    )
    await session.execute(delete(EarlyWarningSignal))
    await session.commit()


@pytest.fixture(autouse=True)
async def clean(session: AsyncSession) -> AsyncIterator[None]:
    """Each API test starts and ends with the seeded tests, no waivers, alerts or runs."""
    await _reset(session)
    yield
    await _reset(session)


async def _breached(session: AsyncSession) -> CovenantTest:
    found = await session.scalar(
        select(CovenantTest)
        .where(
            CovenantTest.facility_id == PEARL_TL,
            CovenantTest.status == CovenantTestStatus.BREACHED,
        )
        .order_by(CovenantTest.test_date.desc())
    )
    assert found is not None
    return found


async def _alert(session: AsyncSession, test: CovenantTest) -> EarlyWarningSignal:
    """The open alert the scan would raise on the breached test."""
    signal = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=PEARL,
        trigger=EwsTrigger.COVENANT_BREACH,
        severity=Severity.HIGH,
        status=EwsStatus.OPEN,
        metrics={"source_record_ids": [str(PEARL_TL), str(test.id)]},
        detected_at=utcnow(),
    )
    session.add(signal)
    await session.commit()
    return signal


async def _ask(client: AsyncClient, test_id: uuid.UUID, until: date | None = None) -> Any:
    until = until or utcnow().date() + timedelta(days=90)
    return await client.post(
        f"/api/covenant-tests/{test_id}/waiver-proposal",
        json={"valid_until": until.isoformat(), "note": NOTE},
    )


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    assert run["status"] == "AWAITING_APPROVAL", run
    [approval_id] = run["approval_ids"]
    return dict((await client.get(f"/api/approvals/{approval_id}")).json())


async def test_the_seed_breaches_only_pearl_bays_term_loan(session: AsyncSession) -> None:
    breached = list(
        await session.scalars(
            select(CovenantTest).where(CovenantTest.status == CovenantTestStatus.BREACHED)
        )
    )
    assert {t.facility_id for t in breached} == {PEARL_TL}
    latest = await _breached(session)
    assert latest.covenant_key == KEY and latest.value is not None and latest.value < D("1.25")
    # Every seeded covenant carries its frequency.
    for f in await session.scalars(select(Facility)):
        assert all(c.get("frequency") == "QUARTERLY" for c in f.covenants or [])
    # The scan's rule finds that one breach in the bank, from the latest testable period.
    inputs = await ews_rules.load_inputs(session)
    found = [b for i in inputs for b in ews_rules.covenant_breaches(i, get_settings())]
    assert [(b.source_record_ids, b.severity) for b in found] == [
        ([PEARL_TL, latest.id], Severity.HIGH)
    ]


async def test_the_schedule_is_shown_to_whoever_sees_the_account(
    client: AsyncClient, session: AsyncSession
) -> None:
    latest = await _breached(session)
    url = f"/api/facilities/{PEARL_TL}/covenants"
    await login(client, "rm@demo.local")
    body = (await client.get(url)).json()
    assert body["company_id"] == str(PEARL) and body["can_request_waiver"] is True
    [item] = body["covenants"]
    assert item["covenant_key"] == KEY and item["frequency"] == "QUARTERLY"
    assert item["threshold"] == "1.25"
    assert item["next_test_date"] > utcnow().date().isoformat()
    assert item["tests"][0]["id"] == str(latest.id) and item["tests"][0]["status"] == "BREACHED"
    assert item["tests"][0]["in_force"] is True
    assert item["active_waiver"] is None and item["open_proposal"] is None
    longest = utcnow().date() + timedelta(days=get_settings().covenant_waiver_max_days)
    assert body["waiver_max_until"] == longest.isoformat()

    await login(client, "compliance@demo.local")
    assert (await client.get(url)).json()["can_request_waiver"] is False
    await login(client, "rm2@demo.local")  # Yusuf: not his account
    assert (await client.get(url)).status_code == 404
    assert (await _ask(client, latest.id)).status_code == 404
    assert (await client.get(f"/api/facilities/{uuid.uuid4()}/covenants")).status_code == 404


async def test_rm_asks_for_a_waiver_and_a_credit_officer_approves_it(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    signal = await _alert(session, test)
    test_id, test_date, signal_id = test.id, test.test_date, signal.id
    until = utcnow().date() + timedelta(days=120)
    await login(client, "rm@demo.local")
    r = await _ask(client, test_id, until)
    assert r.status_code == 202, r.text
    run = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert [e["node"] for e in run["trace"] if e["type"] == "node"] == [
        "record_request",
        "gather_evidence",
        "draft_rationale",
        "propose_request_covenant_waiver",
    ]
    assert_guards_passed(run, "pseudonymisation", "number_grounding")
    item = await _approval(client, run["id"])
    assert item["action_type"] == "REQUEST_COVENANT_WAIVER" and item["four_eyes"] is True
    assert item["origin"] == "PERSON" and item["can_review"] is False
    assert item["approve_blocker"] is None
    payload = item["proposed_payload"]
    assert payload["covenant_test_id"] == str(test_id) and payload["covenant_key"] == KEY
    assert payload["valid_until"] == until.isoformat() and payload["note"] == NOTE
    assert payload["test"]["threshold"] == "1.25"
    labels = {e["label"]: e for e in payload["evidence"]}
    assert labels[f"Covenant test on {test_date.isoformat()}"]["id"] == str(test_id)
    assert labels["Open early-warning alert"]["id"] == str(signal_id)
    assert payload["rationale"].startswith("Request for a covenant waiver for Pearl Bay Foods.")
    assert "recommend" not in payload["rationale"].lower()

    # One live request per covenant; the schedule shows it.
    assert (await _ask(client, test_id)).status_code == 409
    schedule = (await client.get(f"/api/facilities/{PEARL_TL}/covenants")).json()
    assert schedule["covenants"][0]["open_proposal"]["approval_id"] == item["id"]
    # Layla can't approve her own request.
    resolve = f"/api/approvals/{item['id']}/resolve"
    assert (await client.post(resolve, json={"decision": "APPROVE"})).status_code == 403

    # Omar may shorten the waiver, never extend it.
    await login(other, "credit@demo.local")
    longer = {**payload, "valid_until": (until + timedelta(days=1)).isoformat()}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": longer})
    assert r.status_code == 422 and "shorten" in r.json()["detail"]
    shorter = until - timedelta(days=30)
    edited = {**payload, "valid_until": shorter.isoformat()}
    r = await other.post(resolve, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "EDITED_AND_APPROVED"
    assert r.json()["outcome"] == (
        f"Waived until {shorter.isoformat()}; 1 test waived, 1 alert resolved"
    )

    session.expire_all()
    stored = await session.get(CovenantTest, test_id)
    assert stored is not None and stored.status == CovenantTestStatus.WAIVED
    waiver = await session.get(CovenantWaiver, stored.waiver_id)
    assert waiver is not None and waiver.valid_until == shorter
    assert waiver.valid_from == test_date and waiver.approved_by_id == sid("user", "credit")
    assert str(waiver.approval_item_id) == item["id"] and waiver.note == NOTE
    alert = await session.get(EarlyWarningSignal, signal_id)
    assert alert is not None and alert.status == EwsStatus.RESOLVED
    assert (
        alert.resolution_note == f"Waived until {shorter.isoformat()} under approval {item['id']}"
    )
    assert alert.resolved_by_id == sid("user", "credit")
    actions = set(
        await session.scalars(
            select(AuditEvent.action).where(
                AuditEvent.entity_id.in_([str(PEARL_TL), str(signal_id)]),
            )
        )
    )
    assert {"covenant.waived", "ews.resolved"} <= actions

    # The schedule shows the waiver in force; a second request is refused.
    schedule = (await client.get(f"/api/facilities/{PEARL_TL}/covenants")).json()
    [cov] = schedule["covenants"]
    assert cov["active_waiver"]["valid_until"] == shorter.isoformat()
    assert cov["active_waiver"]["approved_by_name"] == "Omar Faris"
    assert cov["tests"][0]["status"] == "WAIVED" and cov["open_proposal"] is None
    r = await _ask(client, test_id)
    assert r.status_code == 409 and "already waived" in r.json()["detail"]


async def test_a_waiver_of_the_latest_test_resolves_an_earlier_breach_alert_too(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    """An alert still open on an earlier quarter's breach of the same covenant stops counting
    once the covenant's latest test is waived: no scan refreshes it (findings cite the latest
    test), so the waiver resolves it as superseded. An alert on another facility's test stays."""
    test = await _breached(session)
    facility = await session.get(Facility, PEARL_TL)
    assert facility is not None
    covenant = covenants.covenant_on(facility, KEY)
    assert covenant is not None
    scheduled = covenants.scheduled_dates(facility, covenant, test.test_date)
    assert scheduled[-1] == test.test_date and len(scheduled) >= 2
    when = scheduled[-2]
    earlier = await session.scalar(
        select(CovenantTest).where(
            CovenantTest.facility_id == PEARL_TL,
            CovenantTest.covenant_key == KEY,
            CovenantTest.test_date == when,
        )
    )
    created = None
    if earlier is None:
        earlier = CovenantTest(
            id=covenants.row_id(PEARL_TL, KEY, when),
            facility_id=PEARL_TL,
            covenant_key=KEY,
            test_date=when,
            metric=test.metric,
            operator=test.operator,
            threshold=test.threshold,
            value=test.value,
            status=CovenantTestStatus.BREACHED,
            tested_at=utcnow(),
        )
        session.add(earlier)
        await session.commit()
        created = earlier.id
    latest_alert = await _alert(session, test)
    earlier_alert = await _alert(session, earlier)
    unrelated = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=PEARL,
        trigger=EwsTrigger.COVENANT_BREACH,
        severity=Severity.HIGH,
        status=EwsStatus.OPEN,
        metrics={"source_record_ids": [str(uuid.uuid4()), str(uuid.uuid4())]},
        detected_at=utcnow(),
    )
    session.add(unrelated)
    await session.commit()
    ids = (latest_alert.id, earlier_alert.id, unrelated.id)
    try:
        await login(client, "rm@demo.local")
        item = await _approval(client, (await _ask(client, test.id)).json()["id"])
        await login(other, "credit@demo.local")
        r = await other.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
        assert r.status_code == 200, r.text
        session.expire_all()
        latest, old, other_alert = [await session.get(EarlyWarningSignal, i) for i in ids]
        assert latest is not None and latest.status == EwsStatus.RESOLVED
        assert old is not None and old.status == EwsStatus.RESOLVED
        assert old.resolution_note is not None and old.resolution_note.startswith("Superseded")
        assert old.resolved_by_id == sid("user", "credit")
        assert other_alert is not None and other_alert.status == EwsStatus.OPEN
        event = await session.scalar(
            select(AuditEvent.payload).where(
                AuditEvent.action == "ews.resolved", AuditEvent.entity_id == str(ids[1])
            )
        )
        assert event is not None and event["via"] == "covenant waiver"
        waived = await session.scalar(
            select(AuditEvent.payload)
            .where(AuditEvent.action == "covenant.waived", AuditEvent.entity_id == str(PEARL_TL))
            .order_by(AuditEvent.seq.desc())
            .limit(1)
        )
        assert waived is not None and str(ids[1]) in waived["signals_resolved"]
    finally:
        if created is not None:
            await session.rollback()
            await session.execute(delete(CovenantTest).where(CovenantTest.id == created))
            await session.commit()


async def test_a_waived_breach_is_not_raised_or_escalated_by_the_next_scan(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    found = next(e for e in scan["trace"] if e.get("name") == "scan_portfolio")["output"]
    assert found[str(PEARL)] == ["DOC_EXPIRY", "COVENANT_BREACH"]
    signal = await session.scalar(
        select(EarlyWarningSignal).where(
            EarlyWarningSignal.company_id == PEARL,
            EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
        )
    )
    assert signal is not None and signal.metrics["source_record_ids"][1] == str(test.id)
    test_id, signal_id = test.id, signal.id

    r = await _ask(client, test.id)
    item = await _approval(client, r.json()["id"])
    await login(other, "credit@demo.local")
    resolve = f"/api/approvals/{item['id']}/resolve"
    assert (await other.post(resolve, json={"decision": "APPROVE"})).status_code == 200

    before = await session.scalar(select(func.count()).select_from(EarlyWarningSignal))
    r = await other.post("/api/agents/ews-scan")
    again = (await other.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert again["status"] == "COMPLETED"
    found = next(e for e in again["trace"] if e.get("name") == "scan_portfolio")["output"]
    assert found[str(PEARL)] == ["DOC_EXPIRY"]
    assert again["result"]["new_signals"] == 0 and again["result"]["raised_to_high"] == 0
    assert again["result"]["reviews"] == []
    session.expire_all()
    assert await session.scalar(select(func.count()).select_from(EarlyWarningSignal)) == before
    stored = await session.get(EarlyWarningSignal, signal_id)
    assert stored is not None and stored.status == EwsStatus.RESOLVED
    # The recorded test stays waived after the scan records it again.
    recorded = await session.get(CovenantTest, test_id)
    assert recorded is not None and recorded.status == CovenantTestStatus.WAIVED


async def test_requests_are_checked_before_a_run_starts(
    client: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    today = utcnow().date()
    await login(client, "rm@demo.local")
    # The end date must be after today and within COVENANT_WAIVER_MAX_DAYS.
    longest = today + timedelta(days=get_settings().covenant_waiver_max_days)
    assert (await _ask(client, test.id, today)).status_code == 422
    assert (await _ask(client, test.id, longest + timedelta(days=1))).status_code == 422
    # A passed or untestable test has nothing to waive.
    passed = await session.scalar(
        select(CovenantTest).where(CovenantTest.status != CovenantTestStatus.BREACHED)
    )
    assert passed is not None
    r = await _ask(client, passed.id)
    assert r.status_code in (404, 409)
    assert (await _ask(client, uuid.uuid4())).status_code == 404
    # Compliance may not ask.
    await login(client, "compliance@demo.local")
    assert (await _ask(client, test.id)).status_code == 403
    assert (
        await session.scalar(
            select(func.count()).select_from(AgentRun).where(AgentRun.agent_name == proposals.AGENT)
        )
        == 0
    )


async def test_a_waiver_whose_test_passed_meanwhile_is_blocked_and_skipped(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    await login(client, "rm@demo.local")
    item = await _approval(client, (await _ask(client, test.id)).json()["id"])
    # Restated figures: the period now passes.
    await session.execute(
        update(CovenantTest)
        .where(CovenantTest.id == test.id)
        .values(status=CovenantTestStatus.PASSED)
    )
    await session.commit()
    try:
        await login(other, "credit@demo.local")
        body = (await other.get(f"/api/approvals/{item['id']}")).json()
        assert body["approve_blocker"] and "You can reject this" in body["approve_blocker"]
        resolve = f"/api/approvals/{item['id']}/resolve"
        assert (await other.post(resolve, json={"decision": "APPROVE"})).status_code == 409
        r = await other.post(resolve, json={"decision": "REJECT", "note": "Figures restated"})
        assert r.status_code == 200
        assert await session.scalar(select(func.count()).select_from(CovenantWaiver)) == 0
    finally:
        await session.execute(
            update(CovenantTest)
            .where(CovenantTest.id == test.id)
            .values(status=CovenantTestStatus.BREACHED)
        )
        await session.commit()


async def _later_test(
    session: AsyncSession, test: CovenantTest, status: CovenantTestStatus
) -> CovenantTest:
    """A test of the same covenant at its next scheduled date, as the scan would record it."""
    facility = await session.get(Facility, test.facility_id)
    assert facility is not None
    covenant = covenants.covenant_on(facility, test.covenant_key)
    assert covenant is not None
    until = test.test_date + timedelta(days=100)
    [when] = [d for d in covenants.scheduled_dates(facility, covenant, until) if d > test.test_date]
    later = CovenantTest(
        id=covenants.row_id(facility.id, test.covenant_key, when),
        facility_id=facility.id,
        covenant_key=test.covenant_key,
        test_date=when,
        metric=test.metric,
        operator=test.operator,
        threshold=test.threshold,
        value=test.value,
        status=status,
        tested_at=utcnow(),
    )
    session.add(later)
    await session.commit()
    return later


async def test_only_the_latest_testable_test_can_be_waived(
    client: AsyncClient, session: AsyncSession
) -> None:
    """A waiver runs from its test's date, so one asked on an older breach would also waive the
    later breaches (and resolve their alerts) that the reviewer never sees."""
    test = await _breached(session)
    url = f"/api/facilities/{PEARL_TL}/covenants"
    await login(client, "rm@demo.local")
    [tests] = [c["tests"] for c in (await client.get(url)).json()["covenants"]]
    assert [t["latest"] for t in tests if t["id"] == str(test.id)] == [True]
    assert sum(t["latest"] for t in tests) == 1
    later = await _later_test(session, test, CovenantTestStatus.PASSED)
    later_id = later.id
    try:
        r = await _ask(client, test.id)
        assert r.status_code == 409 and "only the latest test" in r.json()["detail"]
        [tests] = [c["tests"] for c in (await client.get(url)).json()["covenants"]]
        assert [t["id"] for t in tests if t["latest"]] == [str(later_id)]
    finally:
        await session.execute(delete(CovenantTest).where(CovenantTest.id == later_id))
        await session.commit()


async def test_a_waiver_is_blocked_and_skipped_once_a_later_test_is_recorded(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    await login(client, "rm@demo.local")
    item = await _approval(client, (await _ask(client, test.id)).json()["id"])
    later = await _later_test(session, test, CovenantTestStatus.BREACHED)
    later_id = later.id
    try:
        await login(other, "credit@demo.local")
        body = (await other.get(f"/api/approvals/{item['id']}")).json()
        assert body["approve_blocker"] and "later test" in body["approve_blocker"]
        resolve = f"/api/approvals/{item['id']}/resolve"
        assert (await other.post(resolve, json={"decision": "APPROVE"})).status_code == 409
        r = await other.post(resolve, json={"decision": "REJECT", "note": "Ask on the latest"})
        assert r.status_code == 200
        assert await session.scalar(select(func.count()).select_from(CovenantWaiver)) == 0
        session.expire_all()
        stored = await session.get(CovenantTest, later_id)
        assert stored is not None and stored.status == CovenantTestStatus.BREACHED
    finally:
        await session.execute(delete(CovenantTest).where(CovenantTest.id == later_id))
        await session.commit()


async def test_a_breach_from_terms_a_renewal_replaced_cant_be_waived(
    client: AsyncClient, other: AsyncClient, session: AsyncSession
) -> None:
    test = await _breached(session)
    await login(client, "rm@demo.local")
    item = await _approval(client, (await _ask(client, test.id)).json()["id"])
    facility = await session.get(Facility, PEARL_TL)
    assert facility is not None
    seeded = list(facility.covenants or [])
    # A renewal kept the key but made the covenant ANNUAL from today: the quarterly breach is
    # history, so a new request is refused and the waiting one can't be approved.
    facility.covenants = [
        {**c, "frequency": "ANNUAL", "effective_from": utcnow().date().isoformat()} for c in seeded
    ]
    await session.commit()
    try:
        await login(other, "credit@demo.local")
        body = (await other.get(f"/api/approvals/{item['id']}")).json()
        assert body["approve_blocker"] and "current terms" in body["approve_blocker"]
        resolve = f"/api/approvals/{item['id']}/resolve"
        assert (await other.post(resolve, json={"decision": "APPROVE"})).status_code == 409
        r = await other.post(resolve, json={"decision": "REJECT", "note": "Renewed since"})
        assert r.status_code == 200
        r = await _ask(client, test.id)
        assert r.status_code == 409 and "current terms" in r.json()["detail"]
        assert await session.scalar(select(func.count()).select_from(CovenantWaiver)) == 0
        # The schedule marks the old test as history, so the page offers no waiver for it.
        schedule = (await client.get(f"/api/facilities/{PEARL_TL}/covenants")).json()
        [old_test] = [t for t in schedule["covenants"][0]["tests"] if t["id"] == str(test.id)]
        assert old_test["in_force"] is False
    finally:
        facility.covenants = seeded
        await session.commit()


async def test_a_scan_never_writes_back_a_waiver_approved_while_it_ran(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A waiver approved after the scan read the data but before it wrote: the scan keeps the
    test WAIVED and raises no new breach alert for the waived period."""
    from app.agents.graphs import ews
    from app.db.session import get_sessionmaker

    test = await _breached(session)
    test_id, test_date = test.id, test.test_date
    real = ews.load_inputs

    async def load_then_waive(*args: Any, **kwargs: Any) -> Any:
        inputs = await real(*args, **kwargs)
        # What the waiver applier does, committed between the scan's read and its write.
        async with get_sessionmaker()() as other_session:
            waiver = CovenantWaiver(
                id=uuid.uuid4(),
                facility_id=PEARL_TL,
                covenant_key=KEY,
                valid_from=test_date,
                valid_until=utcnow().date() + timedelta(days=90),
                note=NOTE,
            )
            other_session.add(waiver)
            await other_session.flush()
            await other_session.execute(
                update(CovenantTest)
                .where(CovenantTest.id == test_id)
                .values(status=CovenantTestStatus.WAIVED, waiver_id=waiver.id)
            )
            await other_session.commit()
        return inputs

    monkeypatch.setattr(ews, "load_inputs", load_then_waive)
    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert scan["status"] == "COMPLETED", scan
    found = next(e for e in scan["trace"] if e.get("name") == "scan_portfolio")["output"]
    assert "COVENANT_BREACH" in found[str(PEARL)]  # worked out before the waiver
    wrote = next(e for e in scan["trace"] if e.get("name") == "create_ews_records")["output"]
    assert wrote["covenant_breaches_dropped"] == 1
    session.expire_all()
    stored = await session.get(CovenantTest, test_id)
    assert stored is not None and stored.status == CovenantTestStatus.WAIVED
    assert stored.waiver_id is not None
    breach_alerts = await session.scalar(
        select(func.count())
        .select_from(EarlyWarningSignal)
        .where(
            EarlyWarningSignal.company_id == PEARL,
            EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
        )
    )
    assert breach_alerts == 0
    # The watchlist rule saw the waived test, so it proposes nothing for a covenant breach.
    for proposal in scan["result"]["watchlist_proposals"]:
        assert proposal["company_id"] != str(PEARL)


async def test_recording_never_undoes_a_waiver_that_still_exists(session: AsyncSession) -> None:
    test = await _breached(session)
    test_id = test.id
    stale = {
        "id": str(test.id),
        "facility_id": str(test.facility_id),
        "covenant_key": test.covenant_key,
        "test_date": test.test_date.isoformat(),
        "metric": test.metric,
        "operator": test.operator,
        "threshold": str(test.threshold),
        "value": None if test.value is None else str(test.value),
        "status": "BREACHED",
        "waiver_id": None,
    }
    waiver = CovenantWaiver(
        id=uuid.uuid4(),
        facility_id=PEARL_TL,
        covenant_key=KEY,
        valid_from=test.test_date,
        valid_until=utcnow().date() + timedelta(days=90),
        note=NOTE,
    )
    session.add(waiver)
    await session.flush()
    waiver_id = waiver.id
    test.status, test.waiver_id = CovenantTestStatus.WAIVED, waiver_id
    await session.commit()

    assert await covenants.record(session, [stale]) == {"added": 0, "changed": 0}
    await session.commit()
    session.expire_all()
    kept = await session.get(CovenantTest, test_id)
    assert kept is not None and kept.status == CovenantTestStatus.WAIVED

    # Once the waiver is gone, the breach is recorded again.
    await session.execute(delete(CovenantWaiver).where(CovenantWaiver.id == waiver_id))
    await session.commit()
    session.expire_all()
    assert await covenants.record(session, [stale]) == {"added": 0, "changed": 1}
    await session.commit()
    session.expire_all()
    back = await session.get(CovenantTest, test_id)
    assert back is not None and back.status == CovenantTestStatus.BREACHED
    assert back.waiver_id is None


async def test_every_covenant_test_written_or_changed_is_audited(session: AsyncSession) -> None:
    """A result the scan adds, and one it changes (here BREACHED to PASSED after restated figures),
    each get a `covenant.tested` event with the old and new value and status, by the scan for
    whoever started it. An unchanged result writes nothing."""
    rid = covenants.row_id(PEARL_TL, KEY, date(2001, 3, 31))
    result = {
        "id": str(rid),
        "facility_id": str(PEARL_TL),
        "covenant_key": KEY,
        "test_date": "2001-03-31",
        "metric": "DSCR",
        "operator": ">=",
        "threshold": "1.25",
        "value": "1.10",
        "status": "BREACHED",
        "waiver_id": None,
    }
    starter = sid("user", "rm")

    async def events() -> list[AuditEvent]:
        return list(
            await session.scalars(
                select(AuditEvent)
                .where(AuditEvent.action == "covenant.tested", AuditEvent.entity_id == str(rid))
                .order_by(AuditEvent.seq)
            )
        )

    try:
        out = await covenants.record(
            session, [result], actor_agent="ews_scan", actor_user_id=starter
        )
        assert out == {"added": 1, "changed": 0}
        restated = {**result, "value": "1.40", "status": "PASSED"}
        assert await covenants.record(session, [restated], actor_agent="ews_scan") == {
            "added": 0,
            "changed": 1,
        }
        assert await covenants.record(session, [restated]) == {"added": 0, "changed": 0}
        await session.commit()
        added, changed = await events()
        assert added.actor_agent == "ews_scan" and added.actor_user_id == starter
        assert added.payload["from"] is None
        assert added.payload["to"] == {"value": "1.1000", "status": "BREACHED", "waiver_id": None}
        assert added.payload["facility_id"] == str(PEARL_TL)
        assert added.payload["covenant_key"] == KEY and added.payload["test_date"] == "2001-03-31"
        assert changed.payload["from"] == added.payload["to"]
        assert changed.payload["to"] == {"value": "1.4000", "status": "PASSED", "waiver_id": None}
    finally:
        await session.execute(delete(CovenantTest).where(CovenantTest.id == rid))
        await session.commit()


async def test_the_scan_adopts_a_legacy_breach_alert_under_investigation(
    client: AsyncClient, session: AsyncSession
) -> None:
    """An old-form breach alert that was escalated (INVESTIGATING) keeps its status through the
    covenant-tests migration, tagged with its facility; the first scan adopts it (cites the
    covenant test) instead of raising a second alert and a second escalation. One the migration
    closed as superseded gets its audit event at that scan."""
    from app.agents.graphs import ews as ews_graph

    latest_id = (await _breached(session)).id
    snapshot = uuid.uuid4()
    legacy = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=PEARL,
        trigger=EwsTrigger.COVENANT_BREACH,
        severity=Severity.HIGH,
        status=EwsStatus.INVESTIGATING,
        metrics={
            "source_record_ids": [str(PEARL_TL), str(snapshot)],
            ews_graph.LEGACY_FACILITY: str(PEARL_TL),
        },
        detected_at=utcnow() - timedelta(days=40),
    )
    closed = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=PEARL,
        trigger=EwsTrigger.COVENANT_BREACH,
        severity=Severity.HIGH,
        status=EwsStatus.RESOLVED,
        resolution_note="Superseded",
        resolved_at=utcnow(),
        metrics={
            "source_record_ids": [str(uuid.uuid4()), str(uuid.uuid4())],
            ews_graph.LEGACY_SUPERSEDED: True,
        },
        detected_at=utcnow() - timedelta(days=60),
    )
    legacy_id, closed_id = legacy.id, closed.id
    session.add_all([legacy, closed])
    await session.commit()

    await login(client, "rm@demo.local")
    r = await client.post("/api/agents/ews-scan")
    scan = (await client.get(f"/api/agent-runs/{r.json()['id']}")).json()
    assert scan["status"] == "COMPLETED", scan
    session.expire_all()
    breaches = list(
        await session.scalars(
            select(EarlyWarningSignal).where(
                EarlyWarningSignal.company_id == PEARL,
                EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
                EarlyWarningSignal.status != EwsStatus.RESOLVED,
            )
        )
    )
    assert [s.id for s in breaches] == [legacy_id]
    adopted = breaches[0]
    assert adopted.status == EwsStatus.INVESTIGATING
    assert adopted.metrics["source_record_ids"] == [str(PEARL_TL), str(latest_id)]
    assert ews_graph.LEGACY_FACILITY not in adopted.metrics
    # No review was started for the breach credit already investigates.
    for review in scan["result"]["reviews"]:
        assert str(legacy_id) not in review["signal_ids"]
    event = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "ews.adopted", AuditEvent.entity_id == str(legacy_id)
        )
    )
    assert event is not None and event.payload["status"] == "INVESTIGATING"

    # The superseded one: audited once, tag dropped.
    gone = await session.get(EarlyWarningSignal, closed_id)
    assert gone is not None and ews_graph.LEGACY_SUPERSEDED not in gone.metrics
    events = list(
        await session.scalars(
            select(AuditEvent).where(
                AuditEvent.action == "ews.resolved", AuditEvent.entity_id == str(closed_id)
            )
        )
    )
    assert len(events) == 1 and events[0].payload["to"] == "RESOLVED"
    assert "migration" in events[0].payload["via"]
    r = await client.post("/api/agents/ews-scan")
    assert r.status_code == 202
    count = await session.scalar(
        select(func.count())
        .select_from(AuditEvent)
        .where(AuditEvent.action == "ews.resolved", AuditEvent.entity_id == str(closed_id))
    )
    assert count == 1
