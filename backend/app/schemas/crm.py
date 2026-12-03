import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.models.enums import (
    ActionType,
    AgentRunStatus,
    CollateralStatus,
    CollateralType,
    ConditionStatus,
    CovenantFrequency,
    CovenantTestStatus,
    CreditOutcome,
    DealStage,
    DocumentType,
    EwsStatus,
    EwsTrigger,
    InteractionType,
    KybStatus,
    MsmeTier,
    Product,
    ScreeningList,
    ScreeningResultStatus,
    ScreeningStatus,
    Severity,
    TaskSource,
    TaskStatus,
    VerificationStatus,
    WatchStatus,
)
from app.schemas.common import OrmModel
from app.services.financial_math import Metric, Operator

# ---- Accounts ----


class OwnerOut(OrmModel):
    id: uuid.UUID
    full_name: str
    nationality: str | None
    ownership_pct: Decimal
    is_ubo: bool
    pep_status: ScreeningStatus
    sanctions_status: ScreeningStatus


class ContactOut(OrmModel):
    id: uuid.UUID
    full_name: str
    title: str | None
    email: str | None
    phone: str | None
    is_primary: bool


class OpenProposalOut(BaseModel):
    action: ActionType
    subject_key: str
    run_id: uuid.UUID
    approval_id: uuid.UUID | None = Field(description="Null while the rationale is drafted")


class ReviewDueOut(BaseModel):
    """A facility maturing within RENEWAL_WINDOW_DAYS or an annual credit review within
    CREDIT_REVIEW_WINDOW_DAYS (overdue included). Nothing renews by itself: people ask for a task,
    open a renewal deal or record the review."""

    kind: Literal["MATURITY", "ANNUAL_REVIEW"]
    company_id: uuid.UUID
    company_name: str
    currency: str
    facility_id: uuid.UUID | None = None
    product: Product | None = None
    sanctioned_limit: Decimal | None = None
    due_date: date = Field(description="Maturity date, or the next credit review")
    days_left: int = Field(description="Negative when overdue")
    subject_key: str
    proposal_state: Literal["NOT_PROPOSED", "WAITING", "PROPOSED"] = Field(
        description="Whether a preparation task was asked for (once per item)"
    )
    proposed_on: date | None = None
    approval_id: uuid.UUID | None = Field(
        default=None, description="The task approval waiting for a decision, once drafted"
    )
    open_renewal_deal_id: uuid.UUID | None = None
    can_propose_task: bool
    can_start_renewal_deal: bool
    can_record_review: bool


class CreditReviewIn(BaseModel):
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="What the review covered, in your words")


class WatchlistReviewIn(BaseModel):
    review_date: date = Field(
        description="Next review of the entry; after today, at most a year ahead"
    )
    action_plan: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=2000)]
        | None
    ) = Field(default=None, description="The plan going forward; leave out to keep the current one")
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="What the review found, in your words")


class AccountDetail(OrmModel):
    id: uuid.UUID
    legal_name: str
    trading_name: str | None
    cr_number: str
    country: str
    industry: str
    tier: MsmeTier
    annual_turnover: Decimal
    currency: str
    risk_rating: int
    kyb_status: KybStatus
    kyb_next_review: date | None
    rm_id: uuid.UUID | None
    rm_name: str | None
    ubo_threshold_pct: Decimal
    owners: list[OwnerOut]
    contacts: list[ContactOut]
    kyb_clear_target: KybStatus | None = Field(
        default=None,
        description="Where clearing the KYB flag would take the account now; null unless FLAGGED",
    )
    open_proposals: list[OpenProposalOut] = Field(
        default_factory=list,
        description="Changes people asked for on this account that are still being drafted or "
        "waiting for approval",
    )
    watch_status: WatchStatus = WatchStatus.STANDARD
    watch_since: date | None = None
    watch_review_date: date | None = None
    watch_plan: str | None = None
    watch_exit_blockers: list[str] = Field(
        default_factory=list,
        description="Why the account can't come off the watchlist now; empty when it can or when "
        "it is not on the list",
    )
    next_credit_review: date | None = None
    reviews_due: list[ReviewDueOut] = Field(
        default_factory=list, description="Facility renewals and the annual review due soon"
    )


class ScreeningResultOut(BaseModel):
    """A possible match of an owner against the fictional test list, and how it was resolved.
    Compliance, credit and admin only."""

    id: uuid.UUID
    company_id: uuid.UUID
    owner_id: uuid.UUID
    owner_name: str
    ownership_pct: Decimal
    list_type: ScreeningList
    entry_id: str
    entry_name: str
    score: Decimal = Field(description="0 to 100, from deterministic name matching")
    matched_fields: dict[str, object]
    status: ScreeningResultStatus
    screened_at: datetime
    resolved_by_name: str | None
    resolved_at: datetime | None
    approval_item_id: uuid.UUID | None
    open_proposal: OpenProposalOut | None = Field(
        default=None, description="A decision asked for on this match, still drafted or waiting"
    )


class ScreeningOverview(BaseModel):
    list_label: str = Field(description="The list owners are screened against (fictional)")
    match_score: Decimal = Field(description="SCREENING_MATCH_SCORE: a possible match from here")
    owners: list[OwnerOut]
    results: list[ScreeningResultOut]


class UtilizationPoint(BaseModel):
    as_of: date
    utilized_amount: Decimal
    utilization_pct: Decimal | None


class CovenantResult(BaseModel):
    metric: str
    operator: str
    threshold: Decimal
    actual: Decimal | None
    passes: bool | None
    tested_on: date | None


class CovenantTestOut(BaseModel):
    id: uuid.UUID
    test_date: date
    value: Decimal | None = Field(description="The ratio over the period; null if not testable")
    status: CovenantTestStatus
    waiver_id: uuid.UUID | None
    in_force: bool = Field(
        default=True,
        description="False for a test from terms the facility no longer carries (renewed since): "
        "history only, no waiver can be asked for it",
    )
    latest: bool = Field(
        default=False,
        description="The covenant's latest testable test (not NOT_TESTABLE). A waiver can be asked "
        "only for this one: it runs from the test's date, so one on an older breach would also "
        "waive the later ones",
    )


class CovenantWaiverOut(BaseModel):
    id: uuid.UUID
    valid_from: date
    valid_until: date
    approved_by_name: str | None
    approval_item_id: uuid.UUID | None
    note: str


class CovenantScheduleItem(BaseModel):
    covenant_key: str = Field(description="e.g. DSCR>=1.25")
    metric: str
    operator: str
    threshold: Decimal
    frequency: CovenantFrequency
    next_test_date: date
    tests: list[CovenantTestOut] = Field(description="Recorded tests, newest first")
    active_waiver: CovenantWaiverOut | None = Field(
        description="The waiver in force today (its window has not ended)"
    )
    open_proposal: OpenProposalOut | None = Field(
        description="A waiver request waiting for approval, if any"
    )


class CovenantScheduleOut(BaseModel):
    facility_id: uuid.UUID
    company_id: uuid.UUID
    product: Product
    covenants: list[CovenantScheduleItem]
    can_request_waiver: bool = Field(description="Whether the viewer may ask for a waiver")
    waiver_max_until: date = Field(description="The latest end date a waiver may have today")


class FacilityOut(BaseModel):
    id: uuid.UUID
    product: Product
    is_islamic: bool
    sanctioned_limit: Decimal
    utilized_amount: Decimal
    utilization_pct: Decimal | None
    days_above_alert_threshold: int
    alert_threshold_pct: Decimal
    rate_pct: Decimal
    start_date: date
    maturity_date: date | None
    covenants: list[CovenantResult]
    history: list[UtilizationPoint]


# ---- Collateral (security register) ----

GUARANTEES = frozenset({CollateralType.PERSONAL_GUARANTEE, CollateralType.CORPORATE_GUARANTEE})


class CollateralIn(BaseModel):
    """A new item of security. Its currency is the company's (no FX); a guarantee names its
    guarantor."""

    collateral_type: CollateralType
    facility_id: uuid.UUID | None = Field(
        default=None, description="The facility it secures; none for the whole account"
    )
    description: str = Field(min_length=3, max_length=255)
    market_value: Decimal = Field(ge=0, max_digits=18, decimal_places=2)
    currency: str | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Must be the company's currency; left out, it is taken as that",
    )
    valuation_date: date | None = None
    valuer: str | None = Field(default=None, max_length=255)
    charge_registered: bool = False
    guarantor_name: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _guarantor(self) -> "CollateralIn":
        self.description = self.description.strip()
        self.guarantor_name = (self.guarantor_name or "").strip() or None
        if self.collateral_type in GUARANTEES and self.guarantor_name is None:
            raise ValueError("A guarantee needs the guarantor's name")
        return self


class CollateralPatch(BaseModel):
    """Revalue an item, record its charge, or release it. A new market value for real estate or
    receivables comes with its valuation date. A released item can't be changed."""

    description: str | None = Field(default=None, min_length=3, max_length=255)
    market_value: Decimal | None = Field(default=None, ge=0, max_digits=18, decimal_places=2)
    valuation_date: date | None = None
    valuer: str | None = Field(default=None, max_length=255)
    charge_registered: bool | None = None
    status: CollateralStatus | None = None


class CollateralOut(BaseModel):
    id: uuid.UUID
    company_id: uuid.UUID
    facility_id: uuid.UUID | None
    facility_product: Product | None
    collateral_type: CollateralType
    description: str
    market_value: Decimal
    currency: str
    valuation_date: date | None
    valuer: str | None
    charge_registered: bool
    guarantor_name: str | None
    status: CollateralStatus
    haircut_pct: Decimal = Field(description="Illustrative haircut for the type")
    lendable_value: Decimal | None = Field(description="After the haircut; none once released")
    stale: Severity | None = Field(
        description="VALUATION_STALE level: MEDIUM past the limit or undated, HIGH past twice it"
    )


class CollateralOverview(BaseModel):
    """The account's security and the figures `services/collateral.py` computes from it."""

    currency: str
    exposure: Decimal = Field(description="Sum of the account's sanctioned limits")
    coverage_pct: Decimal | None
    tangible_coverage_pct: Decimal | None
    ltv_pct: Decimal | None
    stale_ids: list[uuid.UUID]
    valuation_max_months: int
    haircut_source: str
    can_edit: bool
    items: list[CollateralOut]


class SnapshotOut(BaseModel):
    id: uuid.UUID
    period_end: date
    revenue: Decimal
    ebitda: Decimal
    net_profit: Decimal
    interest_expense: Decimal
    principal_repayment: Decimal
    total_debt: Decimal
    total_equity: Decimal
    current_assets: Decimal
    current_liabilities: Decimal
    avg_bank_balance: Decimal
    bounced_cheques: int
    # Computed by app.services.financial_math, never stored.
    dscr: Decimal | None
    debt_to_equity: Decimal | None
    debt_to_ebitda: Decimal | None
    current_ratio: Decimal | None
    balance_change_pct: Decimal | None = Field(
        description="Change in average bank balance versus the previous month"
    )


class DocumentOut(OrmModel):
    id: uuid.UUID
    deal_id: uuid.UUID | None
    doc_type: DocumentType
    file_name: str
    expiry_date: date | None
    verification_status: VerificationStatus
    created_at: datetime
    has_text: bool = Field(default=False, description="Text on file, so a KYB check can run")
    check_run_id: uuid.UUID | None = Field(default=None, description="Latest KYB check run")
    check_run_status: AgentRunStatus | None = None


class InteractionOut(OrmModel):
    id: uuid.UUID
    interaction_type: InteractionType
    occurred_at: datetime
    summary: str
    notes: str | None
    user_name: str | None


class InteractionIn(BaseModel):
    interaction_type: InteractionType
    occurred_at: datetime
    summary: str = Field(min_length=3, max_length=500)
    notes: str | None = Field(default=None, max_length=5000)


class EwsOut(OrmModel):
    id: uuid.UUID
    trigger: EwsTrigger
    severity: Severity
    status: EwsStatus
    metrics: dict[str, object]
    root_cause_summary: str | None
    resolution_note: str | None
    detected_at: datetime
    resolved_at: datetime | None


class EwsListItem(EwsOut):
    company_id: uuid.UUID
    company_name: str
    company_watch_status: WatchStatus = WatchStatus.STANDARD
    resolved_by_name: str | None


class EwsUpdate(BaseModel):
    status: Literal["INVESTIGATING", "RESOLVED"]
    note: str | None = Field(default=None, max_length=2000)


# ---- Tasks ----


class TaskOut(OrmModel):
    id: uuid.UUID
    company_id: uuid.UUID
    company_name: str
    deal_id: uuid.UUID | None
    assignee_id: uuid.UUID | None
    assignee_name: str | None
    title: str
    due_date: date | None
    status: TaskStatus
    source: TaskSource


class TaskIn(BaseModel):
    company_id: uuid.UUID
    deal_id: uuid.UUID | None = None
    title: str = Field(min_length=3, max_length=255)
    due_date: date | None = None
    assignee_id: uuid.UUID | None = Field(default=None, description="Defaults to you")


class TaskPatch(BaseModel):
    status: TaskStatus


# ---- Deals ----


class DealOut(BaseModel):
    id: uuid.UUID
    company_id: uuid.UUID
    company_name: str
    currency: str
    title: str
    product: Product
    stage: DealStage
    requested_amount: Decimal
    probability_pct: int
    expected_close: date | None
    owner_name: str | None
    has_draft_cam: bool
    renews_facility_id: uuid.UUID | None = Field(
        default=None, description="A renewal deal: booking it updates this facility in place"
    )


ChecklistState = Literal["MISSING", "EXPIRED", "PENDING", "VERIFIED", "REJECTED"]


class NewerUpload(BaseModel):
    """A later upload of a type with a document in force that hasn't replaced it."""

    document_id: uuid.UUID
    state: Literal["PENDING", "REJECTED"]


class ChecklistItem(BaseModel):
    doc_type: DocumentType
    state: ChecklistState
    document_id: uuid.UUID | None
    expiry_date: date | None
    newer_upload: NewerUpload | None = Field(
        description="Trade licence and CR certificate only: the newest pending or rejected "
        "upload added after the document in force",
    )


class CamSectionOut(BaseModel):
    key: str
    title: str
    body: str


class DraftCamOut(BaseModel):
    """The credit memo as approved by a credit officer (stored on the deal)."""

    sections: list[CamSectionOut]
    risk_grade: int
    ratios: dict[str, str | None]
    assumptions: dict[str, str]


class CovenantTerm(BaseModel):
    """A covenant as decided and booked: the metric and operator are the ones financial_math
    tests, so a booked facility flows into the early-warning covenant rule."""

    metric: Metric
    operator: Operator
    threshold: Decimal = Field(gt=0, max_digits=10, decimal_places=4)
    frequency: CovenantFrequency = CovenantFrequency.QUARTERLY


class DecisionIn(BaseModel):
    """A credit officer's decision on a deal in APPROVAL. Amount, tenor and rate are required
    unless DECLINED; APPROVED_WITH_CONDITIONS needs at least one condition precedent."""

    outcome: CreditOutcome
    approved_amount: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=2)
    tenor_months: int | None = Field(default=None, ge=1, le=360)
    rate_pct: Decimal | None = Field(default=None, ge=0, le=100, max_digits=10, decimal_places=4)
    conditions: list[str] = Field(default_factory=list, max_length=20)
    covenants: list[CovenantTerm] = Field(default_factory=list, max_length=10)
    note: str = Field(min_length=3, max_length=2000)

    @model_validator(mode="after")
    def _terms(self) -> "DecisionIn":
        self.conditions = [c.strip() for c in self.conditions if c.strip()]
        if any(len(c) > 500 for c in self.conditions):
            raise ValueError("A condition is at most 500 characters")
        if self.outcome == CreditOutcome.DECLINED:
            if (
                self.approved_amount is not None
                or self.tenor_months is not None
                or self.rate_pct is not None
                or self.conditions
                or self.covenants
            ):
                raise ValueError("A declined decision has no terms, conditions or covenants")
            return self
        if self.approved_amount is None or self.tenor_months is None or self.rate_pct is None:
            raise ValueError("An approval needs the approved amount, tenor and rate")
        if self.outcome == CreditOutcome.APPROVED_WITH_CONDITIONS and not self.conditions:
            raise ValueError("Approved with conditions needs at least one condition")
        if self.outcome == CreditOutcome.APPROVED and self.conditions:
            raise ValueError("Conditions go with APPROVED_WITH_CONDITIONS")
        # One covenant per metric, operator and threshold (1.25 and 1.250 are the same): tests,
        # waivers and proposals name a covenant by that key, so two would share their test rows.
        keys = [
            f"{c.metric} {c.operator} {format(c.threshold.normalize(), 'f')}"
            for c in self.covenants
        ]
        if len(set(keys)) != len(keys):
            twice = next(k for k in keys if keys.count(k) > 1)
            raise ValueError(f"A covenant is listed twice ({twice}); keep one of them")
        return self


class ConditionOut(BaseModel):
    id: uuid.UUID
    text: str
    status: ConditionStatus
    met_by_name: str | None
    met_at: datetime | None
    met_note: str | None


class CreditDecisionOut(BaseModel):
    id: uuid.UUID
    outcome: CreditOutcome
    approved_amount: Decimal | None
    tenor_months: int | None
    rate_pct: Decimal | None
    covenants: list[CovenantTerm]
    note: str
    decided_by_name: str | None
    decided_at: datetime
    facility_id: uuid.UUID | None = Field(
        description="The facility booked from it; null until booked"
    )
    conditions: list[ConditionOut]


class ConditionMetIn(BaseModel):
    note: str = Field(min_length=3, max_length=1000, description="How the condition was met")


class BookIn(BaseModel):
    initial_drawdown: Decimal = Field(
        default=Decimal("0"),
        ge=0,
        max_digits=18,
        decimal_places=2,
        description="First utilisation on the new facility; at most the approved amount. Must "
        "be 0 for a renewal deal, which keeps the facility's drawn amount",
    )
    drop_covenants: list[str] = Field(
        default_factory=list,
        max_length=20,
        description="Renewal deals only: the keys (`DSCR>=1.25`) of the covenants the renewed "
        "facility carries now that the decision leaves out or keeps on another test frequency "
        "(re-booked from today, so earlier tests, an open breach included, stop counting), "
        "confirming it. A renewal that would remove or re-term a covenant not listed here is "
        "refused (409)",
    )


class DealDetail(DealOut):
    checklist: list[ChecklistItem]
    checklist_complete: bool
    allowed_stages: list[DealStage]
    draft_cam: DraftCamOut | None = None
    credit_officer_name: str | None = None
    cam_run_id: uuid.UUID | None = Field(default=None, description="Latest credit memo run")
    cam_run_status: AgentRunStatus | None = None
    blockers: list[str] = Field(
        default_factory=list,
        description="Why credit can't go forward (the owner screening gate): a credit memo is not "
        "approved while an owner at or above the UBO threshold is pending or a hit; owner names "
        "only for compliance, credit and admin",
    )
    decision: CreditDecisionOut | None = Field(
        default=None, description="The credit officer's decision, once recorded"
    )
    decision_blockers: list[str] = Field(
        default_factory=list,
        description="Why you can't record the credit decision now; empty when you can",
    )
    booking_blockers: list[str] = Field(
        default_factory=list,
        description="Why the approved facility can't be booked yet; empty when it can, or when "
        "there is nothing to book",
    )
    renewed_utilized_amount: Decimal | None = Field(
        default=None,
        description="Renewal deals only: the drawn amount of the facility being renewed. A "
        "renewal keeps it, so an approved amount below it is refused (409)",
    )
    renewed_covenants: list[CovenantTerm] = Field(
        default_factory=list,
        description="Renewal deals only: the covenants the facility being renewed carries now, "
        "to start the decision's covenants from",
    )
    covenants_dropped_on_booking: list[str] = Field(
        default_factory=list,
        description="Renewal deals only, once approved and not booked: the keys of the "
        "facility's covenants the decision leaves out, or keeps on another test frequency. "
        "Booking removes them (or re-books them from today, leaving earlier tests and any open "
        "breach out of force), so it must list them under `drop_covenants`",
    )


class DealIn(BaseModel):
    company_id: uuid.UUID
    title: str = Field(min_length=3, max_length=255)
    product: Product
    requested_amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    expected_close: date | None = None


class DealPatch(BaseModel):
    stage: DealStage | None = None
    probability_pct: int | None = Field(default=None, ge=0, le=100)
    requested_amount: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=2)
    expected_close: date | None = None


# ---------- portfolio view (SPEC 5) ----------

PortfolioDimension = Literal[
    "industry", "country", "product", "structure", "risk_band", "rm", "watch_status"
]


class PortfolioSegment(BaseModel):
    """One value of one dimension. Amounts are sanctioned limits and drawn amounts in the
    portfolio currency, converted with the illustrative FX table."""

    key: str
    label: str
    accounts: int
    facilities: int
    sanctioned: Decimal
    utilised: Decimal
    headroom: Decimal = Field(description="Sanctioned less drawn; negative when overdrawn")
    utilisation_pct: Decimal | None
    share_pct: Decimal | None = Field(description="Share of the sanctioned limits you can see")
    over_limit: bool = Field(
        description="Share above PORTFOLIO_SEGMENT_LIMIT_PCT (industry, country, product only)"
    )


class PortfolioBreakdown(BaseModel):
    dimension: PortfolioDimension
    title: str
    threshold_applies: bool
    segments: list[PortfolioSegment]


class PortfolioObligor(BaseModel):
    company_id: uuid.UUID
    name: str
    country: str
    industry: str
    risk_rating: int
    watch_status: WatchStatus
    rm_name: str | None
    facilities: int
    sanctioned: Decimal
    utilised: Decimal
    headroom: Decimal
    share_pct: Decimal | None
    over_limit: bool = Field(description="Share above PORTFOLIO_OBLIGOR_LIMIT_PCT")


class PortfolioFlag(BaseModel):
    kind: Literal["SEGMENT", "OBLIGOR"]
    dimension: str
    key: str
    label: str
    share_pct: Decimal
    threshold_pct: Decimal
    text: str


class PortfolioTotals(BaseModel):
    accounts: int
    facilities: int
    sanctioned: Decimal
    utilised: Decimal
    headroom: Decimal
    utilisation_pct: Decimal | None
    currencies: list[str] = Field(description="The account currencies that were converted")


class PortfolioOut(BaseModel):
    """Exposure and concentration over the accounts you can see. Descriptive only: the
    thresholds flag a share for attention and block nothing."""

    currency: str
    fx_illustrative: Literal[True] = True
    fx_note: str
    fx_source: str
    segment_limit_pct: Decimal
    obligor_limit_pct: Decimal
    totals: PortfolioTotals
    breakdowns: list[PortfolioBreakdown]
    top_obligors: list[PortfolioObligor]
    top10_share_pct: Decimal | None
    flags: list[PortfolioFlag]
    unconverted_facilities: int = Field(
        description="Facilities left out because their currency is not in the FX table"
    )
