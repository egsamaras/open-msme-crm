import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import KybStatus, MsmeTier, Role, WatchStatus


class OrmModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class UserOut(OrmModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: Role
    branch: str | None


class SessionOut(BaseModel):
    user: UserOut | None


class LoginIn(BaseModel):
    # Plain str: demo accounts use the reserved .local domain, which EmailStr rejects.
    email: str = Field(min_length=3, max_length=255)
    password: str


class PersonaSwitchIn(BaseModel):
    user_id: uuid.UUID


class AgentPauseNotice(BaseModel):
    agent_name: str | None = Field(description="The paused agent, or null when every agent is")
    title: str
    reason: str | None = Field(
        description="Why the admin paused it; null for callers who aren't signed in"
    )
    paused_at: datetime


class AgentPauseState(BaseModel):
    """The kill switch as the UI needs it for its banner and start buttons."""

    paused: list[AgentPauseNotice] = Field(description="Paused scopes, the global pause first")
    blocked: dict[str, str] = Field(
        description=(
            "Why each agent that can't start right now can't, by agent name; the admin's reason "
            "is left out for callers who aren't signed in"
        )
    )


class AppInfo(BaseModel):
    environment: str
    llm_provider: str
    # The configured model's name for a real provider, to signed-in users only, a local path cut
    # to its last part; null in mock and replay mode and when signed out.
    llm_model: str | None
    dev_persona_switch: bool
    default_currency: str
    agents: AgentPauseState


class AccountListItem(OrmModel):
    id: uuid.UUID
    legal_name: str
    trading_name: str | None
    cr_number: str
    country: str
    industry: str
    tier: MsmeTier
    currency: str
    annual_turnover: Decimal
    risk_rating: int
    kyb_status: KybStatus
    kyb_next_review: date | None
    rm_name: str | None
    total_limit: Decimal
    total_utilized: Decimal
    open_ews: int
    next_doc_expiry: date | None = None
    watch_status: WatchStatus = WatchStatus.STANDARD
    watch_review_date: date | None = None


class AuditChainOut(BaseModel):
    ok: bool
    events_checked: int
    first_bad_seq: int | None


class TourStatus(BaseModel):
    """Development only: which steps of the README's five-minute tour have been done."""

    scan_run: bool = Field(description="1. An early-warning portfolio scan has run")
    escalations_resolved: bool = Field(
        description="2. An EWS escalation was approved and none still waits"
    )
    cam_approved: bool = Field(description="3. A credit memo submission has been approved")
    kyb_approved: bool = Field(description="4. A KYB record update was approved")
    briefing_run: bool = Field(description="5. A briefing has been prepared")
