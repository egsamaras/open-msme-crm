from enum import StrEnum


class Role(StrEnum):
    RM = "RM"
    CREDIT_OFFICER = "CREDIT_OFFICER"
    COMPLIANCE = "COMPLIANCE"
    ADMIN = "ADMIN"


class MsmeTier(StrEnum):
    MICRO = "MICRO"
    SMALL = "SMALL"
    MEDIUM = "MEDIUM"


class KybStatus(StrEnum):
    VERIFIED = "VERIFIED"
    PENDING_RENEWAL = "PENDING_RENEWAL"
    FLAGGED = "FLAGGED"


class WatchStatus(StrEnum):
    """An account's credit watch classification (SPEC 3). Changed only by an approved
    PLACE_ON_WATCHLIST or REMOVE_FROM_WATCHLIST (four-eyes, a credit officer)."""

    STANDARD = "STANDARD"
    WATCH = "WATCH"
    REMEDIAL = "REMEDIAL"


class ScreeningStatus(StrEnum):
    CLEAR = "CLEAR"
    HIT = "HIT"
    PENDING = "PENDING"


class ScreeningList(StrEnum):
    SANCTIONS = "SANCTIONS"
    PEP = "PEP"


class ScreeningResultStatus(StrEnum):
    POSSIBLE_MATCH = "POSSIBLE_MATCH"
    CONFIRMED_HIT = "CONFIRMED_HIT"
    FALSE_POSITIVE = "FALSE_POSITIVE"


class Product(StrEnum):
    WORKING_CAPITAL = "WORKING_CAPITAL"
    TERM_LOAN = "TERM_LOAN"
    TRADE_FINANCE_LC = "TRADE_FINANCE_LC"
    LETTER_OF_GUARANTEE = "LETTER_OF_GUARANTEE"
    POS_MERCHANT = "POS_MERCHANT"
    FX_LINE = "FX_LINE"
    CASH_MANAGEMENT = "CASH_MANAGEMENT"
    MURABAHA = "MURABAHA"
    IJARA = "IJARA"


ISLAMIC_PRODUCTS = frozenset({Product.MURABAHA, Product.IJARA})

PRODUCT_LABEL: dict[Product, str] = {
    Product.WORKING_CAPITAL: "working capital",
    Product.TERM_LOAN: "term loan",
    Product.TRADE_FINANCE_LC: "trade finance (LC)",
    Product.LETTER_OF_GUARANTEE: "letter of guarantee",
    Product.POS_MERCHANT: "POS merchant",
    Product.FX_LINE: "FX line",
    Product.CASH_MANAGEMENT: "cash management",
    Product.MURABAHA: "Murabaha",
    Product.IJARA: "Ijara",
}


class PeriodType(StrEnum):
    MONTHLY = "MONTHLY"
    ANNUAL = "ANNUAL"


class DealStage(StrEnum):
    LEAD = "LEAD"
    QUALIFICATION = "QUALIFICATION"
    DOC_COLLECTION = "DOC_COLLECTION"
    CREDIT_UNDERWRITING = "CREDIT_UNDERWRITING"
    APPROVAL = "APPROVAL"
    DISBURSED = "DISBURSED"
    LOST = "LOST"


class CreditOutcome(StrEnum):
    """What the credit officer decided on a deal in APPROVAL (a person's decision, SPEC 9)."""

    APPROVED = "APPROVED"
    APPROVED_WITH_CONDITIONS = "APPROVED_WITH_CONDITIONS"
    DECLINED = "DECLINED"


class ConditionStatus(StrEnum):
    OPEN = "OPEN"
    MET = "MET"


class CovenantFrequency(StrEnum):
    QUARTERLY = "QUARTERLY"
    ANNUAL = "ANNUAL"


class CovenantTestStatus(StrEnum):
    """One covenant tested for one period (`app/services/covenants.py`)."""

    PASSED = "PASSED"
    BREACHED = "BREACHED"
    WAIVED = "WAIVED"  # breached, inside an approved waiver's window
    NOT_TESTABLE = "NOT_TESTABLE"  # a month of the period is missing, or the ratio is undefined


class CollateralType(StrEnum):
    REAL_ESTATE = "REAL_ESTATE"
    CASH_MARGIN = "CASH_MARGIN"
    ASSIGNMENT_OF_RECEIVABLES = "ASSIGNMENT_OF_RECEIVABLES"
    PERSONAL_GUARANTEE = "PERSONAL_GUARANTEE"
    CORPORATE_GUARANTEE = "CORPORATE_GUARANTEE"
    POST_DATED_CHEQUES = "POST_DATED_CHEQUES"


class CollateralStatus(StrEnum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"


class DocumentType(StrEnum):
    TRADE_LICENSE = "TRADE_LICENSE"
    CR_CERTIFICATE = "CR_CERTIFICATE"
    FINANCIAL_STATEMENT = "FINANCIAL_STATEMENT"
    BANK_STATEMENT = "BANK_STATEMENT"
    TAX_RETURN = "TAX_RETURN"
    UBO_DECLARATION = "UBO_DECLARATION"


class VerificationStatus(StrEnum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class InteractionType(StrEnum):
    CALL = "CALL"
    MEETING = "MEETING"
    EMAIL = "EMAIL"
    SITE_VISIT = "SITE_VISIT"


class TaskStatus(StrEnum):
    OPEN = "OPEN"
    DONE = "DONE"


class TaskSource(StrEnum):
    MANUAL = "MANUAL"
    AGENT = "AGENT"


class EwsTrigger(StrEnum):
    CASHFLOW_DROP = "CASHFLOW_DROP"
    UTILIZATION_SPIKE = "UTILIZATION_SPIKE"
    DOC_EXPIRY = "DOC_EXPIRY"
    BOUNCED_CHEQUES = "BOUNCED_CHEQUES"
    COVENANT_BREACH = "COVENANT_BREACH"
    VALUATION_STALE = "VALUATION_STALE"


class Severity(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class EwsStatus(StrEnum):
    OPEN = "OPEN"
    INVESTIGATING = "INVESTIGATING"
    RESOLVED = "RESOLVED"


class AgentRunStatus(StrEnum):
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


class ActionType(StrEnum):
    SEND_EMAIL = "SEND_EMAIL"
    CREATE_TASK = "CREATE_TASK"
    ESCALATE_EWS = "ESCALATE_EWS"
    SUBMIT_CAM = "SUBMIT_CAM"
    FLAG_KYB = "FLAG_KYB"
    UPDATE_KYB_RECORD = "UPDATE_KYB_RECORD"
    CLEAR_KYB_FLAG = "CLEAR_KYB_FLAG"
    RESOLVE_SCREENING_HIT = "RESOLVE_SCREENING_HIT"
    REQUEST_COVENANT_WAIVER = "REQUEST_COVENANT_WAIVER"
    PLACE_ON_WATCHLIST = "PLACE_ON_WATCHLIST"
    REMOVE_FROM_WATCHLIST = "REMOVE_FROM_WATCHLIST"


# Actions that need a second person with a specific role (SPEC 4.1, rule 2).
FOUR_EYES_ROLES: dict[ActionType, frozenset[Role]] = {
    ActionType.SUBMIT_CAM: frozenset({Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.ESCALATE_EWS: frozenset({Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.FLAG_KYB: frozenset({Role.COMPLIANCE, Role.ADMIN}),
    ActionType.UPDATE_KYB_RECORD: frozenset({Role.COMPLIANCE, Role.ADMIN}),
    ActionType.CLEAR_KYB_FLAG: frozenset({Role.COMPLIANCE, Role.ADMIN}),
    ActionType.RESOLVE_SCREENING_HIT: frozenset({Role.COMPLIANCE, Role.ADMIN}),
    ActionType.REQUEST_COVENANT_WAIVER: frozenset({Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.PLACE_ON_WATCHLIST: frozenset({Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.REMOVE_FROM_WATCHLIST: frozenset({Role.CREDIT_OFFICER, Role.ADMIN}),
}

# Actions a person asks for (they start the `proposal` graph and are its initiator), and who may
# ask. An RM may ask only on an account they hold (SPEC 4.1, rule 1).
PROPOSER_ROLES: dict[ActionType, frozenset[Role]] = {
    ActionType.CLEAR_KYB_FLAG: frozenset({Role.RM, Role.COMPLIANCE, Role.ADMIN}),
    ActionType.RESOLVE_SCREENING_HIT: frozenset({Role.COMPLIANCE, Role.ADMIN}),
    ActionType.REQUEST_COVENANT_WAIVER: frozenset({Role.RM, Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.PLACE_ON_WATCHLIST: frozenset({Role.RM, Role.CREDIT_OFFICER, Role.ADMIN}),
    ActionType.REMOVE_FROM_WATCHLIST: frozenset({Role.RM, Role.CREDIT_OFFICER, Role.ADMIN}),
    # A renewal or annual-review preparation task (agents propose other tasks too).
    ActionType.CREATE_TASK: frozenset({Role.RM, Role.CREDIT_OFFICER, Role.ADMIN}),
}

# Actions agents propose as well as people: their approval rates still say something about the
# agents, so governance does not label them "asked for by a person". The portfolio scan proposes
# PLACE_ON_WATCHLIST on its own rule (`services.watchlist`), the renewals job and other graphs
# CREATE_TASK.
AGENT_ALSO_PROPOSES: frozenset[ActionType] = frozenset(
    {ActionType.CREATE_TASK, ActionType.PLACE_ON_WATCHLIST}
)


class ApprovalStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    EDITED_AND_APPROVED = "EDITED_AND_APPROVED"
    REJECTED = "REJECTED"


class OutboxStatus(StrEnum):
    SIMULATED = "SIMULATED"
