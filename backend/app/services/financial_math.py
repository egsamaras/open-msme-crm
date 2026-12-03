"""Deterministic financial calculations (SPEC 4.1, rule 3).

Pure functions on `Decimal`. No I/O, no floats, no LLM. Every number an agent narrates comes from
here. Functions return `None` when a ratio is undefined (for example a zero denominator) rather
than inventing a value, and callers must show that as "not available".

Ratios are rounded to 4 decimal places, percentages to 2, half-up.
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal, Protocol

RATIO_Q = Decimal("0.0001")
PCT_Q = Decimal("0.01")
ZERO = Decimal(0)
HUNDRED = Decimal(100)

Operator = Literal[">=", ">", "<=", "<"]
Metric = Literal["DSCR", "DEBT_TO_EQUITY", "DEBT_TO_EBITDA", "CURRENT_RATIO"]
Frequency = Literal["QUARTERLY", "ANNUAL"]


def _ratio(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == ZERO:
        return None
    return (numerator / denominator).quantize(RATIO_Q, rounding=ROUND_HALF_UP)


def _pct(numerator: Decimal, denominator: Decimal) -> Decimal | None:
    if denominator == ZERO:
        return None
    return (numerator / denominator * HUNDRED).quantize(PCT_Q, rounding=ROUND_HALF_UP)


def debt_service(interest: Decimal, principal: Decimal) -> Decimal:
    return interest + principal


def dscr(ebitda: Decimal, interest: Decimal, principal: Decimal) -> Decimal | None:
    """Debt service coverage: EBITDA / (interest + principal). None with no debt service."""
    return _ratio(ebitda, debt_service(interest, principal))


def pro_forma_dscr(
    ebitda: Decimal, interest: Decimal, principal: Decimal, new_debt_service: Decimal
) -> Decimal | None:
    """DSCR if a new facility's debt service (same period) is added to the existing one."""
    return _ratio(ebitda, debt_service(interest, principal) + new_debt_service)


def debt_to_equity(total_debt: Decimal, total_equity: Decimal) -> Decimal | None:
    """Leverage. None when equity is zero or negative, where the ratio is meaningless."""
    if total_equity <= ZERO:
        return None
    return _ratio(total_debt, total_equity)


def debt_to_ebitda(total_debt: Decimal, annual_ebitda: Decimal) -> Decimal | None:
    """None when EBITDA is zero or negative (the business can't service debt from earnings)."""
    if annual_ebitda <= ZERO:
        return None
    return _ratio(total_debt, annual_ebitda)


def current_ratio(current_assets: Decimal, current_liabilities: Decimal) -> Decimal | None:
    return _ratio(current_assets, current_liabilities)


def utilization_pct(utilized: Decimal, limit: Decimal) -> Decimal | None:
    return _pct(utilized, limit)


def pct_change(old: Decimal, new: Decimal) -> Decimal | None:
    """Percentage change from old to new; negative is a fall. None when old is zero."""
    return _pct(new - old, old)


def annualise_monthly(values: Sequence[Decimal]) -> Decimal | None:
    """Average of monthly values times 12. None for an empty series."""
    if not values:
        return None
    return sum(values, ZERO) / len(values) * 12


def days_continuously_above(points: Sequence[tuple[date, Decimal]], threshold: Decimal) -> int:
    """Length in days of the run of points strictly above `threshold` that ends at the latest point.

    Points are (date, value) pairs in any order. Returns 0 if the latest point is not above the
    threshold. With weekly points, six consecutive weeks above the line give 35 days.
    """
    ordered = sorted(points)
    if not ordered or ordered[-1][1] <= threshold:
        return 0
    start = ordered[-1][0]
    for as_of, value in reversed(ordered):
        if value <= threshold:
            break
        start = as_of
    return (ordered[-1][0] - start).days


def add_months(d: date, months: int) -> date:
    """`d` moved by whole calendar months, kept inside the target month: 31 January plus one month
    is 28 (or 29) February. Negative `months` go back."""
    index = d.year * 12 + d.month - 1 + months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def period_months(frequency: Frequency) -> int:
    """Months in one covenant test period: 3 for QUARTERLY, 12 for ANNUAL."""
    return 3 if frequency == "QUARTERLY" else 12


def _test_months(frequency: Frequency) -> tuple[int, ...]:
    return (3, 6, 9, 12) if frequency == "QUARTERLY" else (12,)


def covenant_test_dates(start: date, frequency: Frequency, until: date) -> list[date]:
    """Covenant test dates: calendar quarter-ends (QUARTERLY) or 31 December (ANNUAL) strictly
    after `start`, up to and including `until`, oldest first."""
    out: list[date] = []
    for year in range(start.year, until.year + 1):
        for month in _test_months(frequency):
            d = month_end(year, month)
            if start < d <= until:
                out.append(d)
    return out


def next_test_date(start: date, frequency: Frequency, today: date) -> date:
    """The first covenant test date after both `start` and `today`."""
    after = max(start, today)
    year = after.year
    while True:
        for month in _test_months(frequency):
            d = month_end(year, month)
            if d > after:
                return d
        year += 1


@dataclass(frozen=True)
class PeriodInputs:
    """Several monthly snapshots as one period: flows summed, balances at the period end."""

    ebitda: Decimal
    interest_expense: Decimal
    principal_repayment: Decimal
    total_debt: Decimal
    total_equity: Decimal
    current_assets: Decimal
    current_liabilities: Decimal


def aggregate_period(snapshots: Sequence["SnapshotInputs"]) -> PeriodInputs:
    """One period from monthly snapshots, oldest first: EBITDA, interest and principal are
    summed; debt, equity and current assets and liabilities are taken at the last month. Test it
    with `snapshot_ratios(..., months_in_period=len(snapshots))`."""
    if not snapshots:
        raise ValueError("a period needs at least one snapshot")
    last = snapshots[-1]
    return PeriodInputs(
        ebitda=sum((s.ebitda for s in snapshots), ZERO),
        interest_expense=sum((s.interest_expense for s in snapshots), ZERO),
        principal_repayment=sum((s.principal_repayment for s in snapshots), ZERO),
        total_debt=last.total_debt,
        total_equity=last.total_equity,
        current_assets=last.current_assets,
        current_liabilities=last.current_liabilities,
    )


def lendable_value(value: Decimal, haircut_pct: Decimal) -> Decimal:
    """What security is worth to the bank after a haircut: `value * (100 - haircut) / 100`,
    2 decimal places. A 100% haircut (a personal guarantee) leaves nothing."""
    if value < ZERO:
        raise ValueError("value must not be negative")
    if not ZERO <= haircut_pct <= HUNDRED:
        raise ValueError("haircut_pct must be between 0 and 100")
    return (value * (HUNDRED - haircut_pct) / HUNDRED).quantize(PCT_Q, rounding=ROUND_HALF_UP)


def security_coverage_pct(lendable_values: Sequence[Decimal], exposure: Decimal) -> Decimal | None:
    """Security coverage: the sum of lendable values as a percentage of the exposure. None when
    there is no exposure to cover."""
    if exposure <= ZERO:
        return None
    return _pct(sum(lendable_values, ZERO), exposure)


def ltv_pct(exposure: Decimal, market_value: Decimal) -> Decimal | None:
    """Loan to value: exposure as a percentage of the security's market value. None when there
    is no value to lend against."""
    if market_value <= ZERO:
        return None
    return _pct(exposure, market_value)


def convert(amount: Decimal, from_per_usd: Decimal, to_per_usd: Decimal) -> Decimal:
    """Convert an amount between currencies through USD: `amount / from_per_usd * to_per_usd`,
    2 decimal places, half-up. Rates are units of each currency per 1 USD."""
    if from_per_usd <= ZERO or to_per_usd <= ZERO:
        raise ValueError("rates must be positive")
    return (amount / from_per_usd * to_per_usd).quantize(PCT_Q, rounding=ROUND_HALF_UP)


def share_pct(part: Decimal, whole: Decimal) -> Decimal | None:
    """`part` as a percentage of `whole`. None when there is no whole to share."""
    if whole <= ZERO:
        return None
    return _pct(part, whole)


def covenant_passes(value: Decimal | None, operator: Operator, threshold: Decimal) -> bool | None:
    """Test a covenant. None when the metric itself is undefined, so it can't be tested."""
    if value is None:
        return None
    match operator:
        case ">=":
            return value >= threshold
        case ">":
            return value > threshold
        case "<=":
            return value <= threshold
        case "<":
            return value < threshold


class SnapshotInputs(Protocol):
    """The raw inputs of a FinancialSnapshot (the ORM model satisfies this)."""

    @property
    def ebitda(self) -> Decimal: ...
    @property
    def interest_expense(self) -> Decimal: ...
    @property
    def principal_repayment(self) -> Decimal: ...
    @property
    def total_debt(self) -> Decimal: ...
    @property
    def total_equity(self) -> Decimal: ...
    @property
    def current_assets(self) -> Decimal: ...
    @property
    def current_liabilities(self) -> Decimal: ...


@dataclass(frozen=True)
class SnapshotRatios:
    dscr: Decimal | None
    debt_to_equity: Decimal | None
    debt_to_ebitda: Decimal | None
    current_ratio: Decimal | None

    def metric(self, name: Metric) -> Decimal | None:
        return {
            "DSCR": self.dscr,
            "DEBT_TO_EQUITY": self.debt_to_equity,
            "DEBT_TO_EBITDA": self.debt_to_ebitda,
            "CURRENT_RATIO": self.current_ratio,
        }[name]


def snapshot_ratios(s: SnapshotInputs, *, months_in_period: int = 1) -> SnapshotRatios:
    """Ratios for one snapshot. `months_in_period` annualises EBITDA (1 = monthly, 12 = annual)."""
    if months_in_period < 1:
        raise ValueError("months_in_period must be at least 1")
    annual_ebitda = s.ebitda * 12 / months_in_period
    return SnapshotRatios(
        dscr=dscr(s.ebitda, s.interest_expense, s.principal_repayment),
        debt_to_equity=debt_to_equity(s.total_debt, s.total_equity),
        debt_to_ebitda=debt_to_ebitda(s.total_debt, annual_ebitda),
        current_ratio=current_ratio(s.current_assets, s.current_liabilities),
    )


def monthly_debt_service(amount: Decimal, rate_pct: Decimal, tenor_months: int | None) -> Decimal:
    """Monthly debt service of a new facility: straight-line principal plus monthly interest.

    `tenor_months=None` means a revolving line serviced interest-only. Deliberately simple and
    conservative for pro-forma DSCR (interest on the full amount every month). 2 decimal places.
    """
    if tenor_months is not None and tenor_months < 1:
        raise ValueError("tenor_months must be at least 1")
    interest = amount * rate_pct / HUNDRED / 12
    principal = amount / tenor_months if tenor_months else ZERO
    return (principal + interest).quantize(PCT_Q, rounding=ROUND_HALF_UP)


def spread_pct(values: Sequence[Decimal]) -> Decimal | None:
    """(max - min) / max as a percentage: how far a series dips below its peak. None if empty."""
    if not values:
        return None
    peak = max(values)
    if peak <= ZERO:
        return None
    return _pct(peak - min(values), peak)


def _band(
    value: Decimal | None, bands: Sequence[tuple[Decimal, int]], worst: int, *, high_is_good: bool
) -> int:
    if value is None:
        return worst
    for limit, points in bands:
        if (value >= limit) if high_is_good else (value <= limit):
            return points
    return worst


def indicative_risk_grade(
    dscr_value: Decimal | None,
    debt_to_ebitda_value: Decimal | None,
    current_ratio_value: Decimal | None,
) -> int:
    """A transparent scorecard grade from 1 (strongest) to 10 (weakest).

    Indicative only: it orders cases for a credit officer and never decides anything. A ratio that
    can't be computed scores as weak, because missing evidence is not comfort.
    """
    points = _band(
        dscr_value,
        [(Decimal("2.0"), 0), (Decimal("1.5"), 1), (Decimal("1.25"), 2), (Decimal("1.0"), 3)],
        4,
        high_is_good=True,
    )
    points += _band(
        debt_to_ebitda_value,
        [(Decimal("2"), 0), (Decimal("3"), 1), (Decimal("4"), 2), (Decimal("5"), 3)],
        4,
        high_is_good=False,
    )
    points += _band(
        current_ratio_value,
        [(Decimal("1.5"), 0), (Decimal("1.2"), 1), (Decimal("1.0"), 2)],
        3,
        high_is_good=True,
    )
    return 1 + (points * 9 + 5) // 11
