"""Graph 3: early-warning portfolio scan (SPEC 4.2).

Parent graph `ews_scan`:
    scan_portfolio (deterministic rules) -> create_ews_records -> fan_out
`fan_out` creates one child run per company with NEW signals, or with refreshed ones that are OPEN,
HIGH or CRITICAL and were never escalated (`raised_to_high`); `drive_scan` then runs each child.
`fan_out` also starts a `proposal` run (PLACE_ON_WATCHLIST) for each scanned account the
watchlist rule picks (`app/services/watchlist.py`); `drive_scan` runs those after the reviews.
Children run after the parent finishes, as their own threads, so each pauses and resumes on its
own approval.

Child graph `ews_review`, one per flagged company:
    load_signals -> analyse_root_cause (LLM, cited) -> draft_outreach (LLM, cited) -> one approval:
      HIGH or CRITICAL signal         -> escalation (ESCALATE_EWS, four-eyes: a credit officer)
      otherwise, contact has email    -> outreach   (SEND_EMAIL, simulated)
      otherwise                       -> call       (CREATE_TASK)
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import minimise, prompts, runtime
from app.agents.cards import AgentCard
from app.agents.context import LLMCall, current
from app.agents.hitl import Proposal, add_approval_step
from app.agents.llm import mock_handler
from app.agents.runtime import register_graph
from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models import (
    AgentRun,
    ApprovalItem,
    Company,
    Contact,
    EarlyWarningSignal,
    Facility,
    User,
)
from app.models.base import utcnow
from app.models.enums import (
    ActionType,
    CovenantTestStatus,
    DocumentType,
    EwsStatus,
    EwsTrigger,
    Role,
    Severity,
)
from app.schemas.agents import WatchlistIn
from app.services import audit, covenants, proposals, watchlist
from app.services.access import can_see
from app.services.ews_rules import documents_in_force, evaluate, load_inputs, worst
from app.services.wording import count

SCAN = "ews_scan"
REVIEW = "ews_review"
WATCH_AGENT = proposals.AGENT  # watchlist entries are proposals (`app/agents/graphs/proposal.py`)
_NS = uuid.UUID("5d0c7a52-3f0e-4b51-8f6a-0c2b9a7e1d34")

ESCALATE = {Severity.HIGH.value, Severity.CRITICAL.value}

TRIGGER_TEXT = {
    EwsTrigger.CASHFLOW_DROP: "average bank balance fell sharply",
    EwsTrigger.UTILIZATION_SPIKE: "working-capital line has stayed close to its limit",
    EwsTrigger.BOUNCED_CHEQUES: "cheques bounced last month",
    EwsTrigger.DOC_EXPIRY: "a licence or CR certificate is expiring or has expired",
    EwsTrigger.COVENANT_BREACH: "a facility covenant failed its latest test",
    EwsTrigger.VALUATION_STALE: "a collateral valuation is out of date",
}


# ---------------- parent: scan ----------------


class ScanState(TypedDict, total=False):
    findings: dict[str, list[dict[str, Any]]]
    # Every company scanned: {company_id: {doc_type: {"document_id", "expiry_date"}}}, one entry
    # per type that has a document in force.
    in_force: dict[str, dict[str, dict[str, str]]]
    flagged: list[dict[str, Any]]
    # Covenant tests due by the scan day on the scanned companies (`covenants.PeriodTest.as_json`),
    # recorded by `create_ews_records`.
    covenant_tests: list[dict[str, Any]]
    result: dict[str, Any]


async def scan_portfolio(state: ScanState) -> ScanState:
    ctx = current()
    s = get_settings()
    today = utcnow().date()
    async with get_sessionmaker()() as session:
        inputs = await load_inputs(session, today)
        # A scan covers what its starter may see. Cron scans have no user and cover the bank.
        starter = await session.get(User, ctx.user_id) if ctx.user_id else None
    if starter is not None:
        inputs = [i for i in inputs if can_see(starter, i.company)]
    findings: dict[str, list[dict[str, Any]]] = {}
    in_force: dict[str, dict[str, dict[str, str]]] = {}
    tests: list[dict[str, Any]] = []
    for inp in inputs:
        tests += [t.as_json() for t in inp.covenant_tests]
        # Kept for companies without findings too: `create_ews_records` marks their older alerts.
        in_force[str(inp.company.id)] = {
            doc_type.value: {"document_id": str(d.id), "expiry_date": expiry.isoformat()}
            for doc_type, (expiry, d) in documents_in_force(inp.documents).items()
        }
        found = evaluate(inp, s, today)
        if found:
            findings[str(inp.company.id)] = [
                {
                    "trigger": f.trigger.value,
                    "severity": f.severity.value,
                    "metrics": {
                        **f.metrics,
                        "source_record_ids": [str(i) for i in f.source_record_ids],
                    },
                }
                for f in found
            ]
    ctx.tool(
        "scan_portfolio",
        {
            "companies": len(inputs),
            "thresholds": {
                "balance_drop_pct": str(s.ews_balance_drop_pct),
                "utilization_pct": str(s.ews_utilization_pct),
                "utilization_days": s.ews_utilization_days,
                "doc_expiry_days": s.ews_doc_expiry_days,
                "collateral_valuation_max_months": s.collateral_valuation_max_months,
            },
        },
        {cid: [f["trigger"] for f in fs] for cid, fs in findings.items()},
    )
    return {"findings": findings, "in_force": in_force, "covenant_tests": tests}


def _source_key(metrics: dict[str, Any]) -> str:
    return ",".join(metrics.get("source_record_ids", []))


async def _mark_not_in_force(
    session: AsyncSession, in_force: dict[str, dict[str, dict[str, str]]]
) -> int:
    """Mark each unresolved expiry signal of the scanned companies whose cited document is no
    longer the one in force, and unmark those whose document is back. Returns how many carry the
    mark.

    No finding refreshes such a signal (findings cite the document in force), so its day count
    stops moving; the mark says which document is in force now, or holds nulls if none is.
    """
    marked = 0
    # Unresolved expiry signals are few, so load them all and skip companies outside the scan: an
    # IN list of scanned companies would need a bind parameter each, and a large bank's scan
    # would pass the driver's limit.
    signals = await session.scalars(
        select(EarlyWarningSignal).where(
            EarlyWarningSignal.trigger == EwsTrigger.DOC_EXPIRY,
            EarlyWarningSignal.status != EwsStatus.RESOLVED,
        )
    )
    for sig in signals:
        scanned = in_force.get(str(sig.company_id))
        if scanned is None:
            continue
        metrics = {k: v for k, v in sig.metrics.items() if k != "in_force"}
        current_doc = scanned.get(metrics.get("document_type", ""))
        cited = (metrics.get("source_record_ids") or [None])[0]
        if current_doc is None or current_doc["document_id"] != cited:
            metrics["in_force"] = (
                dict(current_doc) if current_doc else {"document_id": None, "expiry_date": None}
            )
            marked += 1
        if metrics != sig.metrics:
            sig.metrics = metrics  # a new dict: JSON columns don't track changes made in place
    return marked


async def _ever_escalated(session: AsyncSession, signal_id: uuid.UUID) -> bool:
    """Whether an escalation was ever proposed for the signal, whatever its decision.

    The approval's payload is the record: a refresh replaces a signal's metrics wholesale, and
    reviewers can't edit the signal ids (`LOCKED_FIELDS`).
    """
    escalated = await session.scalar(
        select(
            exists().where(
                ApprovalItem.action_type == ActionType.ESCALATE_EWS,
                ApprovalItem.proposed_payload.contains({"signal_ids": [str(signal_id)]}),
            )
        )
    )
    return bool(escalated)


async def _escalation_due(session: AsyncSession, sig: EarlyWarningSignal) -> bool:
    """A refreshed signal deserves the escalation a new signal of its severity would get: it is
    HIGH or CRITICAL, still OPEN (one under investigation is already with credit), and no
    escalation was ever proposed for it. That needs no memory of its earlier severity, so it also
    catches one that rose to HIGH, one whose earlier review failed or never ran, and one that was
    already HIGH before refreshes could escalate. None is escalated twice."""
    return (
        sig.severity.value in ESCALATE
        and sig.status == EwsStatus.OPEN
        and not await _ever_escalated(session, sig.id)
    )


# Tags the covenant-tests migration leaves on old-form breach alerts (revision b5d9e3f72a14).
LEGACY_SUPERSEDED = "legacy_superseded"
LEGACY_FACILITY = "legacy_facility_id"


async def _audit_superseded_breaches(session: AsyncSession) -> int:
    """Write the audit event the covenant-tests migration couldn't (it can't extend the hash
    chain) for each OPEN old-form breach alert it closed as superseded, and drop the tag so it
    is written once. Returns how many."""
    tagged = list(
        await session.scalars(
            select(EarlyWarningSignal)
            .where(
                EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
                EarlyWarningSignal.metrics.has_key(LEGACY_SUPERSEDED),
            )
            .order_by(EarlyWarningSignal.id)
        )
    )
    for sig in tagged:
        sig.metrics = {k: v for k, v in sig.metrics.items() if k != LEGACY_SUPERSEDED}
        await audit.record(
            session,
            action="ews.resolved",
            entity_type="early_warning_signal",
            entity_id=sig.id,
            payload={
                "from": EwsStatus.OPEN.value,
                "to": EwsStatus.RESOLVED.value,
                "note": sig.resolution_note,
                "via": "covenant-tests migration (superseded old-form breach alert)",
                "resolved_at": sig.resolved_at.isoformat() if sig.resolved_at else None,
            },
            actor_agent=SCAN,
        )
    return len(tagged)


def _legacy_breach(
    open_signals: list[EarlyWarningSignal], item: dict[str, Any]
) -> EarlyWarningSignal | None:
    """An old-form breach alert under investigation on the finding's facility, which the
    covenant-tests migration kept and tagged: the scan adopts it rather than raising a new alert
    (and a second escalation) for a breach credit already investigates."""
    if item["trigger"] != EwsTrigger.COVENANT_BREACH.value:
        return None
    cited = item["metrics"].get("source_record_ids") or []
    if not cited:
        return None
    return next(
        (
            sig
            for sig in open_signals
            if sig.trigger == EwsTrigger.COVENANT_BREACH
            and (sig.metrics or {}).get(LEGACY_FACILITY) == cited[0]
        ),
        None,
    )


async def _current_covenant_results(
    session: AsyncSession,
    tests: list[dict[str, Any]],
    findings: dict[str, list[dict[str, Any]]],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], int]:
    """The scan's covenant tests and findings checked, under the scan lock, against the waivers
    and covenants as they are now (`covenants.reconcile`): `scan_portfolio` worked them out
    earlier, and a waiver approved or a renewal booked since must not be undone by them. A
    COVENANT_BREACH finding whose test is now waived or no longer in force is dropped. Returns
    the tests to record, the findings to write and how many breach findings were dropped."""
    # Every facility and waiver, not an IN list of the scanned ones: a large bank's scan would pass
    # the driver's bind-parameter limit (as in `_mark_not_in_force`).
    facilities = {f.id: f for f in await session.scalars(select(Facility))} if tests else {}
    waivers = await covenants.waivers_for(session) if tests else []
    current_tests = covenants.reconcile(tests, facilities, waivers)
    breached = {t["id"] for t in current_tests if t["status"] == CovenantTestStatus.BREACHED.value}
    out: dict[str, list[dict[str, Any]]] = {}
    dropped = 0
    for company_id, items in findings.items():
        kept = []
        for item in items:
            if item["trigger"] == EwsTrigger.COVENANT_BREACH.value:
                cited = item["metrics"].get("source_record_ids") or []
                if len(cited) < 2 or cited[1] not in breached:
                    dropped += 1
                    continue
            kept.append(item)
        if kept:
            out[company_id] = kept
    return current_tests, out, dropped


async def create_ews_records(state: ScanState) -> ScanState:
    """Insert new signals; refresh the metrics of ones already open, flagging for a review those
    that are HIGH or CRITICAL and were never escalated (`raised_to_high`); mark open expiry signals
    whose document is no longer in force. A refresh never lowers an open HIGH or CRITICAL alert.
    Safe to re-run."""
    ctx = current()
    new: dict[str, list[str]] = {}
    raised: dict[str, list[str]] = {}
    refreshed = 0
    async with get_sessionmaker()() as session:
        # One scan writes signals at a time, so two concurrent scans can't double-insert. The
        # waiver applier and booking take the same lock, so neither lands between the check below
        # and the writes.
        await covenants.lock_scan(session)
        # A pause since the scan started fails it here, before it writes anything. Once past this
        # check the scan is a run under way, which a pause doesn't kill: fan_out starts the reviews
        # for the signals written here without checking again, so none is left without one.
        await runtime.ensure_can_start(session, SCAN)
        superseded = await _audit_superseded_breaches(session)
        adopted = 0
        tests, findings, dropped = await _current_covenant_results(
            session, state.get("covenant_tests", []), state["findings"]
        )
        for company_id, items in findings.items():
            cid = uuid.UUID(company_id)
            open_signals = list(
                await session.scalars(
                    select(EarlyWarningSignal).where(
                        EarlyWarningSignal.company_id == cid,
                        EarlyWarningSignal.status != EwsStatus.RESOLVED,
                    )
                )
            )
            for item in items:
                match = next(
                    (
                        sig
                        for sig in open_signals
                        if sig.trigger.value == item["trigger"]
                        and _source_key(sig.metrics) == _source_key(item["metrics"])
                    ),
                    None,
                )
                legacy = _legacy_breach(open_signals, item) if match is None else None
                if legacy is not None:
                    before_ids = (legacy.metrics or {}).get("source_record_ids")
                    adopted += 1
                    await audit.record(
                        session,
                        action="ews.adopted",
                        entity_type="early_warning_signal",
                        entity_id=legacy.id,
                        payload={
                            "company_id": company_id,
                            "status": legacy.status.value,
                            "from_source_record_ids": before_ids,
                            "to_source_record_ids": item["metrics"].get("source_record_ids"),
                        },
                        actor_agent=SCAN,
                        actor_user_id=ctx.user_id,
                    )
                    match = legacy
                if match is not None:
                    match.metrics = item["metrics"]
                    # Never lower an open HIGH or CRITICAL alert: resolving one is a credit
                    # decision (routes/ews.py), and a lower severity on refresh would hand it back
                    # to the RM, who may have changed the figure behind it (a valuation date, say).
                    found = Severity(item["severity"])
                    match.severity = (
                        worst([match.severity, found])
                        if match.severity in watchlist.SERIOUS
                        else found
                    )
                    refreshed += 1
                    if await _escalation_due(session, match):
                        raised.setdefault(company_id, []).append(str(match.id))
                    continue
                sig_id = uuid.uuid5(
                    _NS,
                    f"{ctx.thread_id}:{company_id}:{item['trigger']}:{_source_key(item['metrics'])}",
                )
                if await session.get(EarlyWarningSignal, sig_id) is None:
                    session.add(
                        EarlyWarningSignal(
                            id=sig_id,
                            company_id=cid,
                            trigger=EwsTrigger(item["trigger"]),
                            severity=Severity(item["severity"]),
                            status=EwsStatus.OPEN,
                            metrics=item["metrics"],
                            detected_at=utcnow(),
                        )
                    )
                    await session.flush()
                    await audit.record(
                        session,
                        action="ews.detected",
                        entity_type="early_warning_signal",
                        entity_id=sig_id,
                        payload={"company_id": company_id, **item},
                        actor_agent=SCAN,
                        actor_user_id=ctx.user_id,
                    )
                new.setdefault(company_id, []).append(str(sig_id))
        marked = await _mark_not_in_force(session, state["in_force"])
        recorded = await covenants.record(
            session, tests, actor_agent=SCAN, actor_user_id=ctx.user_id
        )
        await session.commit()
    ctx.tool(
        "create_ews_records",
        {"companies_with_findings": len(findings)},
        {
            "new_signals": sum(len(v) for v in new.values()),
            "refreshed_signals": refreshed,
            "raised_to_high": sum(len(v) for v in raised.values()),
            "marked_not_in_force": marked,
            "covenant_tests_added": recorded["added"],
            "covenant_tests_changed": recorded["changed"],
            "covenant_breaches_dropped": dropped,
            "legacy_breaches_adopted": adopted,
            "legacy_breaches_audited": superseded,
        },
    )
    # One entry per company, so a company with both new signals and ones due an escalation gets one
    # review.
    return {
        # Without the breach findings a waiver or renewal overtook, so fan_out counts what was
        # written.
        "findings": findings,
        "flagged": [
            {"company_id": c, "signal_ids": new.get(c, []), "raised_signal_ids": raised.get(c, [])}
            for c in {**new, **raised}
        ],
    }


async def fan_out(state: ScanState) -> ScanState:
    """Create one child run per company with new signals or refreshed ones due an escalation.
    `drive_scan` executes them."""
    ctx = current()
    out = []
    async with get_sessionmaker()() as session:
        children = list(
            await session.scalars(select(AgentRun).where(AgentRun.parent_run_id == ctx.run_id))
        )
        existing = {r.company_id: r for r in children if r.agent_name == REVIEW}
        existing_watch = {r.company_id: r for r in children if r.agent_name == WATCH_AGENT}
        for f in state["flagged"]:
            cid = uuid.UUID(f["company_id"])
            raised = f.get("raised_signal_ids", [])
            child = existing.get(cid) or await runtime.create_run(
                session,
                agent_name=REVIEW,
                user_id=ctx.user_id,
                company_id=cid,
                parent_run_id=ctx.run_id,
                # create_ews_records checked the pause for the scan and the reviews it starts.
                parent_checked=True,
            )
            company = await session.get(Company, cid)
            assert company is not None
            out.append(
                {
                    "company_id": f["company_id"],
                    "company_name": company.trading_name or company.legal_name,
                    # Everything the review covers; `new_signals` counts only the new ones.
                    "signal_ids": f["signal_ids"] + raised,
                    "raised_signal_ids": raised,
                    "child_run_id": str(child.id),
                }
            )
        watch = await _propose_watchlist(session, set(state["in_force"]), existing_watch)
        await session.commit()
    total_findings = sum(len(v) for v in state["findings"].values())
    result = {
        "companies_flagged": len(state["findings"]),
        "signals_found": total_findings,
        "new_signals": sum(len(f["signal_ids"]) for f in state["flagged"]),
        "raised_to_high": sum(len(f["raised_signal_ids"]) for f in out),
        "reviews": out,
        "watchlist_proposals": watch,
    }
    ctx.tool(
        "fan_out",
        {"companies": len(out), "watchlist_candidates": len(watch)},
        {
            "child_run_ids": [o["child_run_id"] for o in out],
            "watchlist_run_ids": [w["child_run_id"] for w in watch],
        },
    )
    return {"result": result}


async def _propose_watchlist(
    session: AsyncSession, scanned: set[str], existing: dict[uuid.UUID | None, AgentRun]
) -> list[dict[str, Any]]:
    """Start a `proposal` run (PLACE_ON_WATCHLIST) for each scanned account the watchlist rule
    picks (`services.watchlist.candidates`): a breached covenant test not waived, or a high or
    critical alert open for WATCHLIST_PERSIST_DAYS. The person who started the scan is the
    initiator; a credit officer approves (four-eyes)."""
    ctx = current()
    s = get_settings()
    today = utcnow().date()
    found = [r for r in await watchlist.reasons(session, s, today) if str(r.company_id) in scanned]
    ids = {r.company_id for r in found}
    companies = [
        c for c in await session.scalars(select(Company).order_by(Company.id)) if c.id in ids
    ]
    picked = watchlist.candidates(
        companies, found, await watchlist.recent_subjects(session, s, today), today
    )
    review_date = today + timedelta(days=s.watchlist_review_days)
    names = {c.id: c.trading_name or c.legal_name for c in companies}
    out = []
    for cand in picked:
        request = WatchlistIn(
            level=cand.level.value,
            action_plan=watchlist.PLAN_TEMPLATE,
            review_date=review_date,
            note=watchlist.SCAN_NOTE,
        )
        child = existing.get(cand.company_id) or await proposals.start_child(
            session,
            action=ActionType.PLACE_ON_WATCHLIST,
            target_id=cand.company_id,
            request=request,
            parent_run_id=ctx.run_id,
            user_id=ctx.user_id,
            actor_agent=SCAN,
        )
        if child is None:
            continue
        out.append(
            {
                "company_id": str(cand.company_id),
                "company_name": names[cand.company_id],
                "from_level": cand.from_level.value,
                "level": cand.level.value,
                "reason_ids": [str(r.id) for r in cand.reasons],
                "request": request.model_dump(mode="json"),
                "child_run_id": str(child.id),
            }
        )
    return out


SCAN_CARD = AgentCard(
    title="Portfolio scan",
    purpose=(
        "Checks the accounts its starter can see against fixed early-warning rules (balance "
        "drop, sustained utilisation, bounced cheques, licence or CR expiry, a covenant's latest "
        "test breached and not waived, out-of-date valuations) "
        "and starts one early-warning review per company with new signals, or open ones now high "
        "or critical that were never escalated, and a watchlist proposal for each account whose "
        "breached covenant test or long-open high alert puts it there. No model is involved."
    ),
    owner_role=Role.CREDIT_OFFICER,
    writes_without_approval=(
        "Creates early-warning signals and refreshes the metrics of open ones (rules, no model).",
        "Marks open expiry signals whose document is no longer in force.",
        "Records covenant test results on their test dates (rules, no model).",
        "Starts one early-warning review run per flagged company.",
        "Starts a watchlist proposal for an account with a breached covenant test or a high "
        "alert open too long (rules, no model); a credit officer approves it.",
    ),
    limitations=(
        "Rule thresholds are fixed configuration values, not tuned on outcomes.",
        "An RM's scan covers only their own accounts; cron, credit-officer and admin scans cover "
        "the bank.",
    ),
)


@register_graph(SCAN, card=SCAN_CARD, starts=(REVIEW, WATCH_AGENT))
def build_scan() -> StateGraph[Any]:
    g: StateGraph[Any] = StateGraph(ScanState)
    g.add_node("scan_portfolio", scan_portfolio)
    g.add_node("create_ews_records", create_ews_records)
    g.add_node("fan_out", fan_out)
    g.add_edge(START, "scan_portfolio")
    g.add_edge("scan_portfolio", "create_ews_records")
    g.add_edge("create_ews_records", "fan_out")
    g.add_edge("fan_out", END)
    return g


async def start_scan(session: AsyncSession, user_id: uuid.UUID | None) -> AgentRun:
    run = await runtime.create_run(session, agent_name=SCAN, user_id=user_id)
    await audit.record(
        session,
        action="agent.started",
        entity_type="agent_run",
        entity_id=run.id,
        payload={"agent": SCAN},
        actor_user_id=user_id,
    )
    return run


async def drive_scan(run_id: uuid.UUID) -> None:
    """Run the parent, then each child review in turn (each stops at its own approval)."""
    await runtime.execute(run_id, {})
    async with get_sessionmaker()() as session:
        parent = await session.get(AgentRun, run_id)
        assert parent is not None
        reviews = (parent.result or {}).get("reviews", [])
        watch = (parent.result or {}).get("watchlist_proposals", [])
    queued = [uuid.UUID(c["child_run_id"]) for c in (*reviews, *watch)]
    # The children wait their turn as RUNNING runs: keep them touched so the orphan sweep
    # (`runtime.fail_stale_runs`) doesn't take a queued child for one a stopped process left.
    async with runtime.keep_alive(queued):
        for r in reviews:
            await runtime.execute(
                uuid.UUID(r["child_run_id"]),
                {"company_id": r["company_id"], "signal_ids": r["signal_ids"]},
            )
        for w in watch:
            cid = uuid.UUID(w["company_id"])
            await runtime.execute(
                uuid.UUID(w["child_run_id"]),
                proposals.graph_input(
                    ActionType.PLACE_ON_WATCHLIST,
                    cid,
                    cid,
                    WatchlistIn.model_validate(w["request"]),
                ),
            )


# ---------------- child: review one company ----------------


class ReviewState(TypedDict, total=False):
    company_id: str
    signal_ids: list[str]
    context: dict[str, Any]
    analysis: dict[str, Any]
    draft: dict[str, Any]
    approvals: dict[str, dict[str, Any]]
    result: dict[str, Any]


class RootCause(BaseModel):
    summary: str = Field(min_length=20, max_length=1500)
    likely_causes: list[str] = Field(min_length=1, max_length=5)
    source_record_ids: list[uuid.UUID]


class OutreachDraft(BaseModel):
    email_subject: str = Field(min_length=3, max_length=255)
    email_body: str = Field(min_length=20, max_length=4000)
    call_task_title: str = Field(min_length=3, max_length=255)
    escalation_summary: str = Field(min_length=20, max_length=4000)
    source_record_ids: list[uuid.UUID]


# What each LLM call may see (app/agents/minimise.py). The contact's email is not among them: the
# outreach's to_address comes from state, never from the model.
_PEOPLE = ("relationship_manager", "contact.name")
_SIGNAL_FIELDS = ("signals[].id", "signals[].trigger", "signals[].severity", "signals[].metrics")
minimise.register(
    minimise.DataPolicy(
        task=f"{REVIEW}.root_cause",
        fields=("company.id", "company.name", "company.currency", *_SIGNAL_FIELDS),
        people=_PEOPLE,
        verbatim=("company.name",),
    )
)
minimise.register(
    minimise.DataPolicy(
        task=f"{REVIEW}.draft",
        fields=(
            "company.id",
            "company.name",
            "company.currency",
            "relationship_manager",
            "contact.name",
            "contact.title",
            *_SIGNAL_FIELDS,
            "analysis.summary",
            "analysis.likely_causes",
        ),
        people=_PEOPLE,
        verbatim=("company.name",),
    )
)


def _allowed(facts: dict[str, Any]) -> set[uuid.UUID]:
    ids = {uuid.UUID(facts["company"]["id"])}
    for sig in facts["signals"]:
        ids.add(uuid.UUID(sig["id"]))
        ids.update(uuid.UUID(i) for i in sig["metrics"].get("source_record_ids", []))
    return ids


async def load_signals(state: ReviewState) -> ReviewState:
    ctx = current()
    cid = uuid.UUID(state["company_id"])
    async with get_sessionmaker()() as session:
        company = await session.get(Company, cid)
        assert company is not None
        signals = list(
            await session.scalars(
                select(EarlyWarningSignal).where(
                    EarlyWarningSignal.id.in_([uuid.UUID(i) for i in state["signal_ids"]])
                )
            )
        )
        contact = await session.scalar(
            select(Contact)
            .where(Contact.company_id == cid)
            .order_by(Contact.is_primary.desc(), Contact.full_name)
            .limit(1)
        )
        rm = await session.get(User, company.rm_id) if company.rm_id else None
    facts = {
        "company": {
            "id": str(company.id),
            "name": company.trading_name or company.legal_name,
            "currency": company.currency,
        },
        "relationship_manager": rm.full_name if rm else None,
        "contact": (
            {"name": contact.full_name, "title": contact.title, "email": contact.email}
            if contact
            else None
        ),
        "signals": [
            {
                "id": str(s.id),
                "trigger": s.trigger.value,
                "severity": s.severity.value,
                "metrics": s.metrics,
            }
            for s in signals
        ],
    }
    ctx.tool("load_signals", {"company_id": state["company_id"]}, facts)
    return {"context": facts}


def render_root_cause(facts: dict[str, Any]) -> str:
    """The root-cause user prompt, from the minimised and masked facts."""
    return f"Signals and account facts (JSON): {prompts.to_json(facts)}"


def render_draft(facts: dict[str, Any]) -> str:
    """The draft user prompt, from the minimised and masked facts."""
    return f"Facts (JSON): {prompts.to_json(facts)}"


def root_cause_call(context: dict[str, Any]) -> LLMCall[RootCause]:
    """The root-cause LLM call (also run by the eval harness, `app.evals`)."""
    return LLMCall(
        task=f"{REVIEW}.root_cause",
        render=render_root_cause,
        schema=RootCause,
        facts=context,
        allowed_sources=_allowed(context),
    )


async def analyse_root_cause(state: ReviewState) -> ReviewState:
    ctx = current()
    out = await root_cause_call(state["context"]).run(ctx)
    async with get_sessionmaker()() as session:
        for sig in await session.scalars(
            select(EarlyWarningSignal).where(
                EarlyWarningSignal.id.in_([uuid.UUID(i) for i in state["signal_ids"]])
            )
        ):
            sig.root_cause_summary = out.summary
        await session.commit()
    return {"analysis": out.model_dump(mode="json")}


# The draft fields each route's proposal uses (propose_escalation / _outreach / _call); the
# guards check only these, so wording or figures in a field the route never shows can't fail or
# gate it.
ROUTE_FIELDS: dict[str, tuple[str, ...]] = {
    "escalation": ("escalation_summary", "call_task_title"),
    "outreach": ("email_subject", "email_body"),
    "call": ("call_task_title",),
}


def route_for(context: dict[str, Any]) -> str:
    """Which approval the review proposes: escalation, outreach (the email) or call."""
    if {s["severity"] for s in context["signals"]} & ESCALATE:
        return "escalation"
    contact = context["contact"]
    return "outreach" if contact and contact.get("email") else "call"


def draft_call(context: dict[str, Any], analysis: dict[str, Any]) -> LLMCall[OutreachDraft]:
    """The draft LLM call (also run by the eval harness, `app.evals`)."""
    return LLMCall(
        task=f"{REVIEW}.draft",
        render=render_draft,
        schema=OutreachDraft,
        facts={**context, "analysis": analysis},
        allowed_sources=_allowed(context),
        # Only the chosen route's fields reach a person: the email (and its client-language
        # check) only on the outreach route, the escalation summary only on the escalation one.
        shown_fields=ROUTE_FIELDS[route_for(context)],
    )


async def draft_outreach(state: ReviewState) -> ReviewState:
    ctx = current()
    out = await draft_call(state["context"], state["analysis"]).run(ctx)
    return {"draft": out.model_dump(mode="json")}


def choose_action(state: ReviewState) -> str:
    return f"propose_{route_for(state['context'])}"


def _rationale(state: dict[str, Any]) -> str:
    return str(state["analysis"]["summary"])[:2000]


def propose_escalation(state: dict[str, Any]) -> Proposal:
    return {
        "target_id": state["company_id"],
        "payload": {
            "company_id": state["company_id"],
            "signal_ids": state["signal_ids"],
            "summary": state["draft"]["escalation_summary"],
            "rm_task_title": state["draft"]["call_task_title"],
            "rationale": _rationale(state),
        },
    }


def propose_outreach(state: dict[str, Any]) -> Proposal:
    return {
        "target_id": state["company_id"],
        "payload": {
            "company_id": state["company_id"],
            "to_address": state["context"]["contact"]["email"],
            "subject": state["draft"]["email_subject"],
            "body": state["draft"]["email_body"],
        },
    }


def propose_call(state: dict[str, Any]) -> Proposal:
    return {
        "target_id": state["company_id"],
        "payload": {
            "company_id": state["company_id"],
            "title": state["draft"]["call_task_title"],
            "rationale": _rationale(state),
        },
    }


async def summarise(state: ReviewState) -> ReviewState:
    decided = {k: v.get("decision") for k, v in (state.get("approvals") or {}).items()}
    return {
        "result": {
            "company_id": state["company_id"],
            "signals": len(state["signal_ids"]),
            "root_cause": state["analysis"]["summary"],
            "decisions": decided,
        }
    }


REVIEW_CARD = AgentCard(
    title="Early-warning review",
    purpose=(
        "For one company flagged by the portfolio scan: explains the likely cause of its signals "
        "and drafts a follow-up. High or critical signals become an escalation to a credit "
        "officer; others a simulated email to the client contact, or a call task for the RM when "
        "there is no contact email."
    ),
    owner_role=Role.CREDIT_OFFICER,
    llm_tasks=(f"{REVIEW}.root_cause", f"{REVIEW}.draft"),
    proposes=(ActionType.ESCALATE_EWS, ActionType.SEND_EMAIL, ActionType.CREATE_TASK),
    writes_without_approval=(
        "Saves the model's root-cause summary on the reviewed signals before any approval, even "
        "when a guard raised a warning or the draft later fails; briefings for the account then "
        "show it to the model as the signals' root cause.",
    ),
    limitations=(
        "The root cause is the model's reading of the signal values it is given; it sees no other "
        "data about the company.",
        "client_language blocks a fixed list of internal terms; other unsuitable wording is left "
        "to the reviewer.",
        "Approved emails are saved to the outbox as SIMULATED; nothing is sent.",
    ),
)


@register_graph(REVIEW, card=REVIEW_CARD)
def build_review() -> StateGraph[Any]:
    g: StateGraph[Any] = StateGraph(ReviewState)
    g.add_node("load_signals", load_signals)
    g.add_node("analyse_root_cause", analyse_root_cause)
    g.add_node("draft_outreach", draft_outreach)
    g.add_node("summarise", summarise)
    steps = {
        "escalation": (ActionType.ESCALATE_EWS, propose_escalation),
        "outreach": (ActionType.SEND_EMAIL, propose_outreach),
        "call": (ActionType.CREATE_TASK, propose_call),
    }
    for name, (action, propose) in steps.items():
        add_approval_step(
            g, name=name, action=action, propose=propose, then="summarise", on_reject="summarise"
        )
    g.add_edge(START, "load_signals")
    g.add_edge("load_signals", "analyse_root_cause")
    g.add_edge("analyse_root_cause", "draft_outreach")
    g.add_conditional_edges(
        "draft_outreach", choose_action, ["propose_escalation", "propose_outreach", "propose_call"]
    )
    g.add_edge("summarise", END)
    return g


# ---------------- mock LLM output ----------------

_DOC_LABEL = {
    DocumentType.TRADE_LICENSE: "trade licence",
    DocumentType.CR_CERTIFICATE: "CR certificate",
}


_COLLATERAL_LABEL = {
    "REAL_ESTATE": "real-estate security",
    "ASSIGNMENT_OF_RECEIVABLES": "assignment of receivables",
}


def _sig_line(sig: dict[str, Any], currency: str) -> str:
    m = sig["metrics"]
    match sig["trigger"]:
        case "CASHFLOW_DROP":
            return (
                f"average bank balance fell {m['change_pct'].lstrip('-')}% between "
                f"{m['from_period']} and {m['to_period']} "
                f"({currency} {Decimal(m['from_balance']):,.2f} to "
                f"{Decimal(m['to_balance']):,.2f})"
            )
        case "UTILIZATION_SPIKE":
            return (
                f"the working-capital line has been above {m['threshold_pct']}% drawn for "
                f"{count(int(m['days_above']), 'day')} (latest {m['latest_utilization_pct']}%)"
            )
        case "BOUNCED_CHEQUES":
            return f"{count(int(m['count']), 'cheque')} bounced in the month to {m['period']}"
        case "DOC_EXPIRY":
            doc = _DOC_LABEL[DocumentType(m["document_type"])]
            on, days = m["expiry_date"], m["days_left"]
            if days > 0:
                return f"the {doc} expires on {on} (in {count(days, 'day')})"
            if days == 0:
                return f"the {doc} expires today ({on})"
            return f"the {doc} expired on {on} ({count(-days, 'day')} ago)"
        case "VALUATION_STALE":
            kind = _COLLATERAL_LABEL.get(m["collateral_type"], "collateral")
            if m["valuation_date"] is None:
                return f"the {kind} has no valuation date on file"
            return (
                f"the {kind} was last valued on {m['valuation_date']} "
                f"({count(int(m['age_days']), 'day')} ago; the limit is "
                f"{count(int(m['max_months']), 'month')})"
            )
        case _:
            test = f"{m['operator']} {m['threshold']}"
            return f"the {m['metric']} covenant ({test}) failed at {m['actual']}"


def _cite(facts: dict[str, Any]) -> list[uuid.UUID]:
    return sorted(_allowed(facts), key=str)


@mock_handler(f"{REVIEW}.root_cause")
def _mock_root_cause(facts: dict[str, Any]) -> RootCause:
    name = facts["company"]["name"]
    lines = [_sig_line(s, facts["company"]["currency"]) for s in facts["signals"]]
    causes = [TRIGGER_TEXT[EwsTrigger(s["trigger"])] for s in facts["signals"]]
    return RootCause(
        summary=(
            f"For {name}: " + "; ".join(lines) + ". Together these point to short-term liquidity "
            "pressure rather than a single event, but the figures alone can't show whether it is "
            "seasonal. A conversation with the client should come first."
        ),
        likely_causes=causes,
        source_record_ids=_cite(facts),
    )


@mock_handler(f"{REVIEW}.draft")
def _mock_draft(facts: dict[str, Any]) -> OutreachDraft:
    name = facts["company"]["name"]
    contact = (facts.get("contact") or {}).get("name") or "team"
    rm = facts.get("relationship_manager") or "your relationship manager"
    worst_sev = worst([Severity(s["severity"]) for s in facts["signals"]]).value.title()
    return OutreachDraft(
        email_subject=f"Catching up on {name}'s banking needs",
        email_body=(
            f"Dear {minimise.first_name(contact) if contact != 'team' else 'team'},\n\n"
            "I hope business is going well. I'd like to set up a short call this week to hear how "
            "trading has been recently and whether your current facilities still fit your "
            "needs.\n\n"
            f"Would Tuesday or Wednesday suit you?\n\nKind regards,\n{rm}"
        ),
        call_task_title=f"Call {name} about recent account activity",
        escalation_summary=(
            f"{worst_sev}-severity early-warning signals on {name}. "
            + facts["analysis"]["summary"]
            + " Recommend a credit review of current limits before any new drawdowns."
        ),
        source_record_ids=_cite(facts),
    )
