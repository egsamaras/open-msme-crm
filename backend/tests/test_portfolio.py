"""Portfolio exposure and concentration (banking depth, step H). Descriptive aggregates only.

Amounts are summed across currencies only here, through the illustrative FX table in
`services/fx.py`. Each role sees only the accounts it can see; RMs get no RM breakdown.
"""

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.seed import FX_PER_USD, sid
from app.db.session import get_engine
from app.models import Company, Facility
from app.models.enums import Product, WatchStatus
from app.services import financial_math as fm
from app.services import fx, portfolio
from app.services.portfolio import ExposureRow
from tests.conftest import login

D = Decimal
LAYLA = sid("user", "rm")
TIDE = sid("company", "tide-print")  # Yusuf's
DIMENSIONS = ["industry", "country", "product", "structure", "risk_band", "rm", "watch_status"]


def _row(
    company: str,
    sanctioned: str,
    *,
    utilised: str = "0",
    currency: str = "BHD",
    country: str = "BH",
    industry: str = "Manufacturing",
    product: Product = Product.TERM_LOAN,
    rating: int = 5,
    rm: uuid.UUID | None = None,
    watch: WatchStatus = WatchStatus.STANDARD,
) -> ExposureRow:
    return ExposureRow(
        facility_id=uuid.uuid4(),
        company_id=uuid.uuid5(uuid.NAMESPACE_DNS, company),
        company_name=company,
        country=country,
        industry=industry,
        currency=currency,
        risk_rating=rating,
        watch_status=watch,
        rm_id=rm,
        rm_name="An RM" if rm else None,
        product=product,
        is_islamic=product in (Product.MURABAHA, Product.IJARA),
        sanctioned=D(sanctioned),
        utilised=D(utilised),
    )


def _build(rows: list[ExposureRow], include_rm: bool = True, **kw: Any) -> Any:
    return portfolio.build(
        rows,
        currency=kw.get("currency", "BHD"),
        include_rm=include_rm,
        segment_limit_pct=kw.get("segment", D("25")),
        obligor_limit_pct=kw.get("obligor", D("10")),
    )


def _breakdown(out: Any, dimension: str) -> Any:
    return next(b for b in out.breakdowns if b.dimension == dimension)


# ---------- FX and the pure aggregation ----------


def test_the_seed_and_the_portfolio_use_one_fx_table() -> None:
    assert FX_PER_USD is fx.ILLUSTRATIVE_FX_PER_USD
    assert set(FX_PER_USD) == {"BHD", "SAR", "AED", "KWD", "OMR", "QAR"}
    assert fx.convert(D("3750"), "SAR", "BHD") == D("376.00")
    assert fx.convert(D("376"), "bhd", "SAR") == D("3750.00")
    with pytest.raises(fx.UnknownCurrency):
        fx.per_usd("EUR")
    note = fx.note("BHD")
    assert "illustrative" in note and "not market data" in note
    assert note.count("BHD") == 2 and "SAR 3.75" in note


def test_amounts_are_converted_before_they_are_summed() -> None:
    out = _build(
        [
            _row("A", "376", utilised="188"),
            _row("B", "3750", utilised="0", currency="SAR", country="SA"),
        ]
    )
    assert out.currency == "BHD" and out.fx_illustrative is True
    assert out.totals.sanctioned == D("752.00")
    assert out.totals.utilised == D("188.00")
    assert out.totals.headroom == D("564.00")
    assert out.totals.utilisation_pct == D("25.00")
    assert out.totals.currencies == ["BHD", "SAR"]
    assert out.totals.accounts == 2 and out.totals.facilities == 2
    country = _breakdown(out, "country")
    assert [(s.label, s.sanctioned, s.share_pct) for s in country.segments] == [
        ("Bahrain", D("376.00"), D("50.00")),
        ("Saudi Arabia", D("376.00"), D("50.00")),
    ]


def test_shares_add_up_to_100_within_rounding_on_every_dimension() -> None:
    rows = [
        _row(
            f"Co {i}",
            str(1000 + 137 * i),
            utilised=str(97 * i),
            rating=1 + i % 10,
            industry=["Manufacturing", "Construction", "Retail"][i % 3],
            country=["BH", "SA", "AE", "KW", "OM", "QA"][i % 6],
            currency=["BHD", "SAR", "AED", "KWD", "OMR", "QAR"][i % 6],
            product=list(Product)[i % len(Product)],
            rm=uuid.UUID(int=i % 2 + 1),
            watch=list(WatchStatus)[i % 3],
        )
        for i in range(17)
    ]
    out = _build(rows)
    assert [b.dimension for b in out.breakdowns] == DIMENSIONS
    for b in out.breakdowns:
        assert sum(s.sanctioned for s in b.segments) == out.totals.sanctioned
        assert sum(s.facilities for s in b.segments) == 17
        assert abs(sum(s.share_pct for s in b.segments) - D(100)) <= D("0.01") * len(b.segments)
        sizes = [s.sanctioned for s in b.segments]
        assert sizes == sorted(sizes, reverse=True)
    assert len(out.top_obligors) == 10
    assert out.top10_share_pct == fm.share_pct(
        sum((o.sanctioned for o in out.top_obligors), D(0)), out.totals.sanctioned
    )


def test_risk_bands_structure_and_rm_labels() -> None:
    out = _build(
        [
            _row("A", "100", rating=1, product=Product.MURABAHA, rm=LAYLA),
            _row("B", "100", rating=3),
            _row("C", "100", rating=6),
            _row("D", "100", rating=7),
            _row("E", "100", rating=10, product=Product.IJARA),
        ]
    )
    bands = {s.key: s.facilities for s in _breakdown(out, "risk_band").segments}
    assert bands == {"1-3": 2, "4-6": 1, "7-10": 2}
    structure = {s.label: s.facilities for s in _breakdown(out, "structure").segments}
    assert structure == {"Conventional": 3, "Islamic": 2}
    rms = {s.label for s in _breakdown(out, "rm").segments}
    assert rms == {"An RM", "No RM assigned"}
    assert portfolio.risk_band(0) == ("unrated", "Not rated")


def test_flags_fire_only_above_the_thresholds_and_only_where_they_apply() -> None:
    # 40% Construction in Bahrain on one account; the rest split so nothing else is above 25%,
    # except the structure and watch dimensions, which never flag.
    rows = [_row("Big", "40", industry="Construction")]
    rows += [
        _row(
            f"Small {i}",
            "10",
            industry=f"Industry {i}",
            country=c,
            product=p,
            watch=WatchStatus.WATCH,
        )
        for i, (c, p) in enumerate(
            [
                ("SA", Product.IJARA),
                ("AE", Product.MURABAHA),
                ("KW", Product.FX_LINE),
                ("OM", Product.POS_MERCHANT),
                ("QA", Product.CASH_MANAGEMENT),
                ("SA", Product.WORKING_CAPITAL),
            ]
        )
    ]
    out = _build(rows)
    assert out.totals.sanctioned == D("100.00")
    flagged = {(f.kind, f.dimension, f.label): f.share_pct for f in out.flags}
    # Each small account is exactly 10%, which is not above the 10% obligor threshold.
    assert flagged == {
        ("SEGMENT", "industry", "Construction"): D("40.00"),
        ("SEGMENT", "country", "Bahrain"): D("40.00"),
        ("SEGMENT", "product", "Term loan"): D("40.00"),
        ("OBLIGOR", "obligor", "Big"): D("40.00"),
    }
    # Exactly at the threshold is not above it.
    assert all(f.share_pct > f.threshold_pct for f in out.flags)
    structure = _breakdown(out, "structure")
    assert not structure.threshold_applies and not any(s.over_limit for s in structure.segments)
    assert _breakdown(out, "watch_status").segments[0].share_pct == D("60.00")
    assert not any(f.dimension == "watch_status" for f in out.flags)
    text = next(f.text for f in out.flags if f.dimension == "industry")
    assert (
        text == "Construction (industry): 40.00% of sanctioned limits, above the 25% concentration "
        "threshold."
    )
    # Raising the thresholds removes the flags.
    assert _build(rows, segment=D("50"), obligor=D("50")).flags == []


def test_equal_share_at_the_threshold_is_not_flagged() -> None:
    out = _build([_row(f"Co {i}", "100", industry=f"I{i}") for i in range(4)], obligor=D("25"))
    assert {s.share_pct for s in _breakdown(out, "industry").segments} == {D("25.00")}
    assert [f for f in out.flags if f.dimension == "industry"] == []
    assert [f for f in out.flags if f.kind == "OBLIGOR"] == []


def test_an_obligor_over_the_limit_is_flagged_outside_the_top_ten() -> None:
    # Twelve accounts of about 8.3% each, against a 5% single-obligor limit: all twelve are
    # flagged, though the table lists ten.
    out = _build(
        [_row(f"Co {i:02d}", "100", industry=f"I{i}") for i in range(12)],
        segment=D("50"),
        obligor=D("5"),
    )
    assert len(out.top_obligors) == portfolio.TOP_N == 10
    obligor_flags = [f for f in out.flags if f.kind == "OBLIGOR"]
    assert len(obligor_flags) == 12
    assert {f.label for f in obligor_flags} == {f"Co {i:02d}" for i in range(12)}


def test_an_rm_gets_no_rm_breakdown() -> None:
    out = _build([_row("A", "100", rm=LAYLA)], include_rm=False)
    assert [b.dimension for b in out.breakdowns] == [d for d in DIMENSIONS if d != "rm"]


def test_empty_book_and_unknown_currencies() -> None:
    empty = _build([])
    assert empty.totals.sanctioned == D(0) and empty.totals.utilisation_pct is None
    assert empty.top_obligors == [] and empty.flags == [] and empty.top10_share_pct is None
    assert all(b.segments == [] for b in empty.breakdowns)

    odd = _build([_row("A", "100"), _row("B", "100", currency="EUR")])
    assert odd.unconverted_facilities == 1 and odd.totals.facilities == 1
    with pytest.raises(fx.UnknownCurrency):
        _build([_row("A", "100")], currency="EUR")


# ---------- the route ----------


async def _expected(
    session: AsyncSession, rm_id: uuid.UUID | None
) -> tuple[set[uuid.UUID], Decimal]:
    q = select(Facility, Company).join(Company, Facility.company_id == Company.id)
    if rm_id is not None:
        q = q.where(Company.rm_id == rm_id)
    rows = [(f, c) for f, c in await session.execute(q)]
    total = sum((fx.convert(f.sanctioned_limit, c.currency, "BHD") for f, c in rows), D(0))
    return {c.id for _, c in rows}, total


async def test_an_rm_sees_only_her_own_book(client: AsyncClient, session: AsyncSession) -> None:
    await login(client, "rm@demo.local")
    r = await client.get("/api/portfolio")
    assert r.status_code == 200, r.text
    body = r.json()
    companies, total = await _expected(session, LAYLA)
    assert body["currency"] == get_settings().default_currency == "BHD"
    assert body["fx_illustrative"] is True and "illustrative" in body["fx_note"]
    assert D(body["totals"]["sanctioned"]) == total
    assert body["totals"]["accounts"] == len(companies)
    assert {uuid.UUID(o["company_id"]) for o in body["top_obligors"]} <= companies
    assert "rm" not in [b["dimension"] for b in body["breakdowns"]]
    assert str(TIDE) not in r.text


async def test_credit_sees_the_whole_bank_with_flags(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "credit@demo.local")
    body = (await client.get("/api/portfolio")).json()
    companies, total = await _expected(session, None)
    assert D(body["totals"]["sanctioned"]) == total
    assert body["totals"]["accounts"] == len(companies)
    assert body["totals"]["currencies"] == ["AED", "BHD", "KWD", "OMR", "QAR", "SAR"]
    assert [b["dimension"] for b in body["breakdowns"]] == DIMENSIONS
    rm = next(b for b in body["breakdowns"] if b["dimension"] == "rm")
    assert {s["label"] for s in rm["segments"]} == {"Layla Rahman", "Yusuf Darwish"}
    assert len(body["top_obligors"]) == 10
    assert D(body["segment_limit_pct"]) == D("25") and D(body["obligor_limit_pct"]) == D("10")
    for f in body["flags"]:
        assert D(f["share_pct"]) > D(f["threshold_pct"])
        assert "recommend" not in f["text"].lower() and "approve" not in f["text"].lower()
    # Compliance and admin see the same book.
    for email in ("compliance@demo.local", "admin@demo.local"):
        await login(client, email)
        assert (await client.get("/api/portfolio")).json()["totals"] == body["totals"]


async def test_the_page_needs_a_session(client: AsyncClient) -> None:
    assert (await client.get("/api/portfolio")).status_code == 401


async def test_an_unknown_default_currency_answers_503(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    await login(client, "credit@demo.local")
    monkeypatch.setattr(get_settings(), "default_currency", "EUR")
    r = await client.get("/api/portfolio")
    assert r.status_code == 503 and "EUR" in r.text


async def test_more_facilities_cost_no_more_queries(
    client: AsyncClient, session: AsyncSession
) -> None:
    await login(client, "credit@demo.local")
    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(args[2])

    async def queries() -> int:
        statements.clear()
        event.listen(get_engine().sync_engine, "before_cursor_execute", count)
        try:
            assert (await client.get("/api/portfolio")).status_code == 200
        finally:
            event.remove(get_engine().sync_engine, "before_cursor_execute", count)
        return len(statements)

    before = await queries()
    company = await session.get(Company, TIDE)
    assert company is not None
    extra = [
        Facility(
            id=uuid.uuid4(),
            company_id=TIDE,
            product=Product.WORKING_CAPITAL,
            is_islamic=False,
            sanctioned_limit=D("1000.00"),
            utilized_amount=D("0.00"),
            rate_pct=D("6.0"),
            start_date=date(2026, 1, 1),
            covenants=[],
        )
        for _ in range(3)
    ]
    session.add_all(extra)
    await session.commit()
    try:
        assert await queries() == before
    finally:
        await session.execute(delete(Facility).where(Facility.id.in_([f.id for f in extra])))
        await session.commit()
