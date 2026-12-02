"""Idempotent synthetic seed data (SPEC 6).

Every row gets a UUID derived from a stable name (or, for history rows, from its date), and rows
are written with `merge`, so running it twice on the same day leaves exactly the same rows. Dates
are relative to the day you run it, so the planted anomalies (for example a licence expiring
within 30 days) stay current; re-running in a later week adds that week's history rows.

All companies and people are invented.

    uv run python -m app.db.seed
"""

import asyncio
import random
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import hash_password
from app.db.session import dispose_engine, get_sessionmaker
from app.models import (
    BeneficialOwner,
    Collateral,
    Company,
    Contact,
    CreditDecision,
    Deal,
    DecisionCondition,
    Document,
    Facility,
    FacilityUtilization,
    FinancialSnapshot,
    Interaction,
    ScreeningResult,
    Task,
    User,
)
from app.models.base import Base
from app.models.enums import (
    ISLAMIC_PRODUCTS,
    CollateralStatus,
    CollateralType,
    ConditionStatus,
    CreditOutcome,
    DealStage,
    DocumentType,
    InteractionType,
    KybStatus,
    MsmeTier,
    PeriodType,
    Product,
    Role,
    ScreeningResultStatus,
    ScreeningStatus,
    TaskSource,
    TaskStatus,
    VerificationStatus,
    WatchStatus,
)
from app.services import financial_math as fm
from app.services import watchlist
from app.services.fx import ILLUSTRATIVE_FX_PER_USD

NAMESPACE = uuid.UUID("6f1c3c2e-6d1e-4c38-9a59-3f5f0f6c2a11")
CENT = Decimal("0.01")

# Local currency units per USD (pegged rates, rounded). The portfolio view uses the same table.
FX_PER_USD = ILLUSTRATIVE_FX_PER_USD
COUNTRY_CCY = {"BH": "BHD", "SA": "SAR", "AE": "AED", "KW": "KWD", "OM": "OMR", "QA": "QAR"}


def sid(*parts: object) -> uuid.UUID:
    return uuid.uuid5(NAMESPACE, "/".join(str(p) for p in parts))


def money(x: Decimal | float | int) -> Decimal:
    return Decimal(str(x)).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class SeedUser:
    key: str
    email: str
    full_name: str
    role: Role
    branch: str


USERS = [
    SeedUser("rm", "rm@demo.local", "Layla Rahman", Role.RM, "Manama Business Centre"),
    SeedUser("rm2", "rm2@demo.local", "Yusuf Darwish", Role.RM, "Riffa Business Centre"),
    SeedUser("credit", "credit@demo.local", "Omar Faris", Role.CREDIT_OFFICER, "Head Office"),
    SeedUser("compliance", "compliance@demo.local", "Noura Saleh", Role.COMPLIANCE, "Head Office"),
    SeedUser("admin", "admin@demo.local", "Demo Admin", Role.ADMIN, "Head Office"),
]


@dataclass(frozen=True)
class SeedCompany:
    key: str
    legal_name: str
    trading_name: str
    country: str
    industry: str
    turnover_usd: int
    anomaly: str | None = None


COMPANIES = [
    SeedCompany(
        "pearl-bay",
        "Pearl Bay Food Industries W.L.L.",
        "Pearl Bay Foods",
        "BH",
        "Manufacturing",
        6_200_000,
        anomaly="doc_expiry",
    ),
    SeedCompany(
        "dunes-logistics",
        "Dunes Freight & Logistics Co.",
        "Dunes Freight",
        "SA",
        "Transportation and storage",
        11_500_000,
        anomaly="cashflow_drop",
    ),
    SeedCompany(
        "falcon-steel",
        "Falcon Light Steel Fabrication LLC",
        "Falcon Steel",
        "AE",
        "Manufacturing",
        8_400_000,
        anomaly="utilization_spike",
    ),
    SeedCompany(
        "oasis-clinics",
        "Oasis Family Clinics W.L.L.",
        "Oasis Clinics",
        "BH",
        "Human health activities",
        2_100_000,
        anomaly="bounced_cheques",
    ),
    SeedCompany(
        "gulf-spice",
        "Gulf Spice Trading Company",
        "Gulf Spice",
        "KW",
        "Wholesale and retail trade",
        3_900_000,
        anomaly="ubo_mismatch",
    ),
    SeedCompany(
        "sadaf-build",
        "Sadaf Building Contracting LLC",
        "Sadaf Build",
        "OM",
        "Construction",
        14_200_000,
    ),
    SeedCompany(
        "nakheel-dates",
        "Nakheel Premium Dates Co.",
        "Nakheel Dates",
        "SA",
        "Manufacturing",
        4_700_000,
    ),
    SeedCompany(
        "marina-cafe",
        "Marina Cafe Group W.L.L.",
        "Marina Cafe",
        "QA",
        "Accommodation and food service",
        1_300_000,
    ),
    SeedCompany(
        "azure-pack",
        "Azure Packaging Solutions LLC",
        "Azure Pack",
        "AE",
        "Manufacturing",
        5_600_000,
    ),
    SeedCompany(
        "riffa-medical",
        "Riffa Medical Supplies W.L.L.",
        "Riffa Medical",
        "BH",
        "Wholesale and retail trade",
        950_000,
    ),
    SeedCompany(
        "caravan-cold",
        "Caravan Cold Chain Co.",
        "Caravan Cold Chain",
        "KW",
        "Transportation and storage",
        7_300_000,
    ),
    SeedCompany(
        "lulu-bakers",
        "Golden Crescent Bakeries LLC",
        "Golden Crescent",
        "OM",
        "Accommodation and food service",
        640_000,
    ),
    SeedCompany(
        "horizon-dental",
        "Horizon Dental Centre W.L.L.",
        "Horizon Dental",
        "QA",
        "Human health activities",
        1_800_000,
    ),
    SeedCompany(
        "souq-electro",
        "Souq Electrical Wholesale Co.",
        "Souq Electrical",
        "SA",
        "Wholesale and retail trade",
        9_800_000,
    ),
    SeedCompany(
        "tide-print",
        "Tide Print & Media W.L.L.",
        "Tide Print",
        "BH",
        "Information and communication",
        280_000,
    ),
]

OWNER_NAMES = [
    "Khalid Mansour",
    "Fatima Al Aswad",
    "Yousef Darwish",
    "Mariam Qasim",
    "Hassan Jaber",
    "Aisha Nasser",
    "Saeed Karim",
    "Huda Mahmoud",
    "Tariq Hamdan",
    "Salma Idris",
    "Rashid Bakr",
    "Dana Yaqoob",
]
CONTACT_TITLES = ["Finance Manager", "Managing Director", "Chief Accountant", "Operations Head"]
DEAL_STAGES = [
    DealStage.LEAD,
    DealStage.QUALIFICATION,
    DealStage.DOC_COLLECTION,
    DealStage.CREDIT_UNDERWRITING,
    DealStage.CREDIT_UNDERWRITING,
    DealStage.APPROVAL,
    DealStage.DISBURSED,
    DealStage.LOST,
]
STAGE_PROBABILITY = {
    DealStage.LEAD: 10,
    DealStage.QUALIFICATION: 25,
    DealStage.DOC_COLLECTION: 40,
    DealStage.CREDIT_UNDERWRITING: 60,
    DealStage.APPROVAL: 80,
    DealStage.DISBURSED: 100,
    DealStage.LOST: 0,
}


def tier_for(turnover_usd: int) -> MsmeTier:
    if turnover_usd < 1_000_000:
        return MsmeTier.MICRO
    if turnover_usd < 5_000_000:
        return MsmeTier.SMALL
    return MsmeTier.MEDIUM


def month_ends(today: date, n: int) -> list[date]:
    """The last n month-ends before today, oldest first."""
    ends: list[date] = []
    d = today.replace(day=1) - timedelta(days=1)
    for _ in range(n):
        ends.append(d)
        d = d.replace(day=1) - timedelta(days=1)
    return list(reversed(ends))


def build(today: date, password_hash: str) -> list[Base]:
    rows: list[Base] = []
    users = {
        u.key: User(
            id=sid("user", u.key),
            email=u.email,
            full_name=u.full_name,
            role=u.role,
            branch=u.branch,
            password_hash=password_hash,
            is_active=True,
        )
        for u in USERS
    }
    rows.extend(users.values())

    for idx, c in enumerate(COMPANIES):
        # Layla runs the first eight accounts (with every planted anomaly), Yusuf the rest.
        rm = users["rm"] if idx < 8 else users["rm2"]
        rng = random.Random(c.key)  # stable per company
        ccy = COUNTRY_CCY[c.country]
        fx = FX_PER_USD[ccy]
        turnover = money(c.turnover_usd * fx)
        cid = sid("company", c.key)
        kyb_status = KybStatus.PENDING_RENEWAL if c.anomaly == "doc_expiry" else KybStatus.VERIFIED
        rows.append(
            Company(
                id=cid,
                legal_name=c.legal_name,
                trading_name=c.trading_name,
                cr_number=f"{c.country}-{100000 + idx * 7919}",
                country=c.country,
                industry=c.industry,
                tier=tier_for(c.turnover_usd),
                annual_turnover=turnover,
                currency=ccy,
                risk_rating=rng.randint(3, 6) + (2 if c.anomaly else 0),
                kyb_status=kyb_status,
                kyb_next_review=today + timedelta(days=rng.randint(60, 300)),
                rm_id=rm.id,
            )
        )

        # Owners: two or three, summing to 100%.
        names = rng.sample(OWNER_NAMES, 3)
        splits = (
            [Decimal("60"), Decimal("40")]
            if idx % 2
            else [Decimal("45"), Decimal("30"), Decimal("25")]
        )
        for i, pct in enumerate(splits):
            rows.append(
                BeneficialOwner(
                    id=sid("owner", c.key, i),
                    company_id=cid,
                    full_name=names[i],
                    nationality=c.country,
                    ownership_pct=pct,
                    pep_status=ScreeningStatus.CLEAR,
                    sanctions_status=ScreeningStatus.CLEAR,
                )
            )

        # Two different people. Draw from rng as before so the rest of the seed stays the same,
        # and if the second draw repeats the first, take the next name in the list.
        contact_names: list[str] = []
        for _ in range(2):
            name = rng.choice(OWNER_NAMES)
            if name in contact_names:
                name = OWNER_NAMES[(OWNER_NAMES.index(name) + 1) % len(OWNER_NAMES)]
            contact_names.append(name)
        for i, name in enumerate(contact_names):
            rows.append(
                Contact(
                    id=sid("contact", c.key, i),
                    company_id=cid,
                    full_name=name,
                    title=CONTACT_TITLES[(idx + i) % len(CONTACT_TITLES)],
                    email=f"{name.split()[0].lower()}@{c.key}.example",
                    phone=f"+000 5{idx:02d}{i} 0000",
                    is_primary=i == 0,
                )
            )

        # Facilities: working capital for everyone, plus one more product.
        monthly_rev = turnover / 12
        wc_product = Product.MURABAHA if idx % 3 == 0 else Product.WORKING_CAPITAL
        second = [
            Product.TERM_LOAN,
            Product.TRADE_FINANCE_LC,
            Product.IJARA,
            Product.LETTER_OF_GUARANTEE,
            Product.FX_LINE,
        ][idx % 5]
        facilities: list[tuple[str, Product, Decimal]] = [
            ("wc", wc_product, money(monthly_rev * Decimal("1.5"))),
            ("second", second, money(monthly_rev * Decimal("2.5"))),
        ]
        for fkey, product, limit in facilities:
            fid = sid("facility", c.key, fkey)
            covenants = (
                [{"metric": "DSCR", "operator": ">=", "threshold": "1.25"}]
                if product in (Product.TERM_LOAN, Product.IJARA)
                else []
            )
            base_util = Decimal(str(rng.uniform(0.45, 0.75)))
            week_start = today - timedelta(days=today.weekday())  # Monday, stable all week
            points: list[tuple[date, Decimal]] = []
            for w in range(26):
                drift = Decimal(str(rng.uniform(-0.05, 0.05)))
                ratio = min(max(base_util + drift, Decimal("0.05")), Decimal("0.88"))
                if c.anomaly == "utilization_spike" and fkey == "wc" and w >= 20:
                    ratio = Decimal(str(rng.uniform(0.925, 0.97)))  # last 6 weeks above 92%
                points.append((week_start - timedelta(weeks=25 - w), money(limit * ratio)))
            # Parent first: merge() autoflushes, so children must not precede their parent.
            rows.append(
                Facility(
                    id=fid,
                    company_id=cid,
                    product=product,
                    is_islamic=product in ISLAMIC_PRODUCTS,
                    sanctioned_limit=limit,
                    utilized_amount=points[-1][1],
                    rate_pct=Decimal(str(round(rng.uniform(5.5, 8.5), 2))),
                    start_date=today - timedelta(days=rng.randint(200, 900)),
                    maturity_date=today + timedelta(days=rng.randint(120, 1400)),
                    covenants=covenants,
                )
            )
            rows.extend(
                FacilityUtilization(
                    id=sid("util", fid, as_of), facility_id=fid, as_of=as_of, utilized_amount=used
                )
                for as_of, used in points
            )

        # Six monthly snapshots of raw inputs.
        total_debt = money(sum(lim for _, _, lim in facilities) * Decimal("0.6"))
        balances: list[Decimal] = []
        for m, period_end in enumerate(month_ends(today, 6)):
            season = Decimal(str(1 + 0.08 * ((m % 3) - 1)))
            revenue = money(monthly_rev * season * Decimal(str(rng.uniform(0.95, 1.05))))
            ebitda = money(revenue * Decimal(str(rng.uniform(0.12, 0.18))))
            interest = money(total_debt * Decimal("0.07") / 12)
            principal = money(total_debt / 48)
            balance = money(revenue * Decimal(str(rng.uniform(0.32, 0.38))))
            if c.anomaly == "cashflow_drop" and m >= 4:
                # Anchor to month 3 so seasonality can't dilute it: -20%, then -38% (> 25% rule).
                balance = money(balances[3] * (Decimal("0.80") if m == 4 else Decimal("0.62")))
            balances.append(balance)
            bounced = 3 if c.anomaly == "bounced_cheques" and m == 5 else 0
            rows.append(
                FinancialSnapshot(
                    id=sid("snapshot", c.key, period_end),
                    company_id=cid,
                    period_end=period_end,
                    period_type=PeriodType.MONTHLY,
                    revenue=revenue,
                    ebitda=ebitda,
                    net_profit=money((ebitda - interest) * Decimal("0.85")),
                    interest_expense=interest,
                    principal_repayment=principal,
                    total_debt=total_debt,
                    total_equity=money(turnover * Decimal("0.35")),
                    current_assets=money(revenue * Decimal("2.4")),
                    current_liabilities=money(revenue * Decimal("1.8")),
                    avg_bank_balance=balance,
                    bounced_cheques=bounced,
                )
            )

        # Documents.
        licence_expiry = today + timedelta(
            days=18 if c.anomaly == "doc_expiry" else rng.randint(120, 600)
        )
        rows.append(
            Document(
                id=sid("doc", c.key, "licence"),
                company_id=cid,
                doc_type=DocumentType.TRADE_LICENSE,
                file_name=f"{c.key}-trade-licence.pdf",
                expiry_date=licence_expiry,
                verification_status=VerificationStatus.VERIFIED,
                extracted_fields={},
            )
        )
        rows.append(
            Document(
                id=sid("doc", c.key, "cr"),
                company_id=cid,
                doc_type=DocumentType.CR_CERTIFICATE,
                file_name=f"{c.key}-cr-certificate.pdf",
                expiry_date=today + timedelta(days=rng.randint(200, 700)),
                verification_status=VerificationStatus.VERIFIED,
                extracted_fields={},
            )
        )
        declared = list(zip(names, splits, strict=False))
        if c.anomaly == "ubo_mismatch":
            # The declaration disagrees with the database: owner 2 now holds 35%, owner 3 15%.
            declared = [
                (names[0], Decimal("50")),
                (names[1], Decimal("35")),
                (names[2], Decimal("15")),
            ]
        rows.append(
            Document(
                id=sid("doc", c.key, "ubo"),
                company_id=cid,
                doc_type=DocumentType.UBO_DECLARATION,
                file_name=f"{c.key}-ubo-declaration.txt",
                content_text="UBO DECLARATION\n" + "\n".join(f"{n}: {p}%" for n, p in declared),
                verification_status=(
                    VerificationStatus.PENDING
                    if c.anomaly == "ubo_mismatch"
                    else VerificationStatus.VERIFIED
                ),
                extracted_fields={},
            )
        )

        # Interactions.
        for i in range(3):
            when = datetime.combine(
                today - timedelta(days=12 + i * 27 + idx), time(10, 0), tzinfo=UTC
            )
            itype = [InteractionType.MEETING, InteractionType.CALL, InteractionType.SITE_VISIT][i]
            rows.append(
                Interaction(
                    id=sid("interaction", c.key, i),
                    company_id=cid,
                    user_id=rm.id,
                    interaction_type=itype,
                    occurred_at=when,
                    summary=f"{itype.value.replace('_', ' ').title()} with {c.trading_name}",
                    notes="Synthetic note for demo purposes.",
                )
            )

        # Deals for most companies.
        if idx < len(DEAL_STAGES) + 4:
            stage = DEAL_STAGES[idx % len(DEAL_STAGES)]
            product = [
                Product.TERM_LOAN,
                Product.MURABAHA,
                Product.TRADE_FINANCE_LC,
                Product.WORKING_CAPITAL,
            ][idx % 4]
            rows.append(
                Deal(
                    id=sid("deal", c.key),
                    company_id=cid,
                    title=f"{c.trading_name} — {product.value.replace('_', ' ').title()}",
                    product=product,
                    stage=stage,
                    requested_amount=money(monthly_rev * Decimal(str(rng.choice([1, 2, 3])))),
                    probability_pct=STAGE_PROBABILITY[stage],
                    expected_close=today + timedelta(days=rng.randint(10, 120)),
                    owner_id=rm.id,
                )
            )

        rows.append(
            Task(
                id=sid("task", c.key),
                company_id=cid,
                assignee_id=rm.id,
                title=f"Quarterly review call: {c.trading_name}",
                due_date=today + timedelta(days=rng.randint(3, 40)),
                source=TaskSource.MANUAL,
            )
        )

    plant_kyb_flag(rows, today)
    plant_screening_match(rows, today)
    plant_covenant_frequency(rows)
    plant_credit(rows, today)
    plant_collateral(rows, today)
    plant_covenant_tests(rows, today)
    plant_watchlist(rows, today)
    plant_renewals(rows, today)
    return rows


def plant_kyb_flag(rows: list[Base], today: date) -> None:
    """Banking depth, step A: Marina Cafe's KYB is flagged because a re-uploaded licence failed the
    check. The original verified licence is still in force, so clearing the flag goes to VERIFIED.
    Applied after the other rows are built and draws no random numbers, so nothing else moves."""
    key = "marina-cafe"
    company = next(r for r in rows if isinstance(r, Company) and r.id == sid("company", key))
    company.kyb_status = KybStatus.FLAGGED
    wrong_cr = "QA-100777"
    rows.append(
        Document(
            id=sid("doc", key, "licence-reupload"),
            company_id=company.id,
            doc_type=DocumentType.TRADE_LICENSE,
            file_name=f"{key}-trade-licence-reupload.txt",
            content_text=(
                "TRADE LICENCE\n"
                f"Legal name: {company.legal_name}\n"
                f"CR number: {wrong_cr}\n"
                f"Expiry date: {(today + timedelta(days=400)).isoformat()}\n"
            ),
            verification_status=VerificationStatus.REJECTED,
            extracted_fields={
                "cr_number": wrong_cr,
                "discrepancies": [
                    {
                        "kind": "cr_number",
                        "detail": f"CR number {wrong_cr} on the licence does not match the "
                        f"record ({company.cr_number})",
                    }
                ],
            },
        )
    )


SCREENING_PLANT = ("oasis-clinics", 0, "FTL-S-001")


def plant_screening_match(rows: list[Base], today: date) -> None:
    """Banking depth, step B: Oasis Clinics' largest owner is a possible match on the fictional
    sanctions test list (a spelling variant of their name, same nationality), so their sanctions
    screening is PENDING and the deal in underwriting can't go to approval until compliance
    resolves it. Every other seeded owner screens clear (a test checks this). Applied after the
    other rows are built and draws no random numbers."""
    from app.services import screening  # local: keeps the seed's import light

    key, index, entry_id = SCREENING_PLANT
    owner = next(
        r for r in rows if isinstance(r, BeneficialOwner) and r.id == sid("owner", key, index)
    )
    entry = next(e for e in screening.load_list() if e.id == entry_id)
    found = screening.match(owner.full_name, owner.nationality, entry)
    owner.sanctions_status = ScreeningStatus.PENDING
    rows.append(
        ScreeningResult(
            id=sid("screening", key, index, entry_id),
            company_id=owner.company_id,
            owner_id=owner.id,
            list_type=entry.list,
            entry_id=entry.id,
            entry_name=entry.name,
            score=found.score,
            matched_fields=found.matched_fields,
            status=ScreeningResultStatus.POSSIBLE_MATCH,
            screened_at=datetime.combine(today - timedelta(days=1), time(9, 0), tzinfo=UTC),
            resolved_by_id=None,
            resolved_at=None,
            approval_item_id=None,
        )
    )


CREDIT_DECIDED = "nakheel-dates"  # DISBURSED deal: its decision booked the second facility
CREDIT_CHECKLIST = ("sadaf-build", "nakheel-dates")  # deals that need a complete checklist


def plant_credit(rows: list[Base], today: date) -> None:
    """Banking depth, step C. Every company gets a next credit review 90 to 360 days out, from
    its own generator. Sadaf Build (in Approval, undecided) and Nakheel Dates (booked) get the
    verified financial statements and bank statement a complete checklist needs, so Sadaf can be
    booked once decided. Nakheel's disbursed deal gets the decision that booked its second
    facility: approved with one condition, met. Applied after the other rows are built; draws
    nothing from the per-company generators."""
    companies = {r.id: r for r in rows if isinstance(r, Company)}
    for c in COMPANIES:
        company = companies[sid("company", c.key)]
        company.next_credit_review = today + timedelta(
            days=random.Random(f"{c.key}:credit-review").randint(90, 360)
        )
    for key in CREDIT_CHECKLIST:
        cid = sid("company", key)
        for doc_key, doc_type, label in (
            ("financials", DocumentType.FINANCIAL_STATEMENT, "financial-statements"),
            ("bank-statement", DocumentType.BANK_STATEMENT, "bank-statement"),
        ):
            rows.append(
                Document(
                    id=sid("doc", key, doc_key),
                    company_id=cid,
                    doc_type=doc_type,
                    file_name=f"{key}-{label}.pdf",
                    verification_status=VerificationStatus.VERIFIED,
                    extracted_fields={},
                )
            )

    key = CREDIT_DECIDED
    facility = next(
        r for r in rows if isinstance(r, Facility) and r.id == sid("facility", key, "second")
    )
    deal = next(r for r in rows if isinstance(r, Deal) and r.id == sid("deal", key))
    users = {r.email: r for r in rows if isinstance(r, User)}
    decided = datetime.combine(facility.start_date - timedelta(days=7), time(11, 0), tzinfo=UTC)
    assert facility.maturity_date is not None
    tenor = max(1, round((facility.maturity_date - facility.start_date).days / 30.4375))
    decision_id = sid("decision", key)
    rows.append(
        CreditDecision(
            id=decision_id,
            deal_id=deal.id,
            outcome=CreditOutcome.APPROVED_WITH_CONDITIONS,
            approved_amount=facility.sanctioned_limit,
            tenor_months=tenor,
            rate_pct=facility.rate_pct,
            covenants=list(facility.covenants),
            # The deal and the facility were drawn independently (pre-batch rows that stay as
            # they are), so the decision says why the limit is above the amount asked for.
            note=(
                f"Approved on the credit memo. The {deal.requested_amount:,.2f} requested was "
                f"raised to {facility.sanctioned_limit:,.2f} at credit committee to cover the "
                "seasonal stock build; seasonal cash flow is covered by the limit."
            ),
            decided_by_id=users["credit@demo.local"].id,
            decided_at=decided,
            facility_id=facility.id,
        )
    )
    rows.append(
        DecisionCondition(
            id=sid("condition", key, 0),
            decision_id=decision_id,
            position=0,
            text="Signed board resolution approving the facility",
            status=ConditionStatus.MET,
            met_by_id=users["rm@demo.local"].id,
            met_at=decided + timedelta(days=3),
            met_note="Board resolution received and filed.",
        )
    )


VALUER = "Example Valuation Services (fictional)"
COLLATERAL_STALE = "falcon-steel"  # real estate valued 20 months ago: VALUATION_STALE MEDIUM
COLLATERAL_THIN = "azure-pack"  # security below full cover
COLLATERAL_GUARANTEED = "gulf-spice"  # a personal guarantee and an assignment of receivables


def plant_collateral(rows: list[Base], today: date) -> None:
    """Banking depth, step D: one to three items of security per company, from each company's
    own generator (`<key>:collateral`). Real estate is valued within the last year and secures
    the second facility, so coverage sits above 100% and nothing alerts, except three plants:
    Falcon Steel's property was valued 20 months ago (VALUATION_STALE, MEDIUM), Azure Pack's
    security covers less than its limits, and Gulf Spice holds a personal guarantee and an
    assignment of receivables. Applied after the other rows are built."""
    companies = {r.id: r for r in rows if isinstance(r, Company)}
    owners = {r.id: r for r in rows if isinstance(r, BeneficialOwner)}
    facilities: dict[uuid.UUID, list[Facility]] = {}
    for r in rows:
        if isinstance(r, Facility):
            facilities.setdefault(r.company_id, []).append(r)
    for idx, c in enumerate(COMPANIES):
        rng = random.Random(f"{c.key}:collateral")
        company = companies[sid("company", c.key)]
        exposure = sum((f.sanctioned_limit for f in facilities[company.id]), Decimal(0))
        second = sid("facility", c.key, "second")
        owner = owners[sid("owner", c.key, 0)]

        def item(
            n: int,
            kind: CollateralType,
            description: str,
            value: Decimal,
            *,
            facility_id: uuid.UUID | None = None,
            valued: date | None = None,
            charge: bool = False,
            guarantor: str | None = None,
            company: Company = company,
            key: str = c.key,
        ) -> Collateral:
            return Collateral(
                id=sid("collateral", key, n),
                company_id=company.id,
                facility_id=facility_id,
                collateral_type=kind,
                description=description,
                market_value=money(value),
                currency=company.currency,
                valuation_date=valued,
                valuer=VALUER if valued else None,
                charge_registered=charge,
                guarantor_name=guarantor,
                status=CollateralStatus.ACTIVE,
            )

        if c.key == COLLATERAL_GUARANTEED:
            rows.append(
                item(
                    0,
                    CollateralType.ASSIGNMENT_OF_RECEIVABLES,
                    "Assignment of trade receivables from wholesale buyers",
                    exposure * Decimal(str(rng.uniform(2.3, 2.6))),
                    valued=today - timedelta(days=rng.randint(30, 150)),
                    charge=True,
                )
            )
            rows.append(
                item(
                    1,
                    CollateralType.PERSONAL_GUARANTEE,
                    "Personal guarantee of the majority owner",
                    exposure,
                    guarantor=owner.full_name,
                )
            )
            continue
        cover = (
            Decimal(str(rng.uniform(0.8, 0.95)))
            if c.key == COLLATERAL_THIN
            else Decimal(str(rng.uniform(1.6, 2.2)))
        )
        valued = (
            fm.add_months(today, -20)
            if c.key == COLLATERAL_STALE
            else today - timedelta(days=rng.randint(30, 330))
        )
        rows.append(
            item(
                0,
                CollateralType.REAL_ESTATE,
                f"Mortgage over the {c.trading_name} business premises",
                exposure * cover,
                facility_id=second,
                valued=valued,
                charge=True,
            )
        )
        extras = rng.randint(0, 2)
        if extras >= 1:
            kind = [
                CollateralType.CASH_MARGIN,
                CollateralType.POST_DATED_CHEQUES,
                CollateralType.CORPORATE_GUARANTEE,
            ][idx % 3]
            share = {
                CollateralType.CASH_MARGIN: Decimal(str(rng.uniform(0.05, 0.15))),
                CollateralType.POST_DATED_CHEQUES: Decimal(str(rng.uniform(0.2, 0.4))),
                CollateralType.CORPORATE_GUARANTEE: Decimal(str(rng.uniform(0.3, 0.5))),
            }[kind]
            rows.append(
                item(
                    1,
                    kind,
                    {
                        CollateralType.CASH_MARGIN: "Cash margin held on deposit",
                        CollateralType.POST_DATED_CHEQUES: "Post-dated cheques for instalments",
                        CollateralType.CORPORATE_GUARANTEE: "Guarantee from the parent company",
                    }[kind],
                    exposure * share,
                    charge=kind == CollateralType.CASH_MARGIN,
                    guarantor=(
                        f"{c.trading_name} Holding"
                        if kind == CollateralType.CORPORATE_GUARANTEE
                        else None
                    ),
                )
            )
        if extras == 2:
            rows.append(
                item(
                    2,
                    CollateralType.PERSONAL_GUARANTEE,
                    "Personal guarantee of the largest owner",
                    exposure,
                    guarantor=owner.full_name,
                )
            )


def plant_covenant_frequency(rows: list[Base]) -> None:
    """Banking depth, step E: every covenant is tested quarterly. Runs before `plant_credit`, so
    Nakheel's decision copies the frequency too."""
    for r in rows:
        if isinstance(r, Facility) and r.covenants:
            r.covenants = [{**c, "frequency": "QUARTERLY"} for c in r.covenants]


COVENANT_BREACH_PLANT = "pearl-bay"  # term loan DSCR covenant breaches its latest quarterly test
COVENANT_BREACH_EBITDA = Decimal("0.45")  # share of the seeded EBITDA Pearl Bay keeps


def plant_covenant_tests(rows: list[Base], today: date) -> None:
    """Banking depth, step E. Pearl Bay's EBITDA on its six monthly snapshots is cut to 45% of the
    seeded figure, so the DSCR covenant on its term loan breaches its latest quarterly test
    (COVENANT_BREACH, HIGH; it joins Pearl Bay's existing review). Then every covenant's tests due
    by today are recorded with `covenants.due_tests`: with six months of figures, the latest
    quarter-end or two are testable and earlier ones wait for accounts. Applied last; draws no
    random numbers."""
    from app.services import covenants  # local: keeps the seed's import light

    pearl = sid("company", COVENANT_BREACH_PLANT)
    snapshots: dict[uuid.UUID, list[FinancialSnapshot]] = {}
    for r in rows:
        if isinstance(r, FinancialSnapshot):
            if r.company_id == pearl:
                r.ebitda = money(r.ebitda * COVENANT_BREACH_EBITDA)
                r.net_profit = money((r.ebitda - r.interest_expense) * Decimal("0.85"))
            snapshots.setdefault(r.company_id, []).append(r)
    facilities = [r for r in rows if isinstance(r, Facility) and r.covenants]
    for f in facilities:
        for test in covenants.due_tests(f, snapshots.get(f.company_id, []), [], today):
            tested = min(test.test_date + timedelta(days=1), today)
            rows.append(covenants.row(test, datetime.combine(tested, time(6, 0), tzinfo=UTC)))


WATCHLIST_PLANT = "nakheel-dates"  # on WATCH, nothing open: the removal demo
WATCHLIST_PLAN = "Monthly call; obtain management accounts; review stock levels after the season"
# A fixed id, not `watchlist.review_task_id` (which folds in the review date, so a re-seed on a
# later day would add a second task): a re-seed moves this one's due date with the review date.
WATCHLIST_REVIEW_TASK = sid("task", WATCHLIST_PLANT, "watch-review")


def plant_watchlist(rows: list[Base], today: date) -> None:
    """Banking depth, step F. Nakheel Dates has been on WATCH for 120 days, with an action plan and
    a review due in 10 days, and nothing open that would keep it there, so it can be proposed off
    the list. Every other account is STANDARD (the column default). Like an entry the app places,
    it has the RM's open review task due on the review date (`WATCHLIST_REVIEW_TASK`; `seed`
    closes any other open one, so a re-seed leaves exactly one). Draws no random numbers."""
    company = next(
        r for r in rows if isinstance(r, Company) and r.id == sid("company", WATCHLIST_PLANT)
    )
    review_date = today + timedelta(days=10)
    company.watch_status = WatchStatus.WATCH
    company.watch_since = today - timedelta(days=120)
    company.watch_review_date = review_date
    company.watch_plan = WATCHLIST_PLAN
    rows.append(
        Task(
            id=WATCHLIST_REVIEW_TASK,
            company_id=company.id,
            assignee_id=company.rm_id,
            title=watchlist.review_task_title(company, WatchStatus.WATCH),
            due_date=review_date,
            status=TaskStatus.OPEN,
            source=TaskSource.AGENT,
        )
    )


RENEWAL_PLANT = "falcon-steel"  # its second facility matures in 45 days
RENEWAL_MATURITY_DAYS = 45
REVIEW_DUE_PLANT = "dunes-logistics"  # annual credit review in 20 days
REVIEW_DUE_DAYS = 20
REVIEW_OVERDUE_PLANT = "pearl-bay"  # annual credit review overdue by 10 days
REVIEW_OVERDUE_DAYS = 10


def plant_renewals(rows: list[Base], today: date) -> None:
    """Banking depth, step G. Falcon Steel's second facility matures in 45 days (inside the 90-day
    renewal window), Dunes Freight's annual credit review falls in 20 days and Pearl Bay's is 10
    days overdue (both inside the 60-day review window). No other seeded item is due. Draws no
    random numbers."""
    facility = next(
        r
        for r in rows
        if isinstance(r, Facility) and r.id == sid("facility", RENEWAL_PLANT, "second")
    )
    facility.maturity_date = today + timedelta(days=RENEWAL_MATURITY_DAYS)
    companies = {r.id: r for r in rows if isinstance(r, Company)}
    companies[sid("company", REVIEW_DUE_PLANT)].next_credit_review = today + timedelta(
        days=REVIEW_DUE_DAYS
    )
    companies[sid("company", REVIEW_OVERDUE_PLANT)].next_credit_review = today - timedelta(
        days=REVIEW_OVERDUE_DAYS
    )


async def adopt_screening_ids(session: AsyncSession, rows: list[Base]) -> None:
    """A screening result is unique per (owner, list, entry), but merge matches rows only by
    primary key. If the owner was screened in the app before this seed's result existed (a
    database seeded earlier and then upgraded), the app stored the same match under a random id;
    the seeded row takes that id so the merge rewrites it instead of inserting a duplicate."""
    for row in rows:
        if not isinstance(row, ScreeningResult):
            continue
        existing = await session.scalar(
            select(ScreeningResult.id).where(
                ScreeningResult.owner_id == row.owner_id,
                ScreeningResult.list_type == row.list_type,
                ScreeningResult.entry_id == row.entry_id,
            )
        )
        if existing is not None:
            row.id = existing


async def seed(session: AsyncSession, today: date | None = None) -> int:
    rows = build(today or datetime.now(UTC).date(), hash_password(get_settings().seed_password))
    # The seeded watchlist entry gets its review date and open review task afresh: any other open
    # review task on the account (an earlier seed's, or one a review recorded in the app opened)
    # is closed first, so the RM has exactly one, due on the new date. The merge below reopens the
    # seeded one.
    await watchlist.close_review_tasks(session, sid("company", WATCHLIST_PLANT))
    await adopt_screening_ids(session, rows)
    for row in rows:
        await session.merge(row)
    await session.commit()
    return len(rows)


async def main(if_empty: bool = False) -> None:
    async with get_sessionmaker()() as session:
        if if_empty and await session.scalar(select(func.count()).select_from(User)):
            print("Users already exist; not seeding (--if-empty).")
        else:
            n = await seed(session)
            print(f"Seeded {n} rows (idempotent).")
    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main(if_empty="--if-empty" in sys.argv[1:]))
