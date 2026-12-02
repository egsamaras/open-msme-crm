"""financial_math must stay at 100% coverage (CLAUDE.md). Edge cases first."""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal as D

import pytest

from app.services import financial_math as fm


def test_dscr_basic_and_rounding() -> None:
    assert fm.dscr(D("150"), D("40"), D("60")) == D("1.5000")
    assert fm.dscr(D("100"), D("3"), D("0")) == D("33.3333")  # half-up at 4 dp
    assert fm.dscr(D("2"), D("3"), D("0")) == D("0.6667")


def test_dscr_zero_debt_service_is_undefined() -> None:
    assert fm.dscr(D("100"), D("0"), D("0")) is None


def test_dscr_negative_ebitda_is_reported_not_hidden() -> None:
    assert fm.dscr(D("-50"), D("25"), D("25")) == D("-1.0000")


def test_pro_forma_dscr_adds_new_debt_service() -> None:
    assert fm.pro_forma_dscr(D("150"), D("40"), D("60"), D("50")) == D("1.0000")
    assert fm.pro_forma_dscr(D("150"), D("0"), D("0"), D("0")) is None


@pytest.mark.parametrize(
    ("equity", "expected"),
    [
        (D("50"), D("2.0000")),
        (D("0"), None),
        (D("-10"), None),
    ],
)
def test_debt_to_equity(equity: D, expected: D | None) -> None:
    assert fm.debt_to_equity(D("100"), equity) == expected


@pytest.mark.parametrize(
    ("ebitda", "expected"),
    [
        (D("40"), D("2.5000")),
        (D("0"), None),
        (D("-5"), None),
    ],
)
def test_debt_to_ebitda(ebitda: D, expected: D | None) -> None:
    assert fm.debt_to_ebitda(D("100"), ebitda) == expected


def test_current_ratio() -> None:
    assert fm.current_ratio(D("240"), D("180")) == D("1.3333")
    assert fm.current_ratio(D("240"), D("0")) is None


def test_utilization_pct() -> None:
    assert fm.utilization_pct(D("925"), D("1000")) == D("92.50")
    assert fm.utilization_pct(D("1"), D("3")) == D("33.33")
    assert fm.utilization_pct(D("10"), D("0")) is None


def test_pct_change() -> None:
    assert fm.pct_change(D("100"), D("70")) == D("-30.00")
    assert fm.pct_change(D("100"), D("125")) == D("25.00")
    assert fm.pct_change(D("0"), D("10")) is None


def test_annualise_monthly() -> None:
    assert fm.annualise_monthly([D("10"), D("20")]) == D("180")
    assert fm.annualise_monthly([]) is None


def _weekly(values: list[str], end: date = date(2026, 11, 16)) -> list[tuple[date, D]]:
    n = len(values)
    return [(end - timedelta(weeks=n - 1 - i), D(v)) for i, v in enumerate(values)]


def test_days_continuously_above_counts_the_trailing_run() -> None:
    points = _weekly(["80", "95", "85", "93", "94", "95", "96", "97", "92.5"])
    assert fm.days_continuously_above(points, D("90")) == 35  # last 6 weekly points


def test_days_continuously_above_ignores_input_order() -> None:
    points = _weekly(["91", "92", "93"])
    assert fm.days_continuously_above(list(reversed(points)), D("90")) == 14


def test_days_continuously_above_is_strict_and_zero_when_latest_not_above() -> None:
    assert fm.days_continuously_above(_weekly(["95", "95", "90"]), D("90")) == 0
    assert fm.days_continuously_above([], D("90")) == 0
    assert fm.days_continuously_above(_weekly(["95"]), D("90")) == 0  # a single point spans 0 days


@pytest.mark.parametrize(
    ("value", "op", "expected"),
    [
        (D("1.25"), ">=", True),
        (D("1.2499"), ">=", False),
        (D("1.25"), ">", False),
        (D("1.26"), ">", True),
        (D("3.5"), "<=", True),
        (D("3.5"), "<", False),
        (None, ">=", None),
    ],
)
def test_covenant_passes(value: D | None, op: fm.Operator, expected: bool | None) -> None:
    assert fm.covenant_passes(value, op, D("1.25") if op in (">=", ">") else D("3.5")) is expected


@dataclass
class Snap:
    ebitda: D = D("30")
    interest_expense: D = D("5")
    principal_repayment: D = D("15")
    total_debt: D = D("720")
    total_equity: D = D("400")
    current_assets: D = D("300")
    current_liabilities: D = D("200")


def test_snapshot_ratios_monthly_annualises_ebitda() -> None:
    r = fm.snapshot_ratios(Snap())
    assert r.dscr == D("1.5000")
    assert r.debt_to_equity == D("1.8000")
    assert r.debt_to_ebitda == D("2.0000")  # 720 / (30 * 12)
    assert r.current_ratio == D("1.5000")
    assert r.metric("DSCR") == r.dscr
    assert r.metric("CURRENT_RATIO") == r.current_ratio


def test_snapshot_ratios_annual_period() -> None:
    r = fm.snapshot_ratios(Snap(ebitda=D("360")), months_in_period=12)
    assert r.debt_to_ebitda == D("2.0000")
    assert r.metric("DEBT_TO_EBITDA") == r.debt_to_ebitda
    assert r.metric("DEBT_TO_EQUITY") == r.debt_to_equity


def test_snapshot_ratios_rejects_bad_period() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        fm.snapshot_ratios(Snap(), months_in_period=0)


# ---- Phase 4 additions ----


def test_monthly_debt_service_straight_line() -> None:
    # 120,000 over 12 months at 6%: 10,000 principal + 600 interest.
    assert fm.monthly_debt_service(D("120000"), D("6"), 12) == D("10600.00")
    assert fm.monthly_debt_service(D("100000"), D("0"), 3) == D("33333.33")
    # Revolving line: interest only.
    assert fm.monthly_debt_service(D("120000"), D("6"), None) == D("600.00")


def test_monthly_debt_service_rejects_zero_tenor() -> None:
    with pytest.raises(ValueError):
        fm.monthly_debt_service(D("1"), D("1"), 0)


def test_spread_pct() -> None:
    assert fm.spread_pct([D("100"), D("80"), D("90")]) == D("20.00")
    assert fm.spread_pct([]) is None
    assert fm.spread_pct([D("0"), D("0")]) is None


@pytest.mark.parametrize(
    ("dscr", "lev", "cr", "grade"),
    [
        (D("2.5"), D("1.5"), D("2"), 1),  # strongest on every measure
        (D("1.6"), D("2.5"), D("1.3"), 3),  # 1 + 1 + 1 = 3 points
        (D("1.1"), D("4.5"), D("1.1"), 8),  # 3 + 3 + 2 = 8 points
        (D("0.8"), D("6"), D("0.9"), 10),  # weakest on every measure
        (None, None, None, 10),  # nothing computable scores as weak
    ],
)
def test_indicative_risk_grade(dscr: D | None, lev: D | None, cr: D | None, grade: int) -> None:
    assert fm.indicative_risk_grade(dscr, lev, cr) == grade


@pytest.mark.parametrize(
    ("start", "months", "expected"),
    [
        (date(2026, 12, 2), 12, date(2027, 12, 2)),
        (date(2026, 1, 31), 1, date(2026, 2, 28)),
        (date(2028, 1, 31), 1, date(2028, 2, 29)),
        (date(2026, 11, 30), 3, date(2027, 2, 28)),
        (date(2026, 3, 31), -1, date(2026, 2, 28)),
        (date(2026, 1, 15), -13, date(2024, 12, 15)),
        (date(2026, 5, 31), 0, date(2026, 5, 31)),
    ],
)
def test_add_months_keeps_inside_the_target_month(start: date, months: int, expected: date) -> None:
    assert fm.add_months(start, months) == expected


@pytest.mark.parametrize(
    ("value", "haircut", "expected"),
    [
        (D("1000"), D("0"), D("1000.00")),
        (D("1000"), D("30"), D("700.00")),
        (D("333.33"), D("50"), D("166.67")),  # half-up
        (D("1000"), D("100"), D("0.00")),
        (D("0"), D("30"), D("0.00")),
    ],
)
def test_lendable_value_applies_the_haircut(value: D, haircut: D, expected: D) -> None:
    assert fm.lendable_value(value, haircut) == expected


@pytest.mark.parametrize(
    ("value", "haircut"), [(D("-1"), D("0")), (D("1"), D("-0.01")), (D("1"), D("100.01"))]
)
def test_lendable_value_refuses_impossible_inputs(value: D, haircut: D) -> None:
    with pytest.raises(ValueError):
        fm.lendable_value(value, haircut)


def test_security_coverage_pct() -> None:
    assert fm.security_coverage_pct([D("700"), D("500")], D("1000")) == D("120.00")
    assert fm.security_coverage_pct([], D("1000")) == D("0.00")
    assert fm.security_coverage_pct([D("1")], D("3")) == D("33.33")
    assert fm.security_coverage_pct([D("700")], D("0")) is None
    assert fm.security_coverage_pct([D("700")], D("-5")) is None


def test_ltv_pct() -> None:
    assert fm.ltv_pct(D("600"), D("1000")) == D("60.00")
    assert fm.ltv_pct(D("1500"), D("1000")) == D("150.00")
    assert fm.ltv_pct(D("0"), D("1000")) == D("0.00")
    assert fm.ltv_pct(D("600"), D("0")) is None


def test_convert_goes_through_usd_and_rounds_half_up() -> None:
    # 376 BHD = 1000 USD = 3750 SAR.
    assert fm.convert(D("376"), D("0.376"), D("3.75")) == D("3750.00")
    assert fm.convert(D("3750"), D("3.75"), D("0.376")) == D("376.00")
    assert fm.convert(D("100"), D("1"), D("1")) == D("100.00")
    assert fm.convert(D("0.005"), D("1"), D("1")) == D("0.01")
    assert fm.convert(D("0"), D("3.75"), D("0.376")) == D("0.00")


@pytest.mark.parametrize(("frm", "to"), [(D("0"), D("1")), (D("1"), D("0")), (D("-1"), D("1"))])
def test_convert_refuses_rates_that_are_not_positive(frm: D, to: D) -> None:
    with pytest.raises(ValueError):
        fm.convert(D("10"), frm, to)


def test_share_pct() -> None:
    assert fm.share_pct(D("25"), D("100")) == D("25.00")
    assert fm.share_pct(D("1"), D("3")) == D("33.33")
    assert fm.share_pct(D("0"), D("100")) == D("0.00")
    assert fm.share_pct(D("5"), D("0")) is None
    assert fm.share_pct(D("5"), D("-1")) is None


def test_period_months() -> None:
    assert fm.period_months("QUARTERLY") == 3
    assert fm.period_months("ANNUAL") == 12


def test_covenant_test_dates_are_quarter_ends_after_the_start() -> None:
    assert fm.covenant_test_dates(date(2026, 2, 10), "QUARTERLY", date(2026, 12, 2)) == [
        date(2026, 3, 31),
        date(2026, 6, 30),
        date(2026, 9, 30),
    ]
    # Strictly after the start, up to and including the last day.
    assert fm.covenant_test_dates(date(2026, 3, 31), "QUARTERLY", date(2026, 9, 30)) == [
        date(2026, 6, 30),
        date(2026, 9, 30),
    ]
    assert fm.covenant_test_dates(date(2026, 12, 2), "QUARTERLY", date(2026, 12, 2)) == []


def test_covenant_test_dates_annual_and_across_years() -> None:
    assert fm.covenant_test_dates(date(2023, 12, 31), "ANNUAL", date(2026, 12, 30)) == [
        date(2024, 12, 31),
        date(2025, 12, 31),
    ]
    assert fm.covenant_test_dates(date(2025, 11, 1), "QUARTERLY", date(2026, 4, 1)) == [
        date(2025, 12, 31),
        date(2026, 3, 31),
    ]


def test_next_test_date() -> None:
    assert fm.next_test_date(date(2024, 5, 1), "QUARTERLY", date(2026, 12, 2)) == date(2026, 12, 31)
    assert fm.next_test_date(date(2024, 5, 1), "QUARTERLY", date(2026, 12, 31)) == date(2027, 3, 31)
    assert fm.next_test_date(date(2024, 5, 1), "ANNUAL", date(2026, 12, 31)) == date(2027, 12, 31)
    # A facility starting later is first tested after its start.
    assert fm.next_test_date(date(2027, 2, 1), "QUARTERLY", date(2026, 12, 2)) == date(2027, 3, 31)
    # Month-end edge: 30 June start, quarterly, first test is 30 September.
    assert fm.next_test_date(date(2026, 6, 30), "QUARTERLY", date(2026, 6, 1)) == date(2026, 9, 30)


def test_aggregate_period_sums_flows_and_takes_balances_at_the_end() -> None:
    first = Snap(ebitda=D("30"), interest_expense=D("5"), principal_repayment=D("15"))
    last = Snap(
        ebitda=D("10"),
        interest_expense=D("5"),
        principal_repayment=D("15"),
        total_debt=D("500"),
        current_assets=D("100"),
    )
    p = fm.aggregate_period([first, Snap(), last])
    assert (p.ebitda, p.interest_expense, p.principal_repayment) == (D("70"), D("15"), D("45"))
    assert (p.total_debt, p.current_assets) == (D("500"), D("100"))
    r = fm.snapshot_ratios(p, months_in_period=3)
    assert r.dscr == D("1.1667")  # 70 / (15 + 45)
    assert r.debt_to_ebitda == D("1.7857")  # 500 / (70 * 4)


def test_aggregate_period_needs_a_snapshot() -> None:
    with pytest.raises(ValueError):
        fm.aggregate_period([])
