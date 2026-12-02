"""Override and rejection analytics: what people did with the agents' proposals (SPEC 4.1, rule 13).

Everything here is deterministic Python over database rows; no LLM is involved. `metrics` makes
a fixed number of queries whatever the volume and aggregates in Python, which is fine at demo
scale. `payload_edits` is the field-level diff of a proposal against what the reviewer approved;
the approvals API reuses it for the "What the reviewer changed" view.
"""

import dataclasses
import math
import re
import statistics
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import cards
from app.agents.actions import LOCKED_FIELDS
from app.agents.cassettes import ReplayProvider
from app.agents.minimise import PSEUDONYMISATION
from app.agents.runtime import APPLY_FAILED_EVENT, APPROVED_STATUSES, ORPHANED_ITEM_NOTE
from app.core.config import get_settings
from app.models import AgentRun, ApprovalItem, AuditEvent
from app.models.base import utcnow
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus
from app.schemas.governance import (
    ActionStats,
    AgentStats,
    DecisionStats,
    EditedField,
    FailureKinds,
    FieldEdit,
    GovernanceMetricsOut,
    LlmUsage,
    RunStats,
)
from app.services.approvals import human_initiated

# ---------------- field-level diff ----------------


def _keyed(items: list[Any]) -> bool:
    """A list of objects with a unique `key` (CAM sections), matched by key rather than position."""
    keys = [i.get("key") for i in items if isinstance(i, dict)]
    return len(keys) == len(items) and None not in keys and len(set(keys)) == len(keys)


def _diff(before: Any, after: Any, path: str, out: list[FieldEdit]) -> None:
    if before == after:
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in [*before, *(k for k in after if k not in before)]:
            _diff(before.get(key), after.get(key), f"{path}.{key}" if path else key, out)
        return
    if isinstance(before, list) and isinstance(after, list):
        if _keyed(before) and _keyed(after):
            old = {i["key"]: i for i in before}
            new = {i["key"]: i for i in after}
            for key in [*old, *(k for k in new if k not in old)]:
                _diff(old.get(key), new.get(key), f"{path}[{key}]", out)
        else:
            for i in range(max(len(before), len(after))):
                _diff(
                    before[i] if i < len(before) else None,
                    after[i] if i < len(after) else None,
                    f"{path}[{i}]",
                    out,
                )
        return
    out.append(FieldEdit(path=path, before=before, after=after))


def payload_edits(
    action: ActionType, proposed: dict[str, Any], edited: dict[str, Any] | None
) -> list[FieldEdit]:
    """Every leaf field the reviewer changed, in payload order. A missing key counts as null.
    Locked fields (`LOCKED_FIELDS`) are skipped: the server refuses to let them change."""
    if edited is None:
        return []
    locked = set(LOCKED_FIELDS.get(action, ()))
    out: list[FieldEdit] = []
    for key in [*proposed, *(k for k in edited if k not in proposed)]:
        if key not in locked:
            _diff(proposed.get(key), edited.get(key), key, out)
    return out


_POSITION = re.compile(r"\[\d+\]")


def field_pattern(path: str) -> str:
    """`owners[1].ownership_pct` -> `owners[].ownership_pct`; keyed paths stay as they are."""
    return _POSITION.sub("[]", path)


# ---------------- small statistics ----------------


def pct(part: int, whole: int) -> Decimal | None:
    """part / whole as a percentage with one decimal place, or None when whole is 0."""
    if whole == 0:
        return None
    return (Decimal(part) * 100 / Decimal(whole)).quantize(Decimal("0.1"), ROUND_HALF_UP)


def median_seconds(values: Sequence[float]) -> int | None:
    return round(statistics.median(values)) if values else None


def p90_seconds(values: Sequence[float]) -> int | None:
    """Nearest-rank 90th percentile: the smallest value with at least 90% of values at or below."""
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(0.9 * len(ordered)) - 1])


def _average(total: int, n: int) -> int | None:
    return int((Decimal(total) / n).quantize(Decimal(1), ROUND_HALF_UP)) if n else None


# ---------------- failure classification ----------------

FAILURE_KINDS = ("citation", "guard_block", "pseudonymisation", "other")


def failure_kind(trace: list[dict[str, Any]]) -> str:
    """Why a failed run failed: its runtime `error` event, or failing that its last failed `llm`
    call; a `GuardError` is a pseudonymisation failure when the blocking guard was that one. An
    attempt that was repaired (`outcome: repaired`) did not fail the run, so it never counts."""
    error = next((e.get("error") for e in reversed(trace) if e.get("type") == "error"), None)
    if error not in ("CitationError", "GuardError"):
        llm_error = next(
            (
                e["error"]
                for e in reversed(trace)
                if e.get("type") == "llm" and e.get("error") and e.get("outcome") != "repaired"
            ),
            None,
        )
        error = llm_error.get("type") if isinstance(llm_error, dict) else error
    if error == "CitationError":
        return "citation"
    if error == "GuardError":
        blocked = [
            e.get("guard")
            for e in trace
            if e.get("type") == "guard" and e.get("blocking") and not e.get("passed", True)
        ]
        return "pseudonymisation" if PSEUDONYMISATION in blocked else "guard_block"
    return "other"


def warning_count(trace: list[dict[str, Any]]) -> int:
    """Non-blocking guard findings, as `ApprovalOut.guard_warnings` lists them."""
    return sum(
        len(e.get("findings") or [])
        for e in trace
        if e.get("type") == "guard" and not e.get("passed", True) and not e.get("blocking")
    )


# ---------------- aggregation ----------------


@dataclass(frozen=True)
class RunRow:
    id: uuid.UUID
    agent_name: str
    status: AgentRunStatus
    trace: list[dict[str, Any]]


@dataclass(frozen=True)
class ApprovalRow:
    id: uuid.UUID
    agent_name: str
    agent_run_id: uuid.UUID
    action_type: ActionType
    status: ApprovalStatus
    proposed_payload: dict[str, Any]
    edited_payload: dict[str, Any] | None
    created_at: datetime
    resolved_at: datetime | None
    # Closed by `runtime.close_orphaned_items` (its run failed first), not decided by a person.
    closed_without_decision: bool = False
    # Approved, but its run failed before the change was made (`runtime.record_apply_failures`).
    apply_failed: bool = False


def closed_without_decision(item: ApprovalItem) -> bool:
    """A REJECTED item with no reviewer and the orphan note: the system closed it because its run
    stopped before waiting for a decision (`runtime.close_orphaned_items`). Nobody rejected it."""
    return (
        item.status == ApprovalStatus.REJECTED
        and item.reviewer_id is None
        and item.review_note == ORPHANED_ITEM_NOTE
    )


@dataclass
class _Decisions:
    counts: Counter[ApprovalStatus] = field(default_factory=Counter)
    seconds: list[float] = field(default_factory=list)
    closed: int = 0
    not_applied: int = 0

    def add(self, a: ApprovalRow) -> None:
        if a.closed_without_decision:
            # Not a reviewer's rejection: kept out of decided, the rates and the decision times.
            self.closed += 1
            return
        if a.apply_failed and a.status in APPROVED_STATUSES:
            # Approved, but nothing was applied: counted apart from clean approvals, and kept
            # out of decided and the rates, so a failed run doesn't lift the approval rate.
            self.not_applied += 1
            return
        self.counts[a.status] += 1
        if a.status != ApprovalStatus.PENDING and a.resolved_at is not None:
            self.seconds.append(max((a.resolved_at - a.created_at).total_seconds(), 0.0))

    def stats(self) -> DecisionStats:
        c = self.counts
        approved, edited = c[ApprovalStatus.APPROVED], c[ApprovalStatus.EDITED_AND_APPROVED]
        rejected = c[ApprovalStatus.REJECTED]
        decided = approved + edited + rejected
        return DecisionStats(
            proposed=sum(c.values()) + self.closed + self.not_applied,
            approved=approved,
            edited=edited,
            rejected=rejected,
            pending=c[ApprovalStatus.PENDING],
            decided=decided,
            closed_without_decision=self.closed,
            approved_not_applied=self.not_applied,
            approval_rate_pct=pct(approved, decided),
            edit_rate_pct=pct(edited, decided),
            rejection_rate_pct=pct(rejected, decided),
            override_rate_pct=pct(edited + rejected, decided),
            median_decision_seconds=median_seconds(self.seconds),
            p90_decision_seconds=p90_seconds(self.seconds),
        )


def run_stats(
    runs: Iterable[RunRow],
    approvals: Iterable[ApprovalRow],
    warnings_by_run: dict[uuid.UUID, int],
    acknowledged: set[uuid.UUID],
    cost_per_1k: Decimal | None,
) -> RunStats:
    """Run outcomes, failures, guard warnings and LLM usage for one group of runs; `approvals` are
    the same group's items (for which proposals carried warnings and which were acknowledged)."""
    statuses: Counter[AgentRunStatus] = Counter()
    failures: Counter[str] = Counter()
    raised = calls = input_tokens = output_tokens = total_ms = timed = metered = 0
    for run in runs:
        statuses[run.status] += 1
        if run.status == AgentRunStatus.FAILED:
            failures[failure_kind(run.trace)] += 1
        raised += warning_count(run.trace)
        for e in run.trace:
            if e.get("type") == "llm" and e.get("provider") != ReplayProvider.name:
                # A replayed call (LLM_PROVIDER=replay) answered from a cassette: no model was
                # called and nothing was paid, so it adds no call, tokens, time or cost. Its
                # trace keeps the recorded token counts for reference only.
                # Every attempt is a model call that was made and paid for, a repair included,
                # so each one counts towards the calls, the tokens and the time.
                calls += 1
                # A call that failed before the provider answered records no tokens or ms; it
                # counts as a call but stays out of the averages, which would otherwise be
                # understated exactly when the provider is failing.
                if e.get("input_tokens") is not None or e.get("output_tokens") is not None:
                    metered += 1
                    input_tokens += int(e.get("input_tokens") or 0)
                    output_tokens += int(e.get("output_tokens") or 0)
                if e.get("ms") is not None:
                    timed += 1
                    total_ms += int(e["ms"])
    items = list(approvals)
    total_tokens = input_tokens + output_tokens
    cost = None
    if cost_per_1k is not None:
        cost = (Decimal(total_tokens) / 1000 * cost_per_1k).quantize(
            Decimal("0.0001"), ROUND_HALF_UP
        )
    return RunStats(
        runs=sum(statuses.values()),
        runs_by_status={s: statuses[s] for s in AgentRunStatus if statuses[s]},
        failed_runs=statuses[AgentRunStatus.FAILED],
        failures=FailureKinds(**{k: failures[k] for k in FAILURE_KINDS}),
        guard_warnings_raised=raised,
        approvals_with_warnings=sum(1 for a in items if warnings_by_run.get(a.agent_run_id)),
        warnings_acknowledged=sum(1 for a in items if a.id in acknowledged),
        llm=LlmUsage(
            calls=calls,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            total_ms=total_ms,
            avg_tokens_per_call=_average(total_tokens, metered),
            avg_ms_per_call=_average(total_ms, timed),
            illustrative_cost=cost,
        ),
    )


def agent_title(name: str) -> str:
    try:
        return cards.card(name).title
    except LookupError:
        return name


def compute(
    runs: Sequence[RunRow],
    approvals: Sequence[ApprovalRow],
    *,
    warnings_by_run: dict[uuid.UUID, int],
    acknowledged: set[uuid.UUID],
    cost_per_1k: Decimal | None,
    window_days: int | None = None,
    since: datetime | None = None,
    top_fields: int = 15,
) -> GovernanceMetricsOut:
    """The whole report from plain rows: `runs` started in the window, `approvals` proposed in it,
    each run's warning count (runs outside the window included) and the approvals whose decision
    recorded acknowledging warnings."""
    total = _Decisions()
    by_agent: dict[str, _Decisions] = defaultdict(_Decisions)
    by_action: dict[ActionType, _Decisions] = defaultdict(_Decisions)
    fields: Counter[tuple[ActionType, str]] = Counter()
    for a in approvals:
        total.add(a)
        by_agent[a.agent_name].add(a)
        by_action[a.action_type].add(a)
        if a.status == ApprovalStatus.EDITED_AND_APPROVED:
            changed = payload_edits(a.action_type, a.proposed_payload, a.edited_payload)
            for pattern in {field_pattern(e.path) for e in changed}:
                fields[(a.action_type, pattern)] += 1

    names = sorted({r.agent_name for r in runs} | {a.agent_name for a in approvals})

    def runs_of(name: str | None) -> RunStats:
        return run_stats(
            (r for r in runs if name is None or r.agent_name == name),
            (a for a in approvals if name is None or a.agent_name == name),
            warnings_by_run,
            acknowledged,
            cost_per_1k,
        )

    return GovernanceMetricsOut(
        window_days=window_days,
        since=since,
        generated_at=utcnow(),
        decisions=total.stats(),
        runs=runs_of(None),
        agents=[
            AgentStats(
                agent_name=name,
                title=agent_title(name),
                decisions=by_agent[name].stats(),
                runs=runs_of(name),
            )
            for name in names
        ],
        actions=[
            ActionStats(
                action_type=action,
                human_initiated=human_initiated(action),
                **by_action[action].stats().model_dump(),
            )
            for action in ActionType
            if action in by_action
        ],
        most_edited_fields=[
            EditedField(action_type=action, path=path, count=n)
            for (action, path), n in sorted(
                fields.items(), key=lambda kv: (-kv[1], kv[0][0].value, kv[0][1])
            )[:top_fields]
        ],
        cost_per_1k_tokens=cost_per_1k,
    )


async def metrics(session: AsyncSession, days: int | None = None) -> GovernanceMetricsOut:
    """Three queries, whatever the volume: approvals proposed in the window, the runs started in
    it (plus the runs behind those approvals, for their guard warnings), and the audit events of
    their decisions."""
    since = utcnow() - timedelta(days=days) if days else None
    approval_stmt = select(ApprovalItem, AgentRun.agent_name).join(
        AgentRun, AgentRun.id == ApprovalItem.agent_run_id
    )
    if since is not None:
        approval_stmt = approval_stmt.where(ApprovalItem.created_at >= since)
    approvals = [
        ApprovalRow(
            id=item.id,
            agent_name=agent_name,
            agent_run_id=item.agent_run_id,
            action_type=item.action_type,
            status=item.status,
            proposed_payload=item.proposed_payload,
            edited_payload=item.edited_payload,
            created_at=item.created_at,
            resolved_at=item.resolved_at,
            closed_without_decision=closed_without_decision(item),
        )
        for item, agent_name in (await session.execute(approval_stmt)).all()
    ]

    run_stmt = select(AgentRun.id, AgentRun.agent_name, AgentRun.status, AgentRun.trace)
    if since is not None:
        behind = select(ApprovalItem.agent_run_id).where(ApprovalItem.created_at >= since)
        run_stmt = run_stmt.add_columns(AgentRun.created_at).where(
            or_(AgentRun.created_at >= since, AgentRun.id.in_(behind))
        )
    rows = (await session.execute(run_stmt)).all()
    warnings_by_run = {r.id: warning_count(r.trace) for r in rows}
    runs = [
        RunRow(id=r.id, agent_name=r.agent_name, status=r.status, trace=r.trace)
        for r in rows
        if since is None or r.created_at >= since
    ]

    acknowledged: set[uuid.UUID] = set()
    if approvals:
        events = (
            await session.execute(
                select(AuditEvent.entity_id, AuditEvent.action, AuditEvent.payload).where(
                    AuditEvent.action.in_(["approval.resolved", APPLY_FAILED_EVENT]),
                    AuditEvent.entity_type == "approval_item",
                    AuditEvent.entity_id.in_([str(a.id) for a in approvals]),
                )
            )
        ).all()
        acknowledged = {
            uuid.UUID(entity_id)
            for entity_id, action, payload in events
            if entity_id and action == "approval.resolved" and payload.get("acknowledged_warnings")
        }
        not_applied = {e for e, action, _ in events if e and action == APPLY_FAILED_EVENT}
        approvals = [
            dataclasses.replace(a, apply_failed=True) if str(a.id) in not_applied else a
            for a in approvals
        ]

    return compute(
        runs,
        approvals,
        warnings_by_run=warnings_by_run,
        acknowledged=acknowledged,
        cost_per_1k=get_settings().governance_cost_per_1k_tokens,
        window_days=days,
        since=since,
    )
