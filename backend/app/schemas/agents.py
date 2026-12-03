import uuid
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, StringConstraints

from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus, OutboxStatus, Role
from app.schemas.governance import FieldEdit


class AgentRunSummary(BaseModel):
    id: uuid.UUID
    thread_id: str
    agent_name: str
    status: AgentRunStatus
    company_id: uuid.UUID | None
    company_name: str | None
    deal_id: uuid.UUID | None
    parent_run_id: uuid.UUID | None = None
    triggered_by_name: str | None
    created_at: datetime
    finished_at: datetime | None


class CitedRecord(BaseModel):
    id: uuid.UUID
    kind: str
    label: str
    href: str | None


class AgentRunDetail(AgentRunSummary):
    trace: list[dict[str, Any]]
    result: dict[str, Any] | None
    cited_records: list[CitedRecord]
    approval_ids: list[uuid.UUID]


class ModelFingerprint(BaseModel):
    """Which model and prompt drafted a proposal: the run's latest LLM call."""

    provider: str
    model: str | None
    prompt_id: str | None = Field(description="Null for a run traced before prompts were versioned")
    prompt_version: str | None
    prompt_hash: str | None = Field(description="SHA-256 of the system prompt")


class GuardWarning(BaseModel):
    """A non-blocking output guard finding on the run that drafted a proposal."""

    guard: str = Field(description="number_grounding or extraction_grounding")
    field: str = Field(description="Where in the model's output, e.g. summary or owners[0]")
    reason: str


class SuggestedReviewer(BaseModel):
    id: uuid.UUID
    full_name: str
    role: Role


class ApprovalOut(BaseModel):
    id: uuid.UUID
    action_type: ActionType
    status: ApprovalStatus
    proposed_payload: dict[str, Any]
    edited_payload: dict[str, Any] | None
    company_id: uuid.UUID | None
    company_name: str | None
    initiator_id: uuid.UUID | None
    initiator_name: str | None
    reviewer_name: str | None
    review_note: str | None
    created_at: datetime
    resolved_at: datetime | None
    required_roles: list[Role]
    four_eyes: bool
    can_review: bool
    review_blocker: str | None = Field(description="Why you can't review this, if you can't")
    reviewer_role: Role | None = Field(
        default=None, description="The role a reviewer needs besides admin; null if any role may"
    )
    suggested_reviewer: SuggestedReviewer | None = Field(
        default=None,
        description="Development only: someone who could review this pending item when you "
        "can't (for the persona switch); null otherwise",
    )
    outcome: str | None = Field(
        default=None, description="What the decision did, for a decided item"
    )
    outbox_message_id: uuid.UUID | None = Field(
        default=None, description="The simulated email an approved SEND_EMAIL saved"
    )
    run: AgentRunSummary
    model_fingerprint: ModelFingerprint | None = Field(
        default=None,
        description="The model and prompt behind the run's latest LLM call; null if it made none",
    )
    guard_warnings: list[GuardWarning] = Field(
        default_factory=list,
        description="Output guard warnings from the run; approving needs acknowledge_warnings",
    )
    edits: list[FieldEdit] = Field(
        default_factory=list,
        description="What the reviewer changed (proposed vs edited payload, locked fields "
        "excluded); empty unless edited_payload is set",
    )
    origin: Literal["PERSON", "SYSTEM", "AGENT"] = Field(
        default="AGENT",
        description="PERSON: a person asked for it (the proposal graph drafted it); SYSTEM: a "
        "scheduled check asked through the proposal graph; AGENT: an agent proposed it",
    )
    approve_blocker: str | None = Field(
        default=None,
        description="Why this pending item can't be approved now (it went stale); rejecting "
        "still works",
    )


class ApprovalCount(BaseModel):
    pending_for_me: int
    pending_total: int


class ResolveIn(BaseModel):
    decision: Literal["APPROVE", "REJECT"]
    payload: dict[str, Any] | None = Field(
        default=None, description="Edited payload; if it differs from the proposal it's an edit"
    )
    note: str | None = Field(default=None, max_length=2000)
    acknowledge_warnings: bool = Field(
        default=False,
        description="Required to approve (or edit and approve) an item with guard_warnings",
    )


class ClearKybFlagIn(BaseModel):
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why the flag can be cleared, in your words; the reviewer reads it")


class ResolveScreeningHitIn(BaseModel):
    decision: Literal["TRUE_MATCH", "FALSE_POSITIVE"] = Field(
        description="TRUE_MATCH confirms the hit (the account is flagged); FALSE_POSITIVE clears it"
    )
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why, in your words; the reviewer reads it")


class CovenantWaiverIn(BaseModel):
    valid_until: date = Field(
        description="Last day the waiver covers; after today and at most COVENANT_WAIVER_MAX_DAYS "
        "ahead. It covers this test and later breached tests of the covenant up to this day."
    )
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why the covenant should be waived, in your words; the reviewer reads it")


class WatchlistIn(BaseModel):
    level: Literal["WATCH", "REMEDIAL"] = Field(
        description="WATCH for close monitoring; REMEDIAL when the account needs a recovery plan"
    )
    action_plan: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=3, max_length=2000)
    ] = Field(description="What will be done while the account is on the list")
    review_date: date = Field(
        description="Next review of the entry; after today and at most a year ahead"
    )
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why, in your words; the reviewer reads it")


class WatchlistExitIn(BaseModel):
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why the account can come off the watchlist, in your words")


class PrepTaskIn(BaseModel):
    note: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=10, max_length=2000)
    ] = Field(description="Why the task is needed now, in your words; the reviewer reads it")


class PrepTaskRequest(PrepTaskIn):
    """What the proposal graph gets for a renewal or annual-review task: the route sets `kind`."""

    kind: Literal["MATURITY", "ANNUAL_REVIEW"]


class AuditEventOut(BaseModel):
    seq: int
    occurred_at: datetime
    actor_name: str | None
    actor_agent: str | None
    action: str
    entity_type: str
    entity_id: str | None
    payload: dict[str, Any]
    hash: str


class OutboxMessageOut(BaseModel):
    id: uuid.UUID
    company_id: uuid.UUID | None
    company_name: str | None
    recipient: str
    subject: str
    body: str
    status: OutboxStatus
    created_at: datetime
    approval_item_id: uuid.UUID | None


# ---------- agent register (model cards) ----------


class GuardOut(BaseModel):
    name: str = Field(description="citation_check, pseudonymisation or an app.agents.guards name")
    blocking: bool = Field(description="True: a failure stops the run before a person sees it")
    description: str


class DataCategoryOut(BaseModel):
    name: str = Field(description="Top-level key of the facts, e.g. company or signals")
    fields: list[str] = Field(description="Allowlisted paths under it; empty means all of it")


class LlmTaskOut(BaseModel):
    task: str
    purpose: str = Field(description="From the prompt file's front matter")
    prompt_id: str
    prompt_version: str
    prompt_hash: str = Field(description="SHA-256 of the system prompt")
    data_categories: list[DataCategoryOut] = Field(
        description="What may reach the model, from the task's data policy allowlist"
    )
    pseudonymised: bool
    people_masked: list[str] = Field(description="Field paths whose names become tokens")
    not_pseudonymised_reason: str | None
    guards: list[GuardOut]
    mock_handler: bool = Field(description="Whether mock mode has an answer for this task")


class ProposedActionOut(BaseModel):
    action: ActionType
    approval_roles: list[Role] = Field(description="Roles that may approve it (admin always may)")
    four_eyes: bool = Field(description="The approver must not be the person who started the run")
    proposer_roles: list[Role] = Field(
        default_factory=list,
        description="Roles that may ask for it themselves (an RM only on their own accounts); "
        "empty if only an agent proposes it",
    )


class AgentCardOut(BaseModel):
    name: str = Field(description="Registered graph name, as in AgentRun.agent_name")
    title: str
    purpose: str
    owner_role: Role
    development_only: bool
    development_only_reason: str | None
    llm_tasks: list[LlmTaskOut]
    data_categories: list[str] = Field(description="Every category any of its LLM tasks may send")
    pseudonymised: bool | None = Field(
        description="True if every LLM task is pseudonymised, False if any is not, null if it "
        "calls no model"
    )
    proposes: list[ProposedActionOut]
    writes_without_approval: list[str]
    guards: list[str] = Field(description="Every guard applied to any of its LLM tasks")
    limitations: list[str]
    providers: list[str] = Field(description="LLM providers it runs with (LLM_PROVIDER values)")


class AgentRegisterOut(BaseModel):
    agents: list[AgentCardOut]


Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class AgentControlIn(BaseModel):
    agent_name: str | None = Field(
        default=None, description="The agent to pause or resume; null for every agent"
    )
    reason: Reason = Field(description="Why, for the audit trail")


class AgentControlOut(BaseModel):
    """The latest pause or resume of one scope."""

    agent_name: str | None = Field(description="Null for the global switch")
    title: str
    paused: bool
    reason: str
    changed_by_name: str | None
    changed_at: datetime
