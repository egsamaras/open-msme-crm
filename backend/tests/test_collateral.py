"""Security register: coverage and LTV, the VALUATION_STALE rule, and the role-scoped routes.

Seeded: every company holds one to three items in its own currency; Falcon Steel's property was
valued 20 months ago (the only stale valuation), Azure Pack's security covers less than its
limits, Gulf Spice holds receivables and a personal guarantee. Tests that add items delete them.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.seed import COMPANIES, build, sid
from app.models import AuditEvent, Collateral, Company, Facility
from app.models.enums import CollateralStatus, CollateralType, EwsTrigger, Severity
from app.services import collateral as security
from app.services import ews_rules
from app.services import financial_math as fm
from tests.conftest import login

D = Decimal
FALCON = sid("company", "falcon-steel")  # Layla's
RIFFA = sid("company", "riffa-medical")  # Yusuf's
TODAY = date(2026, 12, 2)


def _today() -> date:
    return datetime.now(UTC).date()  # the day the test database was seeded and the API's day


def _item(
    kind: CollateralType,
    value: str,
    *,
    facility: uuid.UUID | None = None,
    valued: date | None = None,
    status: CollateralStatus = CollateralStatus.ACTIVE,
) -> security.Item:
    return security.Item(
        id=uuid.uuid4(),
        facility_id=facility,
        collateral_type=kind,
        market_value=D(value),
        valuation_date=valued,
        status=status,
    )


# ---------------- pure ----------------


def test_haircuts_cover_every_type_and_stay_within_range() -> None:
    assert set(security.COLLATERAL_HAIRCUTS) == set(CollateralType)
    assert all(D(0) <= h <= D(100) for h in security.COLLATERAL_HAIRCUTS.values())


def test_summary_coverage_tangible_pro_forma_and_ltv() -> None:
    wc, term = uuid.uuid4(), uuid.uuid4()
    limits = {wc: D("400000"), term: D("600000")}
    items = [
        _item(CollateralType.REAL_ESTATE, "1000000", facility=term),  # lendable 700,000
        _item(CollateralType.CASH_MARGIN, "50000"),  # 50,000
        _item(CollateralType.PERSONAL_GUARANTEE, "900000"),  # 0, not tangible
        _item(CollateralType.CORPORATE_GUARANTEE, "200000"),  # 100,000, not tangible
        _item(CollateralType.REAL_ESTATE, "5000000", status=CollateralStatus.RELEASED),
    ]
    out = security.summary(items, limits, requested=D("250000"))
    assert out.exposure == D("1000000")
    assert out.coverage_pct == D("85.00")  # 850,000 / 1,000,000
    assert out.tangible_coverage_pct == D("75.00")  # 750,000
    assert out.pro_forma_coverage_pct == D("68.00")  # 850,000 / 1,250,000
    assert out.ltv_pct == D("60.00")  # the term loan's 600,000 against 1,000,000
    assert len(out.lendable) == 4  # the released item doesn't count


def test_ltv_falls_back_to_the_whole_exposure_and_is_none_without_real_estate() -> None:
    limits = {uuid.uuid4(): D("300000")}
    unlinked = [_item(CollateralType.REAL_ESTATE, "600000")]
    assert security.summary(unlinked, limits).ltv_pct == D("50.00")
    elsewhere = [_item(CollateralType.REAL_ESTATE, "600000", facility=uuid.uuid4())]
    assert security.summary(elsewhere, limits).ltv_pct == D("50.00")
    out = security.summary([_item(CollateralType.CASH_MARGIN, "1000")], limits)
    assert out.ltv_pct is None and out.pro_forma_coverage_pct is None
    empty = security.summary([], {})
    assert empty.coverage_pct is None and empty.exposure == D(0)


def test_ltv_sets_the_whole_exposure_against_all_real_estate_when_some_is_untied() -> None:
    # Property A secures F1; property B secures the whole account; F2 has no property of its own.
    f1, f2 = uuid.uuid4(), uuid.uuid4()
    limits = {f1: D("500000"), f2: D("1500000")}
    items = [
        _item(CollateralType.REAL_ESTATE, "1000000", facility=f1),
        _item(CollateralType.REAL_ESTATE, "1000000"),
    ]
    # 2,000,000 against 2,000,000, not F1's 500,000 against both properties (25%).
    assert security.summary(items, limits).ltv_pct == D("100.00")
    # Every item tied to a facility: only those facilities' limits count.
    tied = [_item(CollateralType.REAL_ESTATE, "1000000", facility=f1)]
    assert security.summary(tied, limits).ltv_pct == D("50.00")


def test_pro_forma_coverage_of_a_renewal_replaces_the_renewed_limit() -> None:
    term = uuid.uuid4()
    limits = {term: D("500000")}
    items = [_item(CollateralType.CASH_MARGIN, "500000")]  # lendable 500,000
    renewal = security.summary(items, limits, requested=D("500000"), replaces=term)
    assert renewal.pro_forma_coverage_pct == D("100.00")  # not 500,000 / 1,000,000
    bigger = security.summary(items, limits, requested=D("625000"), replaces=term)
    assert bigger.pro_forma_coverage_pct == D("80.00")
    new_money = security.summary(items, limits, requested=D("500000"))
    assert new_money.pro_forma_coverage_pct == D("50.00")


@pytest.mark.parametrize(
    ("kind", "valued", "status", "expected"),
    [
        (CollateralType.REAL_ESTATE, date(2025, 12, 2), CollateralStatus.ACTIVE, None),
        (CollateralType.REAL_ESTATE, date(2025, 12, 1), CollateralStatus.ACTIVE, Severity.MEDIUM),
        (CollateralType.REAL_ESTATE, date(2024, 12, 2), CollateralStatus.ACTIVE, Severity.MEDIUM),
        (CollateralType.REAL_ESTATE, date(2024, 12, 1), CollateralStatus.ACTIVE, Severity.HIGH),
        (CollateralType.REAL_ESTATE, None, CollateralStatus.ACTIVE, Severity.MEDIUM),
        (
            CollateralType.ASSIGNMENT_OF_RECEIVABLES,
            date(2025, 6, 1),
            CollateralStatus.ACTIVE,
            Severity.MEDIUM,
        ),
        (CollateralType.REAL_ESTATE, None, CollateralStatus.RELEASED, None),
        (CollateralType.CASH_MARGIN, None, CollateralStatus.ACTIVE, None),
        (CollateralType.PERSONAL_GUARANTEE, date(2020, 1, 1), CollateralStatus.ACTIVE, None),
    ],
    ids=[
        "exactly 12 months",
        "a day past",
        "exactly 24 months",
        "past twice the limit",
        "undated",
        "receivables",
        "released",
        "cash needs no valuation",
        "guarantee needs no valuation",
    ],
)
def test_stale_level_boundaries(
    kind: CollateralType, valued: date | None, status: CollateralStatus, expected: Severity | None
) -> None:
    item = _item(kind, "1000", valued=valued, status=status)
    assert security.stale_level(item, TODAY, 12) == expected
    assert security.stale_ids([item], TODAY, 12) == ([item.id] if expected else [])


# ---------------- seed ----------------


def test_seeded_security_plants() -> None:
    rows = build(TODAY, "x")
    companies = {r.id: r for r in rows if isinstance(r, Company)}
    limits: dict[uuid.UUID, dict[uuid.UUID, Decimal]] = {}
    for f in (r for r in rows if isinstance(r, Facility)):
        limits.setdefault(f.company_id, {})[f.id] = f.sanctioned_limit
    by_company: dict[uuid.UUID, list[Collateral]] = {}
    for c in (r for r in rows if isinstance(r, Collateral)):
        by_company.setdefault(c.company_id, []).append(c)
    stale = []
    for seeded in COMPANIES:
        cid = sid("company", seeded.key)
        items = by_company[cid]
        assert 1 <= len(items) <= 3
        assert {i.currency for i in items} == {companies[cid].currency}
        assert all(i.guarantor_name for i in items if i.collateral_type.name.endswith("GUARANTEE"))
        cover = security.summary(items, limits[cid]).coverage_pct
        assert cover is not None
        assert (cover < 100) == (seeded.key == "azure-pack"), (seeded.key, cover)
        stale += [(seeded.key, i.id) for i in items if security.stale_level(i, TODAY, 12)]
    assert stale == [("falcon-steel", sid("collateral", "falcon-steel", 0))]
    gulf = {i.collateral_type for i in by_company[sid("company", "gulf-spice")]}
    assert gulf == {CollateralType.ASSIGNMENT_OF_RECEIVABLES, CollateralType.PERSONAL_GUARANTEE}


async def test_only_falcon_alerts_on_valuations(session: AsyncSession) -> None:
    s = get_settings()
    today = _today()
    found = [
        (inp.company.id, f)
        for inp in await ews_rules.load_inputs(session)
        for f in ews_rules.stale_valuations(inp, s, today)
    ]
    assert [(cid, f.trigger, f.severity) for cid, f in found] == [
        (FALCON, EwsTrigger.VALUATION_STALE, Severity.MEDIUM)
    ]
    finding = found[0][1]
    assert finding.source_record_ids == [sid("collateral", "falcon-steel", 0)]
    assert finding.metrics["max_months"] == s.collateral_valuation_max_months
    valued = date.fromisoformat(finding.metrics["valuation_date"])
    assert valued == fm.add_months(today, -20)
    assert finding.metrics["age_days"] == (today - valued).days


# ---------------- routes ----------------


@pytest.fixture
async def added(session: AsyncSession) -> AsyncIterator[list[uuid.UUID]]:
    """Ids of items a test adds through the API, deleted afterwards (their audit stays)."""
    ids: list[uuid.UUID] = []
    yield ids
    if ids:
        await session.execute(delete(Collateral).where(Collateral.id.in_(ids)))
        await session.commit()


async def test_anyone_who_sees_the_account_reads_its_security(client: AsyncClient) -> None:
    await login(client, "rm@demo.local")
    r = await client.get(f"/api/accounts/{FALCON}/collateral")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["can_edit"] is True and body["valuation_max_months"] == 12
    stale = str(sid("collateral", "falcon-steel", 0))
    assert body["stale_ids"] == [stale]
    item = next(i for i in body["items"] if i["id"] == stale)
    assert item["stale"] == "MEDIUM" and item["facility_product"] is not None
    assert D(item["lendable_value"]) == fm.lendable_value(D(item["market_value"]), D(30))
    assert "Illustrative" in body["haircut_source"]

    await login(client, "compliance@demo.local")
    r = await client.get(f"/api/accounts/{FALCON}/collateral")
    assert r.status_code == 200 and r.json()["can_edit"] is False
    await login(client, "rm2@demo.local")  # not Yusuf's account: looks missing
    assert (await client.get(f"/api/accounts/{FALCON}/collateral")).status_code == 404
    assert (await client.get(f"/api/accounts/{uuid.uuid4()}/collateral")).status_code == 404


async def test_rm_adds_revalues_and_releases_with_audit(
    client: AsyncClient, session: AsyncSession, added: list[uuid.UUID]
) -> None:
    await login(client, "rm2@demo.local")
    before = (await client.get(f"/api/accounts/{RIFFA}/collateral")).json()
    body = {
        "collateral_type": "REAL_ESTATE",
        "description": "Warehouse unit, Sitra",
        "market_value": "90000.00",
        "valuation_date": (_today() - timedelta(days=500)).isoformat(),
        "valuer": "Example Valuers",
        "charge_registered": False,
    }
    r = await client.post(f"/api/accounts/{RIFFA}/collateral", json=body)
    assert r.status_code == 201, r.text
    after = r.json()
    new = next(i for i in after["items"] if i["description"] == "Warehouse unit, Sitra")
    added.append(uuid.UUID(new["id"]))
    assert new["currency"] == "BHD" and new["stale"] == "MEDIUM"
    assert new["id"] in after["stale_ids"]
    assert D(after["coverage_pct"]) > D(before["coverage_pct"])
    created = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "collateral.create", AuditEvent.entity_id == new["id"]
        )
    )
    assert created is not None and created.actor_user_id == sid("user", "rm2")

    url = f"/api/collateral/{new['id']}"
    # A new value for real estate needs its valuation date.
    r = await client.patch(url, json={"market_value": "95000.00"})
    assert r.status_code == 422 and "valuation date" in r.json()["detail"]
    future = (_today() + timedelta(days=1)).isoformat()
    r = await client.patch(url, json={"market_value": "95000.00", "valuation_date": future})
    assert r.status_code == 422 and "future" in r.json()["detail"]
    r = await client.patch(
        url,
        json={
            "market_value": "95000.00",
            "valuation_date": _today().isoformat(),
            "charge_registered": True,
        },
    )
    assert r.status_code == 200, r.text
    revalued = next(i for i in r.json()["items"] if i["id"] == new["id"])
    assert revalued["stale"] is None and revalued["charge_registered"] is True
    assert new["id"] not in r.json()["stale_ids"]
    update = await session.scalar(
        select(AuditEvent).where(
            AuditEvent.action == "collateral.update", AuditEvent.entity_id == new["id"]
        )
    )
    assert update is not None
    assert update.payload["changes"]["market_value"] == {"from": "90000.00", "to": "95000.00"}
    # The valuation date sets the stale-valuation severity: it can't be cleared or moved back
    # (an undated or less stale item would turn a HIGH alert into one the RM resolves alone).
    r = await client.patch(url, json={"valuation_date": None})
    assert r.status_code == 422 and "can't be cleared" in r.json()["detail"]
    earlier = (_today() - timedelta(days=400)).isoformat()
    r = await client.patch(url, json={"valuation_date": earlier})
    assert r.status_code == 422 and "go back" in r.json()["detail"]
    r = await client.patch(url, json={"valuation_date": _today().isoformat()})
    assert r.status_code == 200, r.text

    r = await client.patch(url, json={"status": "RELEASED"})
    assert r.status_code == 200
    released = r.json()
    item = next(i for i in released["items"] if i["id"] == new["id"])
    assert item["status"] == "RELEASED" and item["lendable_value"] is None
    assert released["items"][-1]["id"] == new["id"]  # released items come last
    assert released["coverage_pct"] == before["coverage_pct"]
    r = await client.patch(url, json={"charge_registered": False})
    assert r.status_code == 422 and "released" in r.json()["detail"]


async def test_bad_items_are_refused(client: AsyncClient, added: list[uuid.UUID]) -> None:
    await login(client, "rm2@demo.local")
    url = f"/api/accounts/{RIFFA}/collateral"
    base = {"collateral_type": "CASH_MARGIN", "description": "Margin", "market_value": "100"}
    r = await client.post(url, json={**base, "currency": "SAR"})
    assert r.status_code == 422 and "BHD" in r.json()["detail"]
    other = sid("facility", "falcon-steel", "second")
    r = await client.post(url, json={**base, "facility_id": str(other)})
    assert r.status_code == 422 and "facility" in r.json()["detail"]
    r = await client.post(url, json={**base, "collateral_type": "PERSONAL_GUARANTEE"})
    assert r.status_code == 422
    r = await client.post(url, json={**base, "market_value": "-1"})
    assert r.status_code == 422
    r = await client.post(
        url,
        json={**base, "facility_id": str(sid("facility", "riffa-medical", "wc"))},
    )
    assert r.status_code == 201
    added.extend(uuid.UUID(i["id"]) for i in r.json()["items"] if i["description"] == "Margin")
    item = next(i for i in r.json()["items"] if i["description"] == "Margin")
    r = await client.patch(f"/api/collateral/{item['id']}", json={"market_value": None})
    assert r.status_code == 422 and "cleared" in r.json()["detail"]


async def test_writes_are_role_and_account_scoped(
    client: AsyncClient, session: AsyncSession
) -> None:
    body = {"collateral_type": "CASH_MARGIN", "description": "Margin", "market_value": "100"}
    item = await session.scalar(select(Collateral.id).where(Collateral.company_id == FALCON))
    await login(client, "compliance@demo.local")
    assert (await client.post(f"/api/accounts/{FALCON}/collateral", json=body)).status_code == 403
    assert (await client.patch(f"/api/collateral/{item}", json={})).status_code == 403
    await login(client, "rm2@demo.local")  # Falcon is Layla's
    assert (await client.post(f"/api/accounts/{FALCON}/collateral", json=body)).status_code == 404
    r = await client.patch(f"/api/collateral/{item}", json={"charge_registered": False})
    assert r.status_code == 404
    assert (await client.patch(f"/api/collateral/{uuid.uuid4()}", json={})).status_code == 404
    await login(client, "credit@demo.local")
    r = await client.patch(f"/api/collateral/{item}", json={})
    assert r.status_code == 200  # nothing set, nothing changed, nothing audited


def test_pro_forma_ltv_uses_the_same_limits_as_pro_forma_coverage() -> None:
    # A mortgage secures the second facility; the RM renews it at a higher limit.
    first, second = uuid.uuid4(), uuid.uuid4()
    limits = {first: D("300000"), second: D("500000")}
    items = [_item(CollateralType.REAL_ESTATE, "1000000", facility=second)]
    renewal = security.summary(items, limits, requested=D("900000"), replaces=second)
    assert renewal.ltv_pct == D("50.00")  # on current limits: 500,000 / 1,000,000
    assert renewal.pro_forma_ltv_pct == D("90.00")  # the renewed 900,000 takes its place
    # A renewal of the facility the property does not secure leaves the LTV where it was.
    other = security.summary(items, limits, requested=D("900000"), replaces=first)
    assert other.pro_forma_ltv_pct == D("50.00")
    # A new facility has no property of its own: tied real estate keeps its LTV.
    new = security.summary(items, limits, requested=D("400000"))
    assert new.pro_forma_ltv_pct == D("50.00")
    # Untied real estate secures the whole exposure, the new facility included.
    untied = [_item(CollateralType.REAL_ESTATE, "1000000")]
    out = security.summary(untied, limits, requested=D("400000"))
    assert out.ltv_pct == D("80.00")  # 800,000
    assert out.pro_forma_ltv_pct == D("120.00")  # 1,200,000
    renewed = security.summary(untied, limits, requested=D("900000"), replaces=second)
    assert renewed.pro_forma_ltv_pct == D("120.00")  # 300,000 + 900,000
    # None without a requested amount or without real estate.
    assert security.summary(items, limits).pro_forma_ltv_pct is None
    cash = [_item(CollateralType.CASH_MARGIN, "1000")]
    assert security.summary(cash, limits, requested=D("1")).pro_forma_ltv_pct is None
