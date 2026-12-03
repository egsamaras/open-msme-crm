import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, IdMixin, Json, Money, Pct, Ratio, TimestampMixin, str_enum
from app.models.enums import (
    CollateralStatus,
    CollateralType,
    ConditionStatus,
    CovenantTestStatus,
    CreditOutcome,
    DealStage,
    DocumentType,
    EwsStatus,
    EwsTrigger,
    InteractionType,
    KybStatus,
    MsmeTier,
    PeriodType,
    Product,
    Role,
    ScreeningList,
    ScreeningResultStatus,
    ScreeningStatus,
    Severity,
    TaskSource,
    TaskStatus,
    VerificationStatus,
    WatchStatus,
)


class User(IdMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(255), unique=True)
    full_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[Role] = mapped_column(str_enum(Role))
    branch: Mapped[str | None] = mapped_column(String(100))
    password_hash: Mapped[str] = mapped_column(String(255))
    is_active: Mapped[bool] = mapped_column(default=True)


class Company(IdMixin, TimestampMixin, Base):
    __tablename__ = "companies"
    __table_args__ = (CheckConstraint("risk_rating BETWEEN 1 AND 10", name="risk_rating_range"),)

    legal_name: Mapped[str] = mapped_column(String(255))
    trading_name: Mapped[str | None] = mapped_column(String(255))
    cr_number: Mapped[str] = mapped_column(String(64), unique=True)
    country: Mapped[str] = mapped_column(String(2))
    industry: Mapped[str] = mapped_column(String(100))
    tier: Mapped[MsmeTier] = mapped_column(str_enum(MsmeTier))
    annual_turnover: Mapped[Money]
    currency: Mapped[str] = mapped_column(String(3))
    risk_rating: Mapped[int]
    kyb_status: Mapped[KybStatus] = mapped_column(str_enum(KybStatus))
    kyb_next_review: Mapped[date | None] = mapped_column(Date)
    # Set when a facility is booked (today + CREDIT_REVIEW_INTERVAL_MONTHS, never later than it
    # was); the renewal and review calendar reads it.
    next_credit_review: Mapped[date | None] = mapped_column(Date)
    # Credit watch (SPEC 3): changed only by an approved PLACE_ON_WATCHLIST or
    # REMOVE_FROM_WATCHLIST; the history is in the audit trail (`company.watch_status`).
    watch_status: Mapped[WatchStatus] = mapped_column(
        str_enum(WatchStatus),
        default=WatchStatus.STANDARD,
        server_default=WatchStatus.STANDARD.value,
    )
    watch_since: Mapped[date | None] = mapped_column(Date)
    watch_review_date: Mapped[date | None] = mapped_column(Date)
    watch_plan: Mapped[str | None] = mapped_column(Text)
    rm_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)

    rm: Mapped[User | None] = relationship(lazy="raise")


class BeneficialOwner(IdMixin, TimestampMixin, Base):
    __tablename__ = "beneficial_owners"
    __table_args__ = (
        CheckConstraint("ownership_pct >= 0 AND ownership_pct <= 100", name="ownership_range"),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    full_name: Mapped[str] = mapped_column(String(200))
    # None when not on record (an owner added by a KYB register update): screening then takes
    # no nationality penalty, rather than one on an assumed country.
    nationality: Mapped[str | None] = mapped_column(String(2))
    ownership_pct: Mapped[Pct]
    pep_status: Mapped[ScreeningStatus] = mapped_column(str_enum(ScreeningStatus, "pep_status"))
    sanctions_status: Mapped[ScreeningStatus] = mapped_column(
        str_enum(ScreeningStatus, "sanctions_status")
    )


class ScreeningResult(IdMixin, TimestampMixin, Base):
    """A possible match of a beneficial owner against an entry on the (fictional) screening list.

    Written by `app/services/screening.py`; a compliance officer resolves it through the
    RESOLVE_SCREENING_HIT approval (four-eyes). One row per owner, list and entry."""

    __tablename__ = "screening_results"
    __table_args__ = (UniqueConstraint("owner_id", "list_type", "entry_id"),)

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("beneficial_owners.id", ondelete="CASCADE"), index=True
    )
    list_type: Mapped[ScreeningList] = mapped_column(str_enum(ScreeningList))
    entry_id: Mapped[str] = mapped_column(String(50))
    entry_name: Mapped[str] = mapped_column(String(255))
    score: Mapped[Pct]
    matched_fields: Mapped[Json] = mapped_column(default=dict)
    status: Mapped[ScreeningResultStatus] = mapped_column(
        str_enum(ScreeningResultStatus), default=ScreeningResultStatus.POSSIBLE_MATCH
    )
    screened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approval_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("approval_items.id", ondelete="SET NULL")
    )


class Contact(IdMixin, TimestampMixin, Base):
    __tablename__ = "contacts"

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    full_name: Mapped[str] = mapped_column(String(200))
    title: Mapped[str | None] = mapped_column(String(100))
    email: Mapped[str | None] = mapped_column(String(255))
    phone: Mapped[str | None] = mapped_column(String(50))
    is_primary: Mapped[bool] = mapped_column(default=False)


class Facility(IdMixin, TimestampMixin, Base):
    __tablename__ = "facilities"
    __table_args__ = (CheckConstraint("sanctioned_limit >= 0", name="limit_non_negative"),)

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    product: Mapped[Product] = mapped_column(str_enum(Product))
    is_islamic: Mapped[bool] = mapped_column(default=False)
    sanctioned_limit: Mapped[Money]
    utilized_amount: Mapped[Money]
    rate_pct: Mapped[Ratio]
    start_date: Mapped[date] = mapped_column(Date)
    maturity_date: Mapped[date | None] = mapped_column(Date)
    covenants: Mapped[Json] = mapped_column(default=list)


class CovenantWaiver(IdMixin, TimestampMixin, Base):
    """An approved waiver of one covenant on one facility (REQUEST_COVENANT_WAIVER, four-eyes).
    It covers that covenant's breached tests dated from `valid_from` to `valid_until`."""

    __tablename__ = "covenant_waivers"
    __table_args__ = (CheckConstraint("valid_until >= valid_from", name="window"),)

    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("facilities.id", ondelete="CASCADE"), index=True
    )
    covenant_key: Mapped[str] = mapped_column(String(64))
    valid_from: Mapped[date] = mapped_column(Date)
    valid_until: Mapped[date] = mapped_column(Date)
    approval_item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("approval_items.id", ondelete="SET NULL"), unique=True
    )
    approved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    note: Mapped[str] = mapped_column(Text)


class CovenantTest(IdMixin, Base):
    """One covenant of one facility tested for one period, recorded by the portfolio scan (and the
    seed). The id is derived from the facility, covenant and test date, so recording is
    idempotent. Values come from `financial_math` over the period's monthly snapshots."""

    __tablename__ = "covenant_tests"
    __table_args__ = (UniqueConstraint("facility_id", "covenant_key", "test_date"),)

    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("facilities.id", ondelete="CASCADE"), index=True
    )
    covenant_key: Mapped[str] = mapped_column(String(64))
    test_date: Mapped[date] = mapped_column(Date)
    metric: Mapped[str] = mapped_column(String(32))
    operator: Mapped[str] = mapped_column(String(2))
    threshold: Mapped[Ratio]
    value: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    status: Mapped[CovenantTestStatus] = mapped_column(str_enum(CovenantTestStatus))
    waiver_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("covenant_waivers.id", ondelete="SET NULL")
    )
    tested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FacilityUtilization(IdMixin, Base):
    __tablename__ = "facility_utilizations"
    __table_args__ = (UniqueConstraint("facility_id", "as_of", name="facility_as_of"),)

    facility_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("facilities.id", ondelete="CASCADE"), index=True
    )
    as_of: Mapped[date] = mapped_column(Date)
    utilized_amount: Mapped[Money]


class FinancialSnapshot(IdMixin, TimestampMixin, Base):
    """Raw inputs only. Ratios are computed by app.services.financial_math (SPEC 3)."""

    __tablename__ = "financial_snapshots"
    __table_args__ = (
        UniqueConstraint("company_id", "period_type", "period_end", name="company_period"),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    period_end: Mapped[date] = mapped_column(Date)
    period_type: Mapped[PeriodType] = mapped_column(str_enum(PeriodType))
    revenue: Mapped[Money]
    ebitda: Mapped[Money]
    net_profit: Mapped[Money]
    interest_expense: Mapped[Money]
    principal_repayment: Mapped[Money]
    total_debt: Mapped[Money]
    total_equity: Mapped[Money]
    current_assets: Mapped[Money]
    current_liabilities: Mapped[Money]
    avg_bank_balance: Mapped[Money]
    bounced_cheques: Mapped[int] = mapped_column(default=0)


# One open renewal deal per facility (`renewals.start_renewal_deal` checks it first; this index
# stops a race).
OPEN_RENEWAL_INDEX = "uq_deals_open_renewal"


class Deal(IdMixin, TimestampMixin, Base):
    __tablename__ = "deals"
    __table_args__ = (
        CheckConstraint("probability_pct BETWEEN 0 AND 100", name="probability_range"),
        Index(
            OPEN_RENEWAL_INDEX,
            "renews_facility_id",
            unique=True,
            postgresql_where=text(
                "renews_facility_id IS NOT NULL AND stage NOT IN ('DISBURSED', 'LOST')"
            ),
        ),
    )

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    title: Mapped[str] = mapped_column(String(255))
    product: Mapped[Product] = mapped_column(str_enum(Product))
    stage: Mapped[DealStage] = mapped_column(str_enum(DealStage), index=True)
    requested_amount: Mapped[Money]
    probability_pct: Mapped[int]
    expected_close: Mapped[date | None] = mapped_column(Date)
    owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    credit_officer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    draft_cam: Mapped[Json | None]
    # A renewal deal: booking it updates this facility in place instead of adding one.
    renews_facility_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("facilities.id", ondelete="SET NULL")
    )


class CreditDecision(IdMixin, TimestampMixin, Base):
    """A credit officer's decision on a deal in APPROVAL. A person's form action, audited as
    `deal.decision`; never proposed by an agent (SPEC 9). One per deal."""

    __tablename__ = "credit_decisions"
    __table_args__ = (
        CheckConstraint(
            "outcome = 'DECLINED' OR (approved_amount IS NOT NULL AND tenor_months IS NOT NULL "
            "AND rate_pct IS NOT NULL)",
            name="terms",
        ),
        CheckConstraint("approved_amount IS NULL OR approved_amount > 0", name="amount_positive"),
        CheckConstraint("tenor_months IS NULL OR tenor_months >= 1", name="tenor_positive"),
    )

    deal_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("deals.id", ondelete="CASCADE"), unique=True
    )
    outcome: Mapped[CreditOutcome] = mapped_column(str_enum(CreditOutcome))
    approved_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    tenor_months: Mapped[int | None]
    rate_pct: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    # [{metric, operator, threshold, frequency}], checked against financial_math's types.
    covenants: Mapped[Json] = mapped_column(default=list)
    note: Mapped[str] = mapped_column(Text)
    decided_by_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # The facility booked from this decision; null until booked.
    facility_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("facilities.id", ondelete="SET NULL")
    )


class DecisionCondition(IdMixin, TimestampMixin, Base):
    """A condition precedent on an approved decision. Every one must be MET before booking."""

    __tablename__ = "decision_conditions"

    decision_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("credit_decisions.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int] = mapped_column(default=0)
    text: Mapped[str] = mapped_column(String(500))
    status: Mapped[ConditionStatus] = mapped_column(
        str_enum(ConditionStatus), default=ConditionStatus.OPEN
    )
    met_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    met_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    met_note: Mapped[str | None] = mapped_column(Text)


class Collateral(IdMixin, TimestampMixin, Base):
    """Security held against an account's exposure, optionally tied to one facility.

    Values are in the company's currency (no FX). Coverage and LTV come from
    `app/services/collateral.py` and `financial_math`; a released item no longer counts."""

    __tablename__ = "collaterals"
    __table_args__ = (CheckConstraint("market_value >= 0", name="value_non_negative"),)

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    facility_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("facilities.id", ondelete="SET NULL"), index=True
    )
    collateral_type: Mapped[CollateralType] = mapped_column(str_enum(CollateralType))
    description: Mapped[str] = mapped_column(String(255))
    market_value: Mapped[Money]
    currency: Mapped[str] = mapped_column(String(3))
    valuation_date: Mapped[date | None] = mapped_column(Date)
    valuer: Mapped[str | None] = mapped_column(String(255))
    charge_registered: Mapped[bool] = mapped_column(default=False)
    guarantor_name: Mapped[str | None] = mapped_column(String(255))
    status: Mapped[CollateralStatus] = mapped_column(
        str_enum(CollateralStatus), default=CollateralStatus.ACTIVE
    )


class Document(IdMixin, TimestampMixin, Base):
    __tablename__ = "documents"

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    deal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("deals.id", ondelete="SET NULL"))
    doc_type: Mapped[DocumentType] = mapped_column(str_enum(DocumentType))
    file_name: Mapped[str] = mapped_column(String(255))
    content_text: Mapped[str | None] = mapped_column(Text)
    expiry_date: Mapped[date | None] = mapped_column(Date)
    verification_status: Mapped[VerificationStatus] = mapped_column(
        str_enum(VerificationStatus), default=VerificationStatus.PENDING
    )
    extracted_fields: Mapped[Json] = mapped_column(default=dict)


class Interaction(IdMixin, TimestampMixin, Base):
    __tablename__ = "interactions"

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    interaction_type: Mapped[InteractionType] = mapped_column(str_enum(InteractionType))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    summary: Mapped[str] = mapped_column(String(500))
    notes: Mapped[str | None] = mapped_column(Text)


class Task(IdMixin, TimestampMixin, Base):
    __tablename__ = "tasks"

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    deal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("deals.id", ondelete="SET NULL"))
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(255))
    due_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[TaskStatus] = mapped_column(str_enum(TaskStatus), default=TaskStatus.OPEN)
    source: Mapped[TaskSource] = mapped_column(str_enum(TaskSource), default=TaskSource.MANUAL)


class EarlyWarningSignal(IdMixin, TimestampMixin, Base):
    __tablename__ = "early_warning_signals"
    __table_args__ = (Index("ix_ews_status_severity", "status", "severity"),)

    company_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("companies.id", ondelete="CASCADE"), index=True
    )
    trigger: Mapped[EwsTrigger] = mapped_column(str_enum(EwsTrigger))
    severity: Mapped[Severity] = mapped_column(str_enum(Severity))
    status: Mapped[EwsStatus] = mapped_column(str_enum(EwsStatus), default=EwsStatus.OPEN)
    metrics: Mapped[Json] = mapped_column(default=dict)
    root_cause_summary: Mapped[str | None] = mapped_column(Text)
    resolution_note: Mapped[str | None] = mapped_column(Text)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
