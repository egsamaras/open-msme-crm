"""Override and rejection analytics (SPEC 4.1, rule 13): the field-level diff, the statistics,
failure classification, the aggregation over seeded rows, the role restriction and the window."""

import dataclasses
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.runtime import ORPHANED_ITEM_NOTE
from app.core.config import Settings, get_settings
from app.db.seed import sid
from app.db.session import get_engine
from app.models import AgentRun, ApprovalItem
from app.models.base import utcnow
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus
from app.services import audit
from app.services.governance import (
    ApprovalRow,
    RunRow,
    closed_without_decision,
    compute,
    failure_kind,
    field_pattern,
    median_seconds,
    p90_seconds,
    payload_edits,
    pct,
    warning_count,
)
from tests.conftest import login

FALCON = sid("company", "falcon-steel")
AGENT = "governance_test"  # not a registered graph, so other tests' runs never mix in

CAM = {
    "company_id": "c1",
    "deal_id": "d1",
    "sections": [
        {"key": "summary", "title": "Summary", "body": "Old summary text."},
        {"key": "risks", "title": "Risks", "body": "Old risks text."},
    ],
    "risk_grade": 4,
    "ratios": {"dscr": "1.40"},
    "assumptions": {"rate": "7%"},
}


# ---------------- the diff ----------------


def test_cam_sections_are_diffed_by_key_and_locked_fields_are_ignored() -> None:
    edited = {
        **CAM,
        # reordered, so a positional diff would report both sections
        "sections": [
            {"key": "risks", "title": "Risks", "body": "New risks text."},
            {"key": "summary", "title": "Summary", "body": "Old summary text."},
        ],
        "risk_grade": 5,
        "ratios": {"dscr": "9.99"},  # locked: the server refuses this, the diff never shows it
    }
    edits = payload_edits(ActionType.SUBMIT_CAM, CAM, edited)
    assert [e.model_dump() for e in edits] == [
        {"path": "sections[risks].body", "before": "Old risks text.", "after": "New risks text."},
        {"path": "risk_grade", "before": 4, "after": 5},
    ]


def test_positional_lists_missing_keys_and_added_items(monkeypatch: pytest.MonkeyPatch) -> None:
    # The owners are locked for real (the register takes what the document declared), so unlock
    # them here to exercise the positional diff of a list of objects.
    from app.agents.actions import LOCKED_FIELDS

    locked = LOCKED_FIELDS[ActionType.UPDATE_KYB_RECORD]
    monkeypatch.setitem(
        LOCKED_FIELDS, ActionType.UPDATE_KYB_RECORD, tuple(f for f in locked if f != "owners")
    )
    proposed = {
        "company_id": "c1",
        "document_id": "x",
        "owners": [
            {"full_name": "A", "ownership_pct": "60.00"},
            {"full_name": "B", "ownership_pct": "40.00"},
        ],
    }
    edited = {
        **proposed,
        "owners": [
            {"full_name": "A", "ownership_pct": "50.00"},
            {"full_name": "B", "ownership_pct": "40.00"},
            {"full_name": "C", "ownership_pct": "10.00"},
        ],
        "rationale": None,  # missing in the proposal and null here: no change
    }
    edits = payload_edits(ActionType.UPDATE_KYB_RECORD, proposed, edited)
    assert [(e.path, e.before, e.after) for e in edits] == [
        ("owners[0].ownership_pct", "60.00", "50.00"),
        ("owners[2]", None, {"full_name": "C", "ownership_pct": "10.00"}),
    ]
    assert [field_pattern(e.path) for e in edits] == ["owners[].ownership_pct", "owners[]"]
    monkeypatch.undo()
    assert payload_edits(ActionType.UPDATE_KYB_RECORD, proposed, edited) == []
    assert field_pattern("sections[risks].body") == "sections[risks].body"


def test_no_edited_payload_means_no_edits() -> None:
    assert payload_edits(ActionType.SEND_EMAIL, {"subject": "Hi"}, None) == []
    assert payload_edits(ActionType.SEND_EMAIL, {"subject": "Hi"}, {"subject": "Hi"}) == []


# ---------------- statistics ----------------


def test_percentages_medians_and_p90() -> None:
    assert pct(1, 3) == Decimal("33.3") and pct(2, 3) == Decimal("66.7")
    assert pct(0, 0) is None
    assert median_seconds([]) is None and p90_seconds([]) is None
    assert median_seconds([10, 20, 30, 40]) == 25
    # nearest rank: ceil(0.9 * 10) = 9th value
    assert p90_seconds([float(n) for n in range(1, 11)]) == 9
    assert p90_seconds([5.0]) == 5


# ---------------- failure kinds ----------------


def _guard(guard: str, *, blocking: bool, passed: bool, findings: int = 1) -> dict[str, Any]:
    return {
        "type": "guard",
        "guard": guard,
        "blocking": blocking,
        "passed": passed,
        "findings": [{"field": "summary", "span": "x", "reason": "r"}] * findings,
    }


def _error(name: str) -> dict[str, Any]:
    return {"type": "error", "error": name, "message": "boom"}


@pytest.mark.parametrize(
    ("trace", "kind"),
    [
        ([_error("CitationError")], "citation"),
        (
            [_guard("client_language", blocking=True, passed=False), _error("GuardError")],
            "guard_block",
        ),
        (
            [_guard("pseudonymisation", blocking=True, passed=False), _error("GuardError")],
            "pseudonymisation",
        ),
        ([_error("ValueError")], "other"),
        ([], "other"),
        # a wrapped runtime error falls back to the last failed LLM call
        ([{"type": "llm", "error": {"type": "CitationError"}}, _error("RuntimeError")], "citation"),
    ],
)
def test_failure_kinds_come_from_the_trace(trace: list[dict[str, Any]], kind: str) -> None:
    assert failure_kind(trace) == kind


def test_only_non_blocking_findings_are_warnings() -> None:
    trace = [
        _guard("number_grounding", blocking=False, passed=False, findings=2),
        _guard("client_language", blocking=True, passed=False),
        _guard("extraction_grounding", blocking=False, passed=True, findings=0),
    ]
    assert warning_count(trace) == 2


# ---------------- aggregation over fixture rows ----------------

T0 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)


def _llm(tokens_in: int, tokens_out: int, ms: int) -> dict[str, Any]:
    return {"type": "llm", "input_tokens": tokens_in, "output_tokens": tokens_out, "ms": ms}


def _approval(
    run: RunRow,
    status: ApprovalStatus,
    minutes: int | None,
    *,
    action: ActionType = ActionType.SEND_EMAIL,
    proposed: dict[str, Any] | None = None,
    edited: dict[str, Any] | None = None,
) -> ApprovalRow:
    return ApprovalRow(
        id=uuid.uuid4(),
        agent_name=run.agent_name,
        agent_run_id=run.id,
        action_type=action,
        status=status,
        proposed_payload=proposed or {"company_id": "c1", "subject": "Hello", "body": "Body"},
        edited_payload=edited,
        created_at=T0,
        resolved_at=None if minutes is None else T0 + timedelta(minutes=minutes),
    )


def test_compute_counts_rates_times_fields_failures_and_usage() -> None:
    warned = RunRow(
        uuid.uuid4(),
        "ews_review",
        AgentRunStatus.COMPLETED,
        [_llm(100, 50, 200), _guard("number_grounding", blocking=False, passed=False)],
    )
    plain = RunRow(
        uuid.uuid4(), "ews_review", AgentRunStatus.AWAITING_APPROVAL, [_llm(300, 50, 400)]
    )
    failed = RunRow(
        uuid.uuid4(),
        "cam",
        AgentRunStatus.FAILED,
        [{"type": "llm", "error": {"type": "CitationError"}}, _error("CitationError")],
    )
    email = {"company_id": "c1", "subject": "Hello", "body": "Body"}
    approvals = [
        _approval(warned, ApprovalStatus.APPROVED, 10),
        _approval(
            warned,
            ApprovalStatus.EDITED_AND_APPROVED,
            20,
            proposed=email,
            edited={**email, "subject": "Hi", "body": "New"},
        ),
        _approval(
            plain,
            ApprovalStatus.EDITED_AND_APPROVED,
            30,
            proposed=email,
            edited={**email, "subject": "Hey"},
        ),
        _approval(plain, ApprovalStatus.REJECTED, 60),
        _approval(plain, ApprovalStatus.PENDING, None),
        _approval(
            failed,
            ApprovalStatus.EDITED_AND_APPROVED,
            5,
            action=ActionType.SUBMIT_CAM,
            proposed=CAM,
            edited={**CAM, "risk_grade": 6},
        ),
    ]
    out = compute(
        [warned, plain, failed],
        approvals,
        warnings_by_run={warned.id: 1, plain.id: 0, failed.id: 0},
        acknowledged={approvals[0].id, approvals[1].id},
        cost_per_1k=Decimal("0.50"),
        window_days=30,
    )

    d = out.decisions
    assert (d.proposed, d.approved, d.edited, d.rejected, d.pending, d.decided) == (
        6,
        1,
        3,
        1,
        1,
        5,
    )
    assert d.approval_rate_pct == Decimal("20.0") and d.edit_rate_pct == Decimal("60.0")
    assert d.rejection_rate_pct == Decimal("20.0") and d.override_rate_pct == Decimal("80.0")
    # decision times 5, 10, 20, 30, 60 minutes
    assert d.median_decision_seconds == 20 * 60 and d.p90_decision_seconds == 60 * 60

    ews = next(a for a in out.agents if a.agent_name == "ews_review")
    assert ews.title != "ews_review"  # from the agent's card
    assert ews.decisions.proposed == 5 and ews.decisions.override_rate_pct == Decimal("75.0")
    assert ews.runs.runs == 2 and ews.runs.failed_runs == 0
    assert ews.runs.guard_warnings_raised == 1
    assert ews.runs.approvals_with_warnings == 2 and ews.runs.warnings_acknowledged == 2
    assert ews.runs.llm.model_dump() == {
        "calls": 2,
        "input_tokens": 400,
        "output_tokens": 100,
        "total_tokens": 500,
        "total_ms": 600,
        "avg_tokens_per_call": 250,
        "avg_ms_per_call": 300,
        "illustrative_cost": Decimal("0.2500"),
    }

    cam = next(a for a in out.agents if a.agent_name == "cam")
    assert cam.runs.failed_runs == 1 and cam.runs.failures.citation == 1
    assert cam.runs.runs_by_status == {AgentRunStatus.FAILED: 1}
    assert out.runs.runs == 3 and out.runs.failures.model_dump() == {
        "citation": 1,
        "guard_block": 0,
        "pseudonymisation": 0,
        "other": 0,
    }

    assert [(a.action_type, a.proposed) for a in out.actions] == [
        (ActionType.SEND_EMAIL, 5),
        (ActionType.SUBMIT_CAM, 1),
    ]
    assert [(f.action_type, f.path, f.count) for f in out.most_edited_fields] == [
        (ActionType.SEND_EMAIL, "subject", 2),
        (ActionType.SEND_EMAIL, "body", 1),
        (ActionType.SUBMIT_CAM, "risk_grade", 1),
    ]
    assert out.cost_per_1k_tokens == Decimal("0.50") and out.window_days == 30


def test_items_closed_because_their_run_failed_are_not_rejections() -> None:
    """`close_orphaned_items` closes a failed run's PENDING item as REJECTED with no reviewer. No
    person decided it, so it counts apart and stays out of decided, the rates and the times."""
    run = RunRow(uuid.uuid4(), "proposal_drafter", AgentRunStatus.FAILED, [])
    action = ActionType.CLEAR_KYB_FLAG
    orphan = _approval(run, ApprovalStatus.REJECTED, 600, action=action)
    orphan = dataclasses.replace(orphan, closed_without_decision=True)
    out = compute([run], [orphan], warnings_by_run={}, acknowledged=set(), cost_per_1k=None)
    for d in (out.decisions, out.agents[0].decisions, out.actions[0]):
        assert (d.proposed, d.rejected, d.decided, d.closed_without_decision) == (1, 0, 0, 1)
        assert d.rejection_rate_pct is None and d.override_rate_pct is None
        assert d.median_decision_seconds is None

    # Beside a reviewer's rejection, only that one counts.
    rejected = _approval(run, ApprovalStatus.REJECTED, 10, action=action)
    out = compute(
        [run], [orphan, rejected], warnings_by_run={}, acknowledged=set(), cost_per_1k=None
    )
    d = out.decisions
    assert (d.proposed, d.rejected, d.decided, d.closed_without_decision) == (2, 1, 1, 1)
    assert d.median_decision_seconds == 10 * 60


def test_an_approval_never_applied_is_counted_apart_from_clean_approvals() -> None:
    """Approved, but the run failed before the change was made (`approval.apply_failed`): it
    doesn't lift the approval rate and is counted on its own."""
    run = RunRow(uuid.uuid4(), "proposal_drafter", AgentRunStatus.FAILED, [])
    action = ActionType.REQUEST_COVENANT_WAIVER
    lost = dataclasses.replace(
        _approval(run, ApprovalStatus.APPROVED, 600, action=action), apply_failed=True
    )
    rejected = _approval(run, ApprovalStatus.REJECTED, 10, action=action)
    out = compute([run], [lost, rejected], warnings_by_run={}, acknowledged=set(), cost_per_1k=None)
    for d in (out.decisions, out.agents[0].decisions, out.actions[0]):
        assert (d.proposed, d.approved, d.rejected, d.decided) == (2, 0, 1, 1)
        assert d.approved_not_applied == 1
        assert d.approval_rate_pct == 0 and d.median_decision_seconds == 10 * 60


def test_only_a_system_closure_is_closed_without_a_decision() -> None:
    def item(status: ApprovalStatus, reviewer: uuid.UUID | None, note: str | None) -> Any:
        return cast(Any, SimpleNamespace(status=status, reviewer_id=reviewer, review_note=note))

    person = uuid.uuid4()
    assert closed_without_decision(item(ApprovalStatus.REJECTED, None, ORPHANED_ITEM_NOTE))
    assert not closed_without_decision(item(ApprovalStatus.REJECTED, person, ORPHANED_ITEM_NOTE))
    assert not closed_without_decision(item(ApprovalStatus.REJECTED, person, "Not needed"))
    assert not closed_without_decision(item(ApprovalStatus.PENDING, None, None))


def test_failed_calls_without_ms_or_tokens_stay_out_of_the_averages() -> None:
    timeout = {"type": "llm", "error": {"type": "TimeoutError", "message": "timed out"}}
    run = RunRow(
        uuid.uuid4(),
        "ews_review",
        AgentRunStatus.FAILED,
        [_llm(100, 100, 2000), _llm(300, 100, 2000), timeout, timeout, _error("TimeoutError")],
    )
    llm = compute([run], [], warnings_by_run={}, acknowledged=set(), cost_per_1k=None).runs.llm
    assert llm.calls == 4 and llm.total_ms == 4000 and llm.total_tokens == 600
    assert llm.avg_ms_per_call == 2000 and llm.avg_tokens_per_call == 300
    only_failed = RunRow(uuid.uuid4(), "ews_review", AgentRunStatus.FAILED, [timeout])
    llm = compute(
        [only_failed], [], warnings_by_run={}, acknowledged=set(), cost_per_1k=None
    ).runs.llm
    assert llm.calls == 1 and llm.avg_ms_per_call is None and llm.avg_tokens_per_call is None


def test_no_cost_without_the_setting_and_empty_input() -> None:
    out = compute([], [], warnings_by_run={}, acknowledged=set(), cost_per_1k=None)
    assert out.agents == [] and out.actions == [] and out.most_edited_fields == []
    assert out.decisions.approval_rate_pct is None and out.decisions.median_decision_seconds is None
    assert out.runs.llm.illustrative_cost is None and out.runs.llm.avg_tokens_per_call is None


def test_blank_cost_setting_means_unset() -> None:
    s = Settings(governance_cost_per_1k_tokens="", _env_file=None)  # type: ignore[call-arg]
    assert s.governance_cost_per_1k_tokens is None


# ---------------- the API, over seeded rows ----------------

Seed = Callable[..., Awaitable[tuple[AgentRun, list[ApprovalItem]]]]


@pytest.fixture
async def seed_rows(session: AsyncSession) -> AsyncIterator[Seed]:
    """Insert runs (with approvals) for AGENT directly; removed again after the test."""
    runs: list[uuid.UUID] = []

    async def make(
        *,
        status: AgentRunStatus = AgentRunStatus.COMPLETED,
        trace: list[dict[str, Any]] | None = None,
        approvals: Sequence[tuple[ApprovalStatus, int | None]] = (),
        age_days: int = 0,
    ) -> tuple[AgentRun, list[ApprovalItem]]:
        created = utcnow() - timedelta(days=age_days)
        run = AgentRun(
            id=uuid.uuid4(),
            thread_id=f"{AGENT}:{uuid.uuid4()}",
            agent_name=AGENT,
            company_id=FALCON,
            status=status,
            trace=trace or [],
            created_at=created,
        )
        session.add(run)
        await session.flush()
        items = []
        for i, (approval_status, minutes) in enumerate(approvals):
            proposed = {"company_id": str(FALCON), "subject": "Hello", "body": "Hello there"}
            items.append(
                ApprovalItem(
                    id=uuid.uuid4(),
                    agent_run_id=run.id,
                    thread_id=run.thread_id,
                    idempotency_key=f"{run.thread_id}:{i}",
                    action_type=ActionType.SEND_EMAIL,
                    proposed_payload=proposed,
                    edited_payload=(
                        {**proposed, "subject": "Edited"}
                        if approval_status == ApprovalStatus.EDITED_AND_APPROVED
                        else None
                    ),
                    status=approval_status,
                    created_at=created,
                    resolved_at=None if minutes is None else created + timedelta(minutes=minutes),
                )
            )
        session.add_all(items)
        await session.commit()
        runs.append(run.id)
        return run, items

    yield make
    await session.execute(delete(AgentRun).where(AgentRun.id.in_(runs)))
    await session.commit()


async def _metrics(client: AsyncClient, **params: Any) -> dict[str, Any]:
    r = await client.get("/api/governance/metrics", params=params)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _agent(body: dict[str, Any]) -> dict[str, Any] | None:
    return next((a for a in body["agents"] if a["agent_name"] == AGENT), None)


@pytest.mark.parametrize("email", ["rm@demo.local", "rm2@demo.local", "credit@demo.local"])
async def test_only_compliance_and_admin_see_the_metrics(client: AsyncClient, email: str) -> None:
    assert (await client.get("/api/governance/metrics")).status_code == 401
    await login(client, email)
    assert (await client.get("/api/governance/metrics")).status_code == 403


@pytest.mark.parametrize("email", ["compliance@demo.local", "admin@demo.local"])
async def test_compliance_and_admin_may(client: AsyncClient, email: str) -> None:
    await login(client, email)
    body = await _metrics(client)
    assert body["window_days"] is None and body["since"] is None
    assert body["cost_per_1k_tokens"] is None


async def test_metrics_over_seeded_rows(
    client: AsyncClient, session: AsyncSession, seed_rows: Seed
) -> None:
    warned_trace = [
        _llm(1000, 200, 900),
        _guard("number_grounding", blocking=False, passed=False, findings=2),
    ]
    _, items = await seed_rows(
        trace=warned_trace,
        approvals=[(ApprovalStatus.APPROVED, 4), (ApprovalStatus.EDITED_AND_APPROVED, 8)],
    )
    await seed_rows(
        status=AgentRunStatus.AWAITING_APPROVAL,
        approvals=[(ApprovalStatus.REJECTED, 16), (ApprovalStatus.PENDING, None)],
    )
    await seed_rows(
        status=AgentRunStatus.FAILED,
        trace=[_guard("pseudonymisation", blocking=True, passed=False), _error("GuardError")],
    )
    # The first decision acknowledged the warnings (as the resolve route records it).
    await audit.record(
        session,
        action="approval.resolved",
        entity_type="approval_item",
        entity_id=items[0].id,
        payload={"decision": "APPROVED", "acknowledged_warnings": [{"guard": "number_grounding"}]},
    )
    await session.commit()

    await login(client, "compliance@demo.local")
    agent = _agent(await _metrics(client, days=7))
    assert agent is not None and agent["title"] == AGENT
    d = agent["decisions"]
    assert (d["proposed"], d["approved"], d["edited"], d["rejected"], d["pending"]) == (
        4,
        1,
        1,
        1,
        1,
    )
    assert d["approval_rate_pct"] == "33.3" and d["override_rate_pct"] == "66.7"
    assert d["median_decision_seconds"] == 8 * 60 and d["p90_decision_seconds"] == 16 * 60
    r = agent["runs"]
    assert r["runs"] == 3 and r["failed_runs"] == 1
    assert r["runs_by_status"] == {"COMPLETED": 1, "AWAITING_APPROVAL": 1, "FAILED": 1}
    assert r["failures"] == {"citation": 0, "guard_block": 0, "pseudonymisation": 1, "other": 0}
    assert r["guard_warnings_raised"] == 2
    assert r["approvals_with_warnings"] == 2 and r["warnings_acknowledged"] == 1
    assert r["llm"]["total_tokens"] == 1200 and r["llm"]["avg_ms_per_call"] == 900
    assert r["llm"]["illustrative_cost"] is None


async def test_the_window_leaves_out_older_rows(client: AsyncClient, seed_rows: Seed) -> None:
    await seed_rows(age_days=100, approvals=[(ApprovalStatus.APPROVED, 1)])
    await login(client, "admin@demo.local")
    assert _agent(await _metrics(client, days=30)) is None
    old = _agent(await _metrics(client))
    assert old is not None and old["decisions"]["approved"] == 1
    windowed = await _metrics(client, days=30)
    assert windowed["window_days"] == 30 and windowed["since"] is not None
    assert (await client.get("/api/governance/metrics", params={"days": 0})).status_code == 422


async def test_illustrative_cost_follows_the_setting(
    client: AsyncClient, seed_rows: Seed, monkeypatch: pytest.MonkeyPatch
) -> None:
    await seed_rows(trace=[_llm(1500, 500, 100)])
    monkeypatch.setattr(get_settings(), "governance_cost_per_1k_tokens", Decimal("0.25"))
    await login(client, "admin@demo.local")
    body = await _metrics(client, days=1)
    agent = _agent(body)
    assert agent is not None and agent["runs"]["llm"]["illustrative_cost"] == "0.5000"
    assert body["cost_per_1k_tokens"] == "0.25"


async def test_metrics_cost_the_same_queries_for_more_rows(
    client: AsyncClient, seed_rows: Seed
) -> None:
    await login(client, "admin@demo.local")
    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(args[2])

    async def queries() -> int:
        statements.clear()
        event.listen(get_engine().sync_engine, "before_cursor_execute", count)
        try:
            await _metrics(client, days=3)
        finally:
            event.remove(get_engine().sync_engine, "before_cursor_execute", count)
        return len(statements)

    await seed_rows(approvals=[(ApprovalStatus.APPROVED, 1)])
    before = await queries()
    for _ in range(3):
        await seed_rows(
            status=AgentRunStatus.FAILED,
            trace=[_error("CitationError")],
            approvals=[(ApprovalStatus.REJECTED, 2), (ApprovalStatus.EDITED_AND_APPROVED, 3)],
        )
    assert await queries() == before


async def test_a_decided_card_shows_what_the_reviewer_changed(
    client: AsyncClient, seed_rows: Seed
) -> None:
    _, items = await seed_rows(approvals=[(ApprovalStatus.EDITED_AND_APPROVED, 1)])
    await login(client, "rm@demo.local")
    card = (await client.get(f"/api/approvals/{items[0].id}")).json()
    assert card["edits"] == [{"path": "subject", "before": "Hello", "after": "Edited"}]
