"""Early-warning rules (SPEC 4.2, graph 3). Deterministic: no LLM decides whether a signal fires.

`load_inputs` reads what the rules need for every company; `evaluate` turns one company's inputs
into findings. Each finding carries the exact metric values that fired it and the ids of the
records they came from, so the agent can cite them and the Risk radar can show them.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import (
    AuditEvent,
    Collateral,
    Company,
    Document,
    Facility,
    FacilityUtilization,
    FinancialSnapshot,
)
from app.models.enums import (
    CollateralStatus,
    CovenantTestStatus,
    DocumentType,
    EwsTrigger,
    PeriodType,
    Product,
    Severity,
    VerificationStatus,
)
from app.services import collateral as security
from app.services import covenants as cov
from app.services import financial_math as fm

WORKING_CAPITAL_PRODUCTS = frozenset({Product.WORKING_CAPITAL, Product.MURABAHA})
EXPIRING_DOCS = frozenset({DocumentType.TRADE_LICENSE, DocumentType.CR_CERTIFICATE})

SEVERITY_ORDER = [Severity.LOW, Severity.MEDIUM, Severity.HIGH, Severity.CRITICAL]


@dataclass
class CompanyInputs:
    company: Company
    snapshots: list[FinancialSnapshot]  # monthly, oldest first
    facilities: list[Facility]
    utilization: dict[uuid.UUID, list[FacilityUtilization]] = field(default_factory=dict)
    documents: list[Document] = field(default_factory=list)
    collaterals: list[Collateral] = field(default_factory=list)  # active only
    # Every covenant test due by the scan day (`covenants.due_tests`), oldest first.
    covenant_tests: list[cov.PeriodTest] = field(default_factory=list)
    # Each facility's limit changes (`limit_history`): (booking day, limit before), oldest first.
    limit_changes: dict[uuid.UUID, list[tuple[date, Decimal]]] = field(default_factory=dict)


@dataclass(frozen=True)
class Finding:
    trigger: EwsTrigger
    severity: Severity
    metrics: dict[str, Any]
    source_record_ids: list[uuid.UUID]


def _s(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def cashflow_drop(inp: CompanyInputs, s: Settings) -> Finding | None:
    """Average bank balance down more than the threshold across the last two months."""
    if len(inp.snapshots) < 3:
        return None
    start, end = inp.snapshots[-3], inp.snapshots[-1]
    change = fm.pct_change(start.avg_bank_balance, end.avg_bank_balance)
    if change is None or change >= -s.ews_balance_drop_pct:
        return None
    return Finding(
        EwsTrigger.CASHFLOW_DROP,
        Severity.CRITICAL if change <= Decimal(-40) else Severity.HIGH,
        {
            "from_period": start.period_end.isoformat(),
            "to_period": end.period_end.isoformat(),
            "from_balance": str(start.avg_bank_balance),
            "to_balance": str(end.avg_bank_balance),
            "change_pct": str(change),
            "threshold_pct": str(-s.ews_balance_drop_pct),
            "currency": inp.company.currency,
        },
        [start.id, end.id],
    )


LimitChanges = dict[uuid.UUID, list[tuple[date, Decimal]]]


def limit_on(current: Decimal, changes: Iterable[tuple[date, Decimal]], as_of: date) -> Decimal:
    """The limit in force on `as_of`: the limit before the first change booked after that day, or
    the current limit if none was. A renewal rewrites the limit in place, so a weekly utilisation
    point is measured against the limit that applied when it was recorded, not today's: a renewal
    that lowers the limit to current usage doesn't turn months of moderate drawings into a run
    above the line. A point dated on the booking day is measured against the new limit."""
    for booked_on, before in sorted(changes):
        if as_of < booked_on:
            return before
    return current


async def limit_history(
    session: AsyncSession, facility_ids: Iterable[uuid.UUID] | None = None
) -> LimitChanges:
    """Every limit change of the facilities (all, if `facility_ids` is None), from their
    `facility.renewed` audit events: (booking day, limit before), oldest first. Only renewals
    change a booked facility's limit."""
    query = select(AuditEvent).where(AuditEvent.action == "facility.renewed")
    if facility_ids is not None:
        query = query.where(AuditEvent.entity_id.in_([str(i) for i in facility_ids]))
    out: LimitChanges = {}
    for e in await session.scalars(query.order_by(AuditEvent.seq)):
        payload = e.payload or {}
        before = (payload.get("before") or {}).get("sanctioned_limit")
        after = (payload.get("after") or {}).get("sanctioned_limit")
        if e.entity_id is None or before is None or before == after:
            continue
        booked = payload.get("booked_on")
        booked_on = date.fromisoformat(booked) if booked else e.occurred_at.date()
        out.setdefault(uuid.UUID(e.entity_id), []).append((booked_on, Decimal(before)))
    for changes in out.values():
        changes.sort()
    return out


def utilization_spikes(inp: CompanyInputs, s: Settings) -> list[Finding]:
    """Working-capital utilisation above the threshold on every weekly point for N+ days. Each
    point is measured against the limit in force when it was recorded (`limit_on`)."""
    out = []
    for f in inp.facilities:
        if f.product not in WORKING_CAPITAL_PRODUCTS:
            continue
        changes = inp.limit_changes.get(f.id, [])
        points = [
            (u.as_of, pct)
            for u in inp.utilization.get(f.id, [])
            if (
                pct := fm.utilization_pct(
                    u.utilized_amount, limit_on(f.sanctioned_limit, changes, u.as_of)
                )
            )
            is not None
        ]
        days = fm.days_continuously_above(points, s.ews_utilization_pct)
        if days < s.ews_utilization_days:
            continue
        latest = max(points)[1]
        out.append(
            Finding(
                EwsTrigger.UTILIZATION_SPIKE,
                Severity.HIGH if days >= 60 or latest >= Decimal(97) else Severity.MEDIUM,
                {
                    "facility_product": f.product.value,
                    "days_above": days,
                    "latest_utilization_pct": str(latest),
                    "threshold_pct": str(s.ews_utilization_pct),
                    "threshold_days": s.ews_utilization_days,
                },
                [f.id],
            )
        )
    return out


def bounced_cheques(inp: CompanyInputs, s: Settings) -> Finding | None:
    if not inp.snapshots or inp.snapshots[-1].bounced_cheques <= 0:
        return None
    latest = inp.snapshots[-1]
    return Finding(
        EwsTrigger.BOUNCED_CHEQUES,
        Severity.HIGH if latest.bounced_cheques >= 3 else Severity.MEDIUM,
        {"period": latest.period_end.isoformat(), "count": latest.bounced_cheques},
        [latest.id],
    )


def documents_in_force(documents: Iterable[Document]) -> dict[DocumentType, tuple[date, Document]]:
    """For each type in `EXPIRING_DOCS`, the document in force and its expiry date.

    In force is the rule behind the Accounts list's next expiry, which the early-warning rule and
    the briefing share: the verified document with the latest expiry date. A verified renewal takes
    over from the old document; pending and rejected uploads and undated documents don't count. Of
    two with the same date, the one added first stays in force, so a copy uploaded later doesn't
    take its place.
    """
    in_force: dict[DocumentType, tuple[date, Document]] = {}
    for d in sorted(documents, key=lambda doc: (doc.created_at, str(doc.id))):
        if (
            d.doc_type in EXPIRING_DOCS
            and d.verification_status == VerificationStatus.VERIFIED
            and d.expiry_date is not None
            and (d.doc_type not in in_force or d.expiry_date > in_force[d.doc_type][0])
        ):
            in_force[d.doc_type] = (d.expiry_date, d)
    return in_force


def renewal_complete(documents: Iterable[Document], today: date, window_days: int) -> bool:
    """Both the trade licence and the CR certificate have a document in force, and neither
    expires within `window_days` (the DOC_EXPIRY threshold) of today, so neither would alert."""
    in_force = documents_in_force(documents)
    return all(t in in_force and (in_force[t][0] - today).days > window_days for t in EXPIRING_DOCS)


def doc_expiries(inp: CompanyInputs, s: Settings, today: date) -> list[Finding]:
    """The trade licence or CR certificate in force (`documents_in_force`) expires within the
    threshold.

    The finding cites the document in force, which is how the scan matches it to an alert already
    open on that document, so uploading a copy doesn't raise a second alert.
    """
    out = []
    for doc_type, (expiry, d) in sorted(documents_in_force(inp.documents).items()):
        days_left = (expiry - today).days
        if days_left > s.ews_doc_expiry_days:
            continue
        out.append(
            Finding(
                EwsTrigger.DOC_EXPIRY,
                Severity.HIGH if days_left <= 7 else Severity.MEDIUM,
                {
                    "document_type": doc_type.value,
                    "expiry_date": expiry.isoformat(),
                    "days_left": days_left,
                    "threshold_days": s.ews_doc_expiry_days,
                },
                [d.id],
            )
        )
    return out


def covenant_breaches(inp: CompanyInputs, s: Settings) -> list[Finding]:
    """The latest testable test of each covenant breached (and not waived): HIGH. The finding cites
    the facility and the test, so there is one alert per test period: a rescan of the same period
    refreshes it, and a waived period raises none."""
    products = {f.id: f.product for f in inp.facilities}
    by_facility: dict[uuid.UUID, list[cov.PeriodTest]] = {}
    for t in inp.covenant_tests:
        by_facility.setdefault(t.facility_id, []).append(t)
    out = []
    for facility_id, tests in by_facility.items():
        for key, t in sorted(cov.latest_testable(tests).items()):
            if t.status != CovenantTestStatus.BREACHED:
                continue
            out.append(
                Finding(
                    EwsTrigger.COVENANT_BREACH,
                    Severity.HIGH,
                    {
                        "facility_product": products[facility_id].value,
                        "metric": t.metric,
                        "operator": t.operator,
                        "threshold": cov.threshold_text(t.threshold),
                        "actual": _s(t.value),
                        "period": t.test_date.isoformat(),
                        "frequency": t.frequency,
                        "covenant_key": key,
                    },
                    [facility_id, t.id],
                )
            )
    return out


def stale_valuations(inp: CompanyInputs, s: Settings, today: date) -> list[Finding]:
    """An active real-estate or receivables item whose valuation is older than
    `COLLATERAL_VALUATION_MAX_MONTHS` (MEDIUM; HIGH past twice that) or has no date (MEDIUM).
    The finding cites the collateral item, so a rescan refreshes the same alert."""
    out = []
    max_months = s.collateral_valuation_max_months
    for item in sorted(inp.collaterals, key=lambda c: str(c.id)):
        level = security.stale_level(item, today, max_months)
        if level is None:
            continue
        valued = item.valuation_date
        out.append(
            Finding(
                EwsTrigger.VALUATION_STALE,
                level,
                {
                    "collateral_type": item.collateral_type.value,
                    "valuation_date": valued.isoformat() if valued else None,
                    "age_days": (today - valued).days if valued else None,
                    "max_months": max_months,
                },
                [item.id],
            )
        )
    return out


def evaluate(inp: CompanyInputs, s: Settings, today: date) -> list[Finding]:
    findings: list[Finding] = []
    for single in (cashflow_drop(inp, s), bounced_cheques(inp, s)):
        if single is not None:
            findings.append(single)
    findings += utilization_spikes(inp, s)
    findings += doc_expiries(inp, s, today)
    findings += covenant_breaches(inp, s)
    findings += stale_valuations(inp, s, today)
    return findings


def worst(severities: list[Severity]) -> Severity:
    return max(severities, key=SEVERITY_ORDER.index)


async def load_inputs(session: AsyncSession, today: date | None = None) -> list[CompanyInputs]:
    """What the rules need for every company, including the covenant tests due by `today`."""
    today = today or datetime.now(UTC).date()
    companies = list(await session.scalars(select(Company).order_by(Company.legal_name)))
    by_id = {c.id: CompanyInputs(company=c, snapshots=[], facilities=[]) for c in companies}
    for snap in await session.scalars(
        select(FinancialSnapshot)
        .where(FinancialSnapshot.period_type == PeriodType.MONTHLY)
        .order_by(FinancialSnapshot.period_end)
    ):
        by_id[snap.company_id].snapshots.append(snap)
    facilities = {f.id: f for f in await session.scalars(select(Facility))}
    for f in facilities.values():
        by_id[f.company_id].facilities.append(f)
    for u in await session.scalars(select(FacilityUtilization).order_by(FacilityUtilization.as_of)):
        by_id[facilities[u.facility_id].company_id].utilization.setdefault(
            u.facility_id, []
        ).append(u)
    for facility_id, changes in (await limit_history(session)).items():
        if facility_id in facilities:
            by_id[facilities[facility_id].company_id].limit_changes[facility_id] = changes
    # Every licence and certificate, whatever its status: `doc_expiries` picks the one in force.
    for d in await session.scalars(select(Document).where(Document.doc_type.in_(EXPIRING_DOCS))):
        by_id[d.company_id].documents.append(d)
    for item in await session.scalars(
        select(Collateral).where(Collateral.status == CollateralStatus.ACTIVE)
    ):
        by_id[item.company_id].collaterals.append(item)
    waivers = await cov.waivers_for(session)
    for f in facilities.values():
        if f.covenants:
            inp = by_id[f.company_id]
            inp.covenant_tests += cov.due_tests(f, inp.snapshots, waivers, today)
    return list(by_id.values())
