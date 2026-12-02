from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.models.enums import ActionType, AgentRunStatus


class FieldEdit(BaseModel):
    """One field a reviewer changed before approving (proposed vs edited payload)."""

    path: str = Field(
        description="Where in the payload: `subject`, `sections[risks].body` (CAM sections by "
        "key), `owners[1].ownership_pct` (other lists by position)"
    )
    before: Any = Field(description="As the agent proposed it; null if the reviewer added it")
    after: Any = Field(description="As approved; null if the reviewer removed it")


class DecisionStats(BaseModel):
    """What people did with the agents' proposals. Rates are percentages of decided items."""

    proposed: int = Field(description="Approval items created")
    approved: int = Field(description="Approved as proposed")
    edited: int = Field(description="Edited, then approved")
    rejected: int = Field(description="Rejected by a reviewer")
    pending: int
    decided: int = Field(description="approved + edited + rejected")
    closed_without_decision: int = Field(
        default=0,
        description="Closed by the system because the run that proposed them stopped before it "
        "could wait for a decision (a crash or restart). No person decided them, so they are not "
        "rejections: they stay out of decided, the rates and the decision times",
    )
    approved_not_applied: int = Field(
        default=0,
        description="Approved by a reviewer, but the run failed before the change was made, so "
        "nothing was applied (the card says to ask again). Counted apart: they stay out of "
        "approved, edited, decided, the rates and the decision times",
    )
    approval_rate_pct: Decimal | None = Field(description="approved / decided; null if none")
    edit_rate_pct: Decimal | None = Field(description="edited / decided")
    rejection_rate_pct: Decimal | None = Field(description="rejected / decided")
    override_rate_pct: Decimal | None = Field(
        description="(edited + rejected) / decided: how often people did not take the draft as is"
    )
    median_decision_seconds: int | None = Field(description="Proposal to decision, median")
    p90_decision_seconds: int | None = Field(description="Proposal to decision, 90th percentile")


class ActionStats(DecisionStats):
    action_type: ActionType
    human_initiated: bool = Field(
        default=False,
        description="A person asks for this action and an agent only drafts the rationale, so "
        "its approved-as-drafted rate says nothing about an agent's judgement",
    )


class FailureKinds(BaseModel):
    """Why failed runs failed, read from their trace events."""

    citation: int = Field(description="The model cited a record it was not given")
    guard_block: int = Field(description="A blocking output guard (e.g. client_language)")
    pseudonymisation: int = Field(description="A pseudonym token could not be restored")
    other: int


class LlmUsage(BaseModel):
    """From the runs' `llm` trace events (failed calls included). Each attempt is one call: a
    repair call (`LLM_REPAIR_ATTEMPTS`) counts as a call of its own, and its tokens count too.
    A replayed call (provider `replay`, `LLM_PROVIDER=replay`) called no model and adds no
    call, tokens, time or cost."""

    calls: int
    input_tokens: int
    output_tokens: int
    total_tokens: int
    total_ms: int
    avg_tokens_per_call: int | None = Field(
        description="Over the calls that recorded token counts; a call that failed before the "
        "provider answered is left out"
    )
    avg_ms_per_call: int | None = Field(
        description="Over the calls that recorded a duration; a call that failed before the "
        "provider answered is left out"
    )
    illustrative_cost: Decimal | None = Field(
        description="total_tokens / 1000 x GOVERNANCE_COST_PER_1K_TOKENS. ILLUSTRATIVE, not a "
        "real price; null when that setting is unset"
    )


class RunStats(BaseModel):
    runs: int
    runs_by_status: dict[AgentRunStatus, int]
    failed_runs: int
    failures: FailureKinds
    guard_warnings_raised: int = Field(description="Non-blocking guard findings in the runs")
    approvals_with_warnings: int = Field(description="Proposals whose run raised a warning")
    warnings_acknowledged: int = Field(
        description="Decisions that recorded acknowledging the warnings (from the audit trail)"
    )
    llm: LlmUsage


class AgentStats(BaseModel):
    agent_name: str
    title: str
    decisions: DecisionStats
    runs: RunStats


class EditedField(BaseModel):
    action_type: ActionType
    path: str = Field(description="List positions folded to [], e.g. owners[].ownership_pct")
    count: int = Field(description="Edited-and-approved items that changed this field")


class GovernanceMetricsOut(BaseModel):
    """Deterministic aggregates over approval items and agent runs (no LLM involved)."""

    window_days: int | None = Field(description="Null: all time")
    since: datetime | None
    generated_at: datetime
    decisions: DecisionStats
    runs: RunStats
    agents: list[AgentStats]
    actions: list[ActionStats]
    most_edited_fields: list[EditedField]
    cost_per_1k_tokens: Decimal | None = Field(
        description="GOVERNANCE_COST_PER_1K_TOKENS, if set. ILLUSTRATIVE, not a real price"
    )
