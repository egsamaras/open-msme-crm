"""Collateral register: coverage, LTV and stale valuations (SPEC 4.2, graphs 3 and 4).

Pure functions over collateral items and facility limits; every figure comes from
`financial_math`. The account's Security tab, the credit memo and the VALUATION_STALE
early-warning rule all use them, so they show the same numbers.

`COLLATERAL_HAIRCUTS` is an ILLUSTRATIVE table invented for the demo, not a policy or market
data. Replace it with your bank's own haircuts.

Exposure is the sum of the account's sanctioned limits. Values are in the company's currency
(the register refuses another currency), so nothing is converted.

The register itself (`overview`, `create`, `update`) is written by people: the account's RM, a
credit officer or an admin. Every change is audited (`collateral.create`, `collateral.update`).
"""

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Collateral, Company, Facility, User
from app.models.enums import CollateralStatus, CollateralType, Role, Severity
from app.schemas.crm import CollateralIn, CollateralOut, CollateralOverview, CollateralPatch
from app.services import audit
from app.services import financial_math as fm
from app.services.access import can_see

D = Decimal

COLLATERAL_HAIRCUTS: dict[CollateralType, Decimal] = {
    CollateralType.CASH_MARGIN: D("0"),
    CollateralType.REAL_ESTATE: D("30"),
    CollateralType.ASSIGNMENT_OF_RECEIVABLES: D("50"),
    CollateralType.CORPORATE_GUARANTEE: D("50"),
    CollateralType.PERSONAL_GUARANTEE: D("100"),
    CollateralType.POST_DATED_CHEQUES: D("100"),
}
HAIRCUT_SOURCE = "Illustrative haircuts invented for the demo; not a policy or market data."

# Left out of tangible coverage: a promise to pay, not an asset the bank holds.
INTANGIBLE = frozenset(
    {
        CollateralType.PERSONAL_GUARANTEE,
        CollateralType.CORPORATE_GUARANTEE,
        CollateralType.POST_DATED_CHEQUES,
    }
)
# Types whose value depends on a valuation, so an old one goes stale (VALUATION_STALE).
REVALUED = frozenset({CollateralType.REAL_ESTATE, CollateralType.ASSIGNMENT_OF_RECEIVABLES})
# Types the bank perfects by registering a charge; an unregistered one is a gap to note.
REGISTRABLE = frozenset({CollateralType.REAL_ESTATE, CollateralType.ASSIGNMENT_OF_RECEIVABLES})


class CollateralInputs(Protocol):
    """The fields of a Collateral row these functions read (the ORM model satisfies this)."""

    @property
    def id(self) -> uuid.UUID: ...
    @property
    def facility_id(self) -> uuid.UUID | None: ...
    @property
    def collateral_type(self) -> CollateralType: ...
    @property
    def market_value(self) -> Decimal: ...
    @property
    def valuation_date(self) -> date | None: ...
    @property
    def status(self) -> CollateralStatus: ...


@dataclass(frozen=True)
class Item:
    """A plain CollateralInputs, for callers that hold facts rather than rows (the memo)."""

    id: uuid.UUID
    facility_id: uuid.UUID | None
    collateral_type: CollateralType
    market_value: Decimal
    valuation_date: date | None
    status: CollateralStatus = CollateralStatus.ACTIVE


@dataclass(frozen=True)
class Summary:
    exposure: Decimal
    lendable: dict[uuid.UUID, Decimal]  # active items only
    coverage_pct: Decimal | None
    tangible_coverage_pct: Decimal | None
    pro_forma_coverage_pct: Decimal | None  # None unless a requested amount is given
    ltv_pct: Decimal | None  # on current limits
    pro_forma_ltv_pct: Decimal | None = None  # with the requested facility; None without one


def haircut(collateral_type: CollateralType) -> Decimal:
    return COLLATERAL_HAIRCUTS[collateral_type]


def lendable(item: CollateralInputs) -> Decimal:
    return fm.lendable_value(item.market_value, haircut(item.collateral_type))


def stale_level(item: CollateralInputs, today: date, max_months: int) -> Severity | None:
    """How stale an active real-estate or receivables valuation is: MEDIUM when undated or
    older than `max_months`, HIGH when older than twice that; None when current or not
    revalued."""
    if item.status != CollateralStatus.ACTIVE or item.collateral_type not in REVALUED:
        return None
    if item.valuation_date is None:
        return Severity.MEDIUM
    if item.valuation_date < fm.add_months(today, -2 * max_months):
        return Severity.HIGH
    if item.valuation_date < fm.add_months(today, -max_months):
        return Severity.MEDIUM
    return None


def stale_ids(items: Iterable[CollateralInputs], today: date, max_months: int) -> list[uuid.UUID]:
    """The items `stale_level` marks, in the order given."""
    return [i.id for i in items if stale_level(i, today, max_months) is not None]


def summary(
    items: Iterable[CollateralInputs],
    facility_limits: Mapping[uuid.UUID, Decimal],
    requested: Decimal | None = None,
    replaces: uuid.UUID | None = None,
) -> Summary:
    """Coverage and LTV of an account's active collateral against its sanctioned limits.

    `tangible_coverage_pct` leaves out guarantees and post-dated cheques. `pro_forma_coverage_pct`
    adds `requested` (a new facility) to the exposure; with `replaces` (a renewal) the renewed
    facility's limit comes out first, as the requested limit takes its place. `ltv_pct` sets the
    real-estate market value against the limits of the facilities it secures when every
    real-estate item is tied to one of the account's facilities; when any is tied to none, that
    item secures the whole exposure, so all of it is set against all the real estate (never a
    numerator that leaves out what an untied item secures while its value stays in). None
    without real estate.

    `pro_forma_ltv_pct` is the same LTV on the limits `pro_forma_coverage_pct` uses: on a renewal
    the requested amount takes the renewed facility's place (keeping its real-estate links); a
    new facility has no property of its own, so it counts only when an untied item secures the
    whole (pro-forma) exposure. None without real estate or without a requested amount.
    """
    active = [i for i in items if i.status == CollateralStatus.ACTIVE]
    exposure = sum(facility_limits.values(), D(0))
    values = {i.id: lendable(i) for i in active}
    tangible = [values[i.id] for i in active if i.collateral_type not in INTANGIBLE]
    real_estate = [i for i in active if i.collateral_type == CollateralType.REAL_ESTATE]
    ltv = _ltv(real_estate, facility_limits, exposure)
    pro_forma_exposure = None
    pro_forma_ltv = None
    if requested is not None:
        replaced = facility_limits.get(replaces, D(0)) if replaces is not None else D(0)
        pro_forma_exposure = exposure - replaced + requested
        pro_forma_limits = dict(facility_limits)
        if replaces is not None and replaces in pro_forma_limits:
            pro_forma_limits[replaces] = requested
        pro_forma_ltv = _ltv(real_estate, pro_forma_limits, pro_forma_exposure)
    return Summary(
        exposure=exposure,
        lendable=values,
        coverage_pct=fm.security_coverage_pct(list(values.values()), exposure),
        tangible_coverage_pct=fm.security_coverage_pct(tangible, exposure),
        pro_forma_coverage_pct=(
            None
            if pro_forma_exposure is None
            else fm.security_coverage_pct(list(values.values()), pro_forma_exposure)
        ),
        ltv_pct=ltv,
        pro_forma_ltv_pct=pro_forma_ltv,
    )


def _ltv(
    real_estate: Sequence[CollateralInputs],
    limits: Mapping[uuid.UUID, Decimal],
    exposure: Decimal,
) -> Decimal | None:
    """LTV of `real_estate` against the limits it secures (see `summary`): the linked
    facilities' limits when every item is tied to one in `limits`, else all of `exposure`."""
    if not real_estate:
        return None
    untied = any(i.facility_id not in limits for i in real_estate)
    linked = {i.facility_id for i in real_estate if i.facility_id in limits}
    secured = exposure if untied else sum((limits[f] for f in linked if f is not None), D(0))
    return fm.ltv_pct(secured, sum((i.market_value for i in real_estate), D(0)))


# ---------------- the register (people's edits, audited) ----------------

EDIT_ROLES = frozenset({Role.RM, Role.CREDIT_OFFICER, Role.ADMIN})


class CollateralError(Exception):
    """An edit that can't be made; `problems` says why (422)."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


def can_edit(user: User, company: Company) -> bool:
    """The account's RM, a credit officer or an admin (compliance reads only)."""
    return user.role in EDIT_ROLES and can_see(user, company)


def _out(
    item: Collateral, products: Mapping[uuid.UUID, Any], today: date, max_months: int
) -> CollateralOut:
    active = item.status == CollateralStatus.ACTIVE
    return CollateralOut(
        id=item.id,
        company_id=item.company_id,
        facility_id=item.facility_id,
        facility_product=products.get(item.facility_id) if item.facility_id else None,
        collateral_type=item.collateral_type,
        description=item.description,
        market_value=item.market_value,
        currency=item.currency,
        valuation_date=item.valuation_date,
        valuer=item.valuer,
        charge_registered=item.charge_registered,
        guarantor_name=item.guarantor_name,
        status=item.status,
        haircut_pct=haircut(item.collateral_type),
        lendable_value=lendable(item) if active else None,
        stale=stale_level(item, today, max_months),
    )


async def overview(
    session: AsyncSession, company: Company, user: User, today: date, max_months: int
) -> CollateralOverview:
    facilities = list(
        await session.scalars(select(Facility).where(Facility.company_id == company.id))
    )
    items = list(
        await session.scalars(
            select(Collateral)
            .where(Collateral.company_id == company.id)
            .order_by(Collateral.created_at, Collateral.id)
        )
    )
    # Active first, then released; each in the order added.
    items.sort(key=lambda i: i.status != CollateralStatus.ACTIVE)
    out = summary(items, {f.id: f.sanctioned_limit for f in facilities})
    products = {f.id: f.product for f in facilities}
    return CollateralOverview(
        currency=company.currency,
        exposure=out.exposure,
        coverage_pct=out.coverage_pct,
        tangible_coverage_pct=out.tangible_coverage_pct,
        ltv_pct=out.ltv_pct,
        stale_ids=stale_ids(items, today, max_months),
        valuation_max_months=max_months,
        haircut_source=HAIRCUT_SOURCE,
        can_edit=can_edit(user, company),
        items=[_out(i, products, today, max_months) for i in items],
    )


async def _check_facility(
    session: AsyncSession, company: Company, facility_id: uuid.UUID | None
) -> list[str]:
    if facility_id is None:
        return []
    facility = await session.get(Facility, facility_id)
    if facility is None or facility.company_id != company.id:
        return ["The facility is not one of this account's"]
    return []


def _record(item: Collateral) -> dict[str, Any]:
    return {
        "company_id": str(item.company_id),
        "facility_id": str(item.facility_id) if item.facility_id else None,
        "collateral_type": item.collateral_type.value,
        "description": item.description,
        "market_value": str(item.market_value),
        "currency": item.currency,
        "valuation_date": item.valuation_date.isoformat() if item.valuation_date else None,
        "valuer": item.valuer,
        "charge_registered": item.charge_registered,
        "guarantor_name": item.guarantor_name,
        "status": item.status.value,
    }


async def create(
    session: AsyncSession, company: Company, data: CollateralIn, user: User, today: date
) -> Collateral:
    problems = await _check_facility(session, company, data.facility_id)
    if data.currency is not None and data.currency.upper() != company.currency:
        problems.append(f"Security is recorded in the account's currency ({company.currency})")
    if data.valuation_date is not None and data.valuation_date > today:
        problems.append("The valuation date can't be in the future")
    if problems:
        raise CollateralError(problems)
    item = Collateral(
        id=uuid.uuid4(),
        company_id=company.id,
        facility_id=data.facility_id,
        collateral_type=data.collateral_type,
        description=data.description,
        market_value=data.market_value,
        currency=company.currency,
        valuation_date=data.valuation_date,
        valuer=(data.valuer or "").strip() or None,
        charge_registered=data.charge_registered,
        guarantor_name=data.guarantor_name,
        status=CollateralStatus.ACTIVE,
    )
    session.add(item)
    await session.flush()
    await audit.record(
        session,
        action="collateral.create",
        entity_type="collateral",
        entity_id=item.id,
        payload=_record(item),
        actor_user_id=user.id,
    )
    return item


async def update(
    session: AsyncSession, item: Collateral, data: CollateralPatch, user: User, today: date
) -> Collateral:
    """Apply the fields set in `data`. Audits the fields that changed, before and after."""
    changes = data.model_dump(exclude_unset=True)
    problems = []
    if item.status == CollateralStatus.RELEASED:
        problems.append("A released item can't be changed")
    for key in ("description", "market_value", "charge_registered", "status"):
        if key in changes and changes[key] is None:
            problems.append(f"{key} can't be cleared")
    if changes.get("status") == CollateralStatus.ACTIVE and item.status == CollateralStatus.ACTIVE:
        changes.pop("status")
    new_value = changes.get("market_value")
    if (
        new_value is not None
        and new_value != item.market_value
        and item.collateral_type in REVALUED
        and changes.get("valuation_date") is None
    ):
        problems.append("A new market value needs its valuation date")
    if changes.get("valuation_date") is not None and changes["valuation_date"] > today:
        problems.append("The valuation date can't be in the future")
    # The valuation date sets the VALUATION_STALE severity, so on a revalued item it can't be
    # cleared (an undated item reads MEDIUM) or moved back. The scan never lowers an open HIGH
    # alert either (`graphs.ews.create_ews_records`), so only credit closes one.
    if item.collateral_type in REVALUED and item.valuation_date is not None:
        if "valuation_date" in changes and changes["valuation_date"] is None:
            problems.append("The valuation date can't be cleared")
        elif (
            changes.get("valuation_date") is not None
            and changes["valuation_date"] < item.valuation_date
        ):
            problems.append(
                "The valuation date can't go back before the one on record "
                f"({item.valuation_date.isoformat()})"
            )
    if problems:
        raise CollateralError(problems)
    if "description" in changes:
        changes["description"] = changes["description"].strip()
    if "valuer" in changes:
        changes["valuer"] = (changes["valuer"] or "").strip() or None
    before = _record(item)
    for key, value in changes.items():
        setattr(item, key, value)
    after = _record(item)
    diff = {k: {"from": before[k], "to": after[k]} for k in after if after[k] != before[k]}
    if diff:
        await session.flush()
        await audit.record(
            session,
            action="collateral.update",
            entity_type="collateral",
            entity_id=item.id,
            payload={"company_id": str(item.company_id), "changes": diff},
            actor_user_id=user.id,
        )
    return item
