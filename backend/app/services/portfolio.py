"""Portfolio exposure and concentration (SPEC 5). Deterministic aggregates, descriptive only.

Exposure is sanctioned limits and drawn amounts of the facilities on the accounts the user can see
(`access.visible_accounts`), read in one query. This is the only place amounts are summed across
currencies: each facility is converted to DEFAULT_CURRENCY with the illustrative table in
`services/fx.py`, and the page says so. Every sum, share and percentage comes from
`financial_math`. The thresholds only flag a share for attention; nothing here sets a limit or
makes a credit decision (SPEC 9).
"""

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Company, Facility, User
from app.models.enums import PRODUCT_LABEL, Product, Role, WatchStatus
from app.schemas.crm import (
    PortfolioBreakdown,
    PortfolioDimension,
    PortfolioFlag,
    PortfolioObligor,
    PortfolioOut,
    PortfolioSegment,
    PortfolioTotals,
)
from app.services import financial_math as fm
from app.services import fx
from app.services.access import visible_accounts

ZERO = Decimal(0)
TOP_N = 10

COUNTRY_LABEL = {
    "BH": "Bahrain",
    "SA": "Saudi Arabia",
    "AE": "United Arab Emirates",
    "KW": "Kuwait",
    "OM": "Oman",
    "QA": "Qatar",
}
WATCH_LABEL = {
    WatchStatus.STANDARD: "Standard",
    WatchStatus.WATCH: "Watch",
    WatchStatus.REMEDIAL: "Remedial",
}
# Lower numbers are lower risk (SPEC 3: internal rating 1 to 10).
RISK_BANDS = (
    ("1-3", "Rating 1 to 3", 1, 3),
    ("4-6", "Rating 4 to 6", 4, 6),
    ("7-10", "Rating 7 to 10", 7, 10),
)
# A share threshold means something only where there are many possible segments: two structures,
# three risk bands, a handful of RMs or watch levels always concentrate by construction.
THRESHOLD_DIMENSIONS: frozenset[PortfolioDimension] = frozenset({"industry", "country", "product"})
TITLES: dict[PortfolioDimension, str] = {
    "industry": "Industry",
    "country": "Country",
    "product": "Product",
    "structure": "Islamic or conventional",
    "risk_band": "Risk rating band",
    "rm": "Relationship manager",
    "watch_status": "Credit watch",
}


@dataclass(frozen=True)
class ExposureRow:
    """One facility with what the breakdowns need, amounts in the account's own currency."""

    facility_id: uuid.UUID
    company_id: uuid.UUID
    company_name: str
    country: str
    industry: str
    currency: str
    risk_rating: int
    watch_status: WatchStatus
    rm_id: uuid.UUID | None
    rm_name: str | None
    product: Product
    is_islamic: bool
    sanctioned: Decimal
    utilised: Decimal


@dataclass(frozen=True)
class _Converted:
    row: ExposureRow
    sanctioned: Decimal
    utilised: Decimal


def risk_band(rating: int) -> tuple[str, str]:
    for key, label, low, high in RISK_BANDS:
        if low <= rating <= high:
            return key, label
    return "unrated", "Not rated"


def _product_label(product: Product) -> str:
    label = PRODUCT_LABEL[product]
    return label[:1].upper() + label[1:]


def _keyers(include_rm: bool) -> dict[PortfolioDimension, Callable[[ExposureRow], tuple[str, str]]]:
    keyers: dict[PortfolioDimension, Callable[[ExposureRow], tuple[str, str]]] = {
        "industry": lambda r: (r.industry, r.industry),
        "country": lambda r: (r.country, COUNTRY_LABEL.get(r.country, r.country)),
        "product": lambda r: (r.product.value, _product_label(r.product)),
        "structure": lambda r: (
            ("ISLAMIC", "Islamic") if r.is_islamic else ("CONVENTIONAL", "Conventional")
        ),
        "risk_band": lambda r: risk_band(r.risk_rating),
        "rm": lambda r: (
            (str(r.rm_id), r.rm_name or "Unknown") if r.rm_id else ("none", "No RM assigned")
        ),
        "watch_status": lambda r: (r.watch_status.value, WATCH_LABEL[r.watch_status]),
    }
    if not include_rm:
        del keyers["rm"]
    return keyers


def _sum(values: Iterable[Decimal]) -> Decimal:
    return sum(values, ZERO)


def _segment(
    key: str, label: str, items: Sequence[_Converted], whole: Decimal, threshold: Decimal | None
) -> PortfolioSegment:
    sanctioned = _sum(i.sanctioned for i in items)
    utilised = _sum(i.utilised for i in items)
    share = fm.share_pct(sanctioned, whole)
    return PortfolioSegment(
        key=key,
        label=label,
        accounts=len({i.row.company_id for i in items}),
        facilities=len(items),
        sanctioned=sanctioned,
        utilised=utilised,
        headroom=sanctioned - utilised,
        utilisation_pct=fm.utilization_pct(utilised, sanctioned),
        share_pct=share,
        over_limit=threshold is not None and share is not None and share > threshold,
    )


def _ranked(
    groups: dict[tuple[str, str], list[_Converted]],
) -> list[tuple[tuple[str, str], list[_Converted]]]:
    # Largest first; the label breaks ties so the order never depends on query order.
    return sorted(
        groups.items(), key=lambda kv: (-_sum(i.sanctioned for i in kv[1]), kv[0][1], kv[0][0])
    )


def build(
    rows: Sequence[ExposureRow],
    *,
    currency: str,
    include_rm: bool,
    segment_limit_pct: Decimal,
    obligor_limit_pct: Decimal,
) -> PortfolioOut:
    """Pure: every aggregate on the page from the facility rows. Raises `fx.UnknownCurrency`
    when `currency` itself is not in the table."""
    fx.per_usd(currency)
    converted: list[_Converted] = []
    unconverted = 0
    for r in rows:
        try:
            converted.append(
                _Converted(
                    r,
                    fx.convert(r.sanctioned, r.currency, currency),
                    fx.convert(r.utilised, r.currency, currency),
                )
            )
        except fx.UnknownCurrency:
            unconverted += 1

    whole = _sum(c.sanctioned for c in converted)
    utilised = _sum(c.utilised for c in converted)
    totals = PortfolioTotals(
        accounts=len({c.row.company_id for c in converted}),
        facilities=len(converted),
        sanctioned=whole,
        utilised=utilised,
        headroom=whole - utilised,
        utilisation_pct=fm.utilization_pct(utilised, whole),
        currencies=sorted({c.row.currency for c in converted}),
    )

    flags: list[PortfolioFlag] = []
    breakdowns: list[PortfolioBreakdown] = []
    for dimension, keyer in _keyers(include_rm).items():
        groups: dict[tuple[str, str], list[_Converted]] = {}
        for c in converted:
            groups.setdefault(keyer(c.row), []).append(c)
        applies = dimension in THRESHOLD_DIMENSIONS
        segments = [
            _segment(key, label, items, whole, segment_limit_pct if applies else None)
            for (key, label), items in _ranked(groups)
        ]
        breakdowns.append(
            PortfolioBreakdown(
                dimension=dimension,
                title=TITLES[dimension],
                threshold_applies=applies,
                segments=segments,
            )
        )
        for s in segments:
            if s.over_limit and s.share_pct is not None:
                flags.append(
                    PortfolioFlag(
                        kind="SEGMENT",
                        dimension=dimension,
                        key=s.key,
                        label=s.label,
                        share_pct=s.share_pct,
                        threshold_pct=segment_limit_pct,
                        text=(
                            f"{s.label} ({TITLES[dimension].lower()}): {s.share_pct}% of "
                            f"sanctioned limits, above the {segment_limit_pct}% concentration "
                            "threshold."
                        ),
                    )
                )

    by_company: dict[tuple[str, str], list[_Converted]] = {}
    for c in converted:
        by_company.setdefault((str(c.row.company_id), c.row.company_name), []).append(c)
    top: list[PortfolioObligor] = []
    # Every account over the single-obligor threshold is flagged, ranked or not (a low limit can
    # put more than TOP_N over it); TOP_N bounds only the table.
    for rank, ((_, name), items) in enumerate(_ranked(by_company)):
        first = items[0].row
        sanctioned = _sum(i.sanctioned for i in items)
        used = _sum(i.utilised for i in items)
        share = fm.share_pct(sanctioned, whole)
        over = share is not None and share > obligor_limit_pct
        if rank < TOP_N:
            top.append(
                PortfolioObligor(
                    company_id=first.company_id,
                    name=name,
                    country=first.country,
                    industry=first.industry,
                    risk_rating=first.risk_rating,
                    watch_status=first.watch_status,
                    rm_name=first.rm_name,
                    facilities=len(items),
                    sanctioned=sanctioned,
                    utilised=used,
                    headroom=sanctioned - used,
                    share_pct=share,
                    over_limit=over,
                )
            )
        if over and share is not None:
            flags.append(
                PortfolioFlag(
                    kind="OBLIGOR",
                    dimension="obligor",
                    key=str(first.company_id),
                    label=name,
                    share_pct=share,
                    threshold_pct=obligor_limit_pct,
                    text=(
                        f"{name}: {share}% of sanctioned limits, above the {obligor_limit_pct}% "
                        "single-obligor threshold."
                    ),
                )
            )
    flags.sort(key=lambda f: (-f.share_pct, f.kind, f.label))

    return PortfolioOut(
        currency=currency,
        fx_note=fx.note(currency),
        fx_source=fx.SOURCE,
        segment_limit_pct=segment_limit_pct,
        obligor_limit_pct=obligor_limit_pct,
        totals=totals,
        breakdowns=breakdowns,
        top_obligors=top,
        top10_share_pct=fm.share_pct(_sum(o.sanctioned for o in top), whole),
        flags=flags,
        unconverted_facilities=unconverted,
    )


async def load_rows(session: AsyncSession, user: User) -> list[ExposureRow]:
    """Every facility on the accounts `user` can see, in one query."""
    result = await session.execute(
        select(Facility, Company, User.full_name)
        .join(Company, Facility.company_id == Company.id)
        .outerjoin(User, Company.rm_id == User.id)
        .where(visible_accounts(user, Company.id))
        .order_by(Company.id, Facility.id)
    )
    return [
        ExposureRow(
            facility_id=f.id,
            company_id=c.id,
            company_name=c.trading_name or c.legal_name,
            country=c.country,
            industry=c.industry,
            currency=c.currency,
            risk_rating=c.risk_rating,
            watch_status=c.watch_status,
            rm_id=c.rm_id,
            rm_name=rm_name,
            product=f.product,
            is_islamic=f.is_islamic,
            sanctioned=f.sanctioned_limit,
            utilised=f.utilized_amount,
        )
        for f, c, rm_name in result
    ]


async def overview(
    session: AsyncSession,
    user: User,
    *,
    currency: str,
    segment_limit_pct: Decimal,
    obligor_limit_pct: Decimal,
) -> PortfolioOut:
    """The portfolio page for `user`. RMs see only their own book and no RM breakdown."""
    return build(
        await load_rows(session, user),
        currency=currency.upper(),
        include_rm=user.role != Role.RM,
        segment_limit_pct=segment_limit_pct,
        obligor_limit_pct=obligor_limit_pct,
    )
