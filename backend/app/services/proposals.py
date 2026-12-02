"""Changes a person asks for, approved by a second person (SPEC 4.1, rule 1).

A person never inserts an ApprovalItem. They start a run of the `proposal` graph
(`app/agents/graphs/proposal.py`): it gathers the evidence with the code here, has the model draft
a rationale, and proposes the change through an ordinary approval step. The requester is the run's
`triggered_by_id`, so the item's `initiator_id`, and four-eyes keeps them from approving it.

Each action has a `ProposalSpec`: how to find the account, load and check the evidence (raising
`ProposalRefused` when the change makes no sense now), name the subject (one live run per
subject, `agent_runs.subject_key`) and build the payload. The route and the graph both call
`load`, so a request that went stale while the run started ends with nothing proposed.

Decisions (the target status here) come from the person or from this deterministic code. The
model writes only the rationale.
"""

import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.agents.actions import clear_target
from app.core.config import get_settings
from app.models import (
    AgentRun,
    ApprovalItem,
    BeneficialOwner,
    Company,
    Contact,
    CovenantTest,
    Document,
    EarlyWarningSignal,
    Facility,
    ScreeningResult,
    User,
)
from app.models.enums import (
    PRODUCT_LABEL,
    ActionType,
    AgentRunStatus,
    ApprovalStatus,
    CovenantTestStatus,
    DocumentType,
    EwsStatus,
    EwsTrigger,
    KybStatus,
    Role,
    ScreeningList,
    ScreeningResultStatus,
    ScreeningStatus,
    Severity,
    VerificationStatus,
    WatchStatus,
)
from app.schemas.agents import (
    ClearKybFlagIn,
    CovenantWaiverIn,
    PrepTaskRequest,
    ResolveScreeningHitIn,
    WatchlistExitIn,
    WatchlistIn,
)
from app.services import audit, covenants, renewals, screening, watchlist
from app.services.access import SCREENING_SUBJECT_PREFIX, account_or_404
from app.services.approvals import ROLE_NAMES, proposer_roles_for
from app.services.ews_rules import documents_in_force
from app.services.preconditions import last_flag_approval

AGENT = "proposal"
LIVE = (AgentRunStatus.RUNNING, AgentRunStatus.AWAITING_APPROVAL)

DOC_LABEL = {
    DocumentType.TRADE_LICENSE: "Trade licence",
    DocumentType.CR_CERTIFICATE: "CR certificate",
    DocumentType.FINANCIAL_STATEMENT: "Financial statement",
    DocumentType.BANK_STATEMENT: "Bank statement",
    DocumentType.TAX_RETURN: "Tax return",
    DocumentType.UBO_DECLARATION: "UBO declaration",
}

STATUS_LABEL = {
    KybStatus.VERIFIED: "Verified",
    KybStatus.PENDING_RENEWAL: "Pending renewal",
    KybStatus.FLAGGED: "Flagged",
}


class ProposalRefused(Exception):
    """The change makes no sense now (the account is not flagged, say). The message says why."""


@dataclass(frozen=True)
class Loaded:
    company: Company
    # Evidence for the model and the reviewer: {"action", "company", "items", "note"}, plus
    # "people" (names to mask in the note, never sent).
    evidence: dict[str, Any]
    # What deterministic code decided (the target status), for the payload.
    decided: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProposalSpec:
    action: ActionType
    request_model: type[BaseModel]
    # The account the target belongs to, or None if there is no such target.
    company_of: Callable[[AsyncSession, uuid.UUID], Awaitable[uuid.UUID | None]]
    # From the target, the request and what `load` found (the facility of a covenant test, say).
    subject_key: Callable[[uuid.UUID, BaseModel, Loaded], str]
    load: Callable[[AsyncSession, uuid.UUID, BaseModel, date], Awaitable[Loaded]]
    # From the graph state (evidence, decided, draft, request) to the action's payload.
    payload: Callable[[dict[str, Any]], dict[str, Any]]
    once_ever: bool = False


def today() -> date:
    return datetime.now(UTC).date()


def item(
    kind: str,
    label: str,
    value: str,
    *,
    id: uuid.UUID | None = None,
    on: date | None = None,
    person: str | None = None,
) -> dict[str, Any]:
    """One evidence item, its values already formatted by deterministic code."""
    return {
        "id": str(id) if id else None,
        "kind": kind,
        "label": label,
        "value": value[:500],
        "date": on.isoformat() if on else None,
        "person": person,
    }


async def _people(session: AsyncSession, company: Company) -> list[str]:
    """Names that may turn up in a free-text note: owners, contacts, the RM. Masked, not sent."""
    owners = await session.scalars(
        select(BeneficialOwner.full_name).where(BeneficialOwner.company_id == company.id)
    )
    contacts = await session.scalars(
        select(Contact.full_name).where(Contact.company_id == company.id)
    )
    staff = await session.scalars(select(User.full_name))
    return [*owners, *contacts, *staff]


# ---------- CLEAR_KYB_FLAG ----------


async def _company_itself(session: AsyncSession, target_id: uuid.UUID) -> uuid.UUID | None:
    return target_id if await session.get(Company, target_id) else None


def _kyb_subject(target_id: uuid.UUID, _: BaseModel, __: Loaded) -> str:
    return subject_key_for(ActionType.CLEAR_KYB_FLAG, company_id=target_id)


async def _load_kyb(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    company = await session.get(Company, target_id)
    if company is None:
        raise ProposalRefused("No such account")
    if company.kyb_status != KybStatus.FLAGGED:
        raise ProposalRefused("The account is not flagged")
    if await screening.has_confirmed_hit(session, company.id):
        raise ProposalRefused("An owner has a confirmed screening hit, so the flag stays")
    note = ClearKybFlagIn.model_validate(request.model_dump()).note
    items: list[dict[str, Any]] = []

    flag = await last_flag_approval(session, company.id)
    if flag is not None:
        flagged = flag.edited_payload or flag.proposed_payload
        on_day = flag.resolved_at.date() if flag.resolved_at else None
        items.append(
            item(
                "approval", "KYB flag reason", str(flagged.get("reason", "")), id=flag.id, on=on_day
            )
        )
    else:
        items.append(item("approval", "KYB flag reason", "No earlier flag approval on record"))

    docs = list(await session.scalars(select(Document).where(Document.company_id == company.id)))
    rejected = sorted(
        (d for d in docs if d.verification_status == VerificationStatus.REJECTED),
        key=lambda d: d.created_at,
    )
    if rejected:
        doc = rejected[-1]
        found = (doc.extracted_fields or {}).get("discrepancies") or []
        details = "; ".join(str(d.get("detail", "")) for d in found if isinstance(d, dict))
        items.append(
            item(
                "document",
                f"{DOC_LABEL[doc.doc_type]} rejected",
                details or doc.file_name,
                id=doc.id,
                on=doc.created_at.date() if doc.created_at else None,
            )
        )
    for doc_type, (expiry, doc) in sorted(documents_in_force(docs).items()):
        items.append(
            item(
                "document",
                f"{DOC_LABEL[doc_type]} in force",
                f"expires {expiry.isoformat()}",
                id=doc.id,
                on=expiry,
            )
        )
    items.append(await _screening_summary(session, company.id))
    target = await clear_target(session, company.id)
    items.append(item("status", "Status after clearing", STATUS_LABEL[target]))
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.CLEAR_KYB_FLAG.value,
            "company": {"id": str(company.id), "name": company.trading_name or company.legal_name},
            "items": items,
            "note": note,
            "people": await _people(session, company),
        },
        decided={
            "target_status": target.value,
            "flag_approval_id": str(flag.id) if flag else None,
        },
    )


def _kyb_payload(state: dict[str, Any]) -> dict[str, Any]:
    evidence = state["evidence"]
    return {
        "company_id": state["company_id"],
        "target_status": state["decided"]["target_status"],
        "flag_approval_id": state["decided"]["flag_approval_id"],
        "evidence": [
            {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in evidence["items"]
        ],
        "note": evidence["note"],
        "rationale": state["draft"]["summary"],
    }


async def _screening_summary(session: AsyncSession, company_id: uuid.UUID) -> dict[str, Any]:
    """Owner screening as counts only: the requester may be an RM, who sees statuses, not
    screening details."""
    owners = list(
        await session.scalars(
            select(BeneficialOwner).where(BeneficialOwner.company_id == company_id)
        )
    )
    open_owners = sum(
        1
        for o in owners
        if ScreeningStatus.HIT in (o.pep_status, o.sanctions_status)
        or ScreeningStatus.PENDING in (o.pep_status, o.sanctions_status)
    )
    value = (
        f"{len(owners) - open_owners} of {len(owners)} owners clear; {open_owners} open"
        if open_owners
        else f"all {len(owners)} owners clear"
    )
    return item("screening", "Owner screening", value)


# ---------- RESOLVE_SCREENING_HIT ----------

LIST_NAME = {ScreeningList.SANCTIONS: "Sanctions", ScreeningList.PEP: "PEP"}
DECISION_LABEL = {"TRUE_MATCH": "True match", "FALSE_POSITIVE": "False positive"}
COUNTRY_LABEL = {
    "same": "same as the list entry",
    "differs": "differs from the list entry",
    "unknown": "not known for both",
}


async def _result_company(session: AsyncSession, target_id: uuid.UUID) -> uuid.UUID | None:
    result = await session.get(ScreeningResult, target_id)
    return result.company_id if result else None


def _screening_subject(target_id: uuid.UUID, _: BaseModel, __: Loaded) -> str:
    return subject_key_for(ActionType.RESOLVE_SCREENING_HIT, result_id=target_id)


async def _load_screening(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    result = await session.get(ScreeningResult, target_id)
    if result is None:
        raise ProposalRefused("No such screening result")
    if result.status != ScreeningResultStatus.POSSIBLE_MATCH:
        raise ProposalRefused("This match has already been resolved")
    owner = await session.get(BeneficialOwner, result.owner_id)
    company = await session.get(Company, result.company_id)
    assert owner is not None and company is not None
    asked = ResolveScreeningHitIn.model_validate(request.model_dump())
    fields = result.matched_fields or {}
    pct = f"{owner.ownership_pct:.2f}"
    items = [
        item(
            "screening_result",
            f"{LIST_NAME[result.list_type]} list match",
            f"{result.entry_name} (entry {result.entry_id}), score {result.score:.2f} of 100",
            id=result.id,
            on=result.screened_at.date(),
            person=result.entry_name,
        ),
        item(
            "owner",
            "Owner",
            f"{owner.full_name}, {pct}% owner, nationality {owner.nationality or 'not on record'}",
            id=owner.id,
            person=owner.full_name,
        ),
        item(
            "screening",
            "Matched name",
            f"{fields.get('name', result.entry_name)} (name score {fields.get('name_score', '')})",
        ),
        item(
            "screening",
            "Nationality",
            COUNTRY_LABEL.get(str(fields.get("country")), "not known for both"),
        ),
        item("decision", "Decision asked for", DECISION_LABEL[asked.decision]),
    ]
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.RESOLVE_SCREENING_HIT.value,
            "company": {"id": str(company.id), "name": company.trading_name or company.legal_name},
            "items": items,
            "note": asked.note,
            "people": [owner.full_name, result.entry_name, *await _people(session, company)],
        },
        decided={
            "owner_id": str(owner.id),
            "result_id": str(result.id),
            "list_type": result.list_type.value,
            "entry_id": result.entry_id,
            "entry_name": result.entry_name,
            "score": f"{result.score:.2f}",
            "matched_fields": fields,
            "decision": asked.decision,
        },
    )


def _screening_payload(state: dict[str, Any]) -> dict[str, Any]:
    evidence, decided = state["evidence"], state["decided"]
    return {
        "company_id": state["company_id"],
        **decided,
        "evidence": [
            {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in evidence["items"]
        ],
        "note": evidence["note"],
        "rationale": state["draft"]["summary"],
    }


# ---------- REQUEST_COVENANT_WAIVER ----------


async def _test_company(session: AsyncSession, target_id: uuid.UUID) -> uuid.UUID | None:
    return await session.scalar(
        select(Facility.company_id)
        .join(CovenantTest, CovenantTest.facility_id == Facility.id)
        .where(CovenantTest.id == target_id)
    )


def _waiver_subject(_: uuid.UUID, __: BaseModel, loaded: Loaded) -> str:
    return subject_key_for(
        ActionType.REQUEST_COVENANT_WAIVER,
        facility_id=loaded.decided["facility_id"],
        covenant_key=loaded.decided["covenant_key"],
    )


async def _load_waiver(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    test = await session.get(CovenantTest, target_id)
    if test is None:
        raise ProposalRefused("No such covenant test")
    if test.status == CovenantTestStatus.WAIVED:
        raise ProposalRefused("This test is already waived")
    if test.status != CovenantTestStatus.BREACHED:
        raise ProposalRefused("This test did not breach, so there is nothing to waive")
    facility = await session.get(Facility, test.facility_id)
    assert facility is not None
    if (
        why := covenants.not_in_force_reason(facility, test.covenant_key, test.test_date)
    ) is not None:
        raise ProposalRefused(why)
    if (
        why := covenants.superseded_reason(await covenants.later_testable_test(session, test))
    ) is not None:
        raise ProposalRefused(why)
    waivers = await covenants.waivers_for(session, [facility.id])
    active = covenants.active_waiver(waivers, facility.id, test.covenant_key, on)
    if active is not None:
        raise ProposalRefused(
            f"A waiver of this covenant is in force until {active.valid_until.isoformat()}"
        )
    asked = CovenantWaiverIn.model_validate(request.model_dump())
    if asked.valid_until <= on:
        raise ProposalRefused("The waiver would end before it starts; choose a later date")
    company = await session.get(Company, facility.company_id)
    assert company is not None
    product = PRODUCT_LABEL[facility.product]
    items = [
        item(
            "covenant_test",
            f"Covenant test on {test.test_date.isoformat()}",
            covenants.describe(test),
            id=test.id,
            on=test.test_date,
        ),
        item(
            "facility",
            "Facility",
            f"{product[:1].upper()}{product[1:]}, limit {company.currency} "
            f"{facility.sanctioned_limit:,.2f}",
            id=facility.id,
        ),
    ]
    history = list(
        await session.scalars(
            select(CovenantTest)
            .where(
                CovenantTest.facility_id == facility.id,
                CovenantTest.covenant_key == test.covenant_key,
                CovenantTest.test_date < test.test_date,
                CovenantTest.status != CovenantTestStatus.NOT_TESTABLE,
            )
            .order_by(CovenantTest.test_date.desc())
            .limit(3)
        )
    )
    items.append(
        item(
            "covenant_test",
            "Earlier tests",
            "; ".join(f"{t.test_date.isoformat()}: {covenants.describe(t)}" for t in history)
            or "No earlier testable period on record",
        )
    )
    for sig in await session.scalars(
        select(EarlyWarningSignal).where(
            EarlyWarningSignal.company_id == company.id,
            EarlyWarningSignal.trigger == EwsTrigger.COVENANT_BREACH,
            EarlyWarningSignal.status != EwsStatus.RESOLVED,
        )
    ):
        if str(test.id) in (sig.metrics or {}).get("source_record_ids", []):
            items.append(
                item(
                    "signal",
                    "Open early-warning alert",
                    f"Covenant breach, {sig.severity.value.lower()}, {sig.status.value.lower()}",
                    id=sig.id,
                    on=sig.detected_at.date(),
                )
            )
    items.append(
        item("waiver", "Waiver asked until", asked.valid_until.isoformat(), on=asked.valid_until)
    )
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.REQUEST_COVENANT_WAIVER.value,
            "company": {"id": str(company.id), "name": company.trading_name or company.legal_name},
            "items": items,
            "note": asked.note,
            "people": await _people(session, company),
        },
        decided={
            "facility_id": str(facility.id),
            "covenant_test_id": str(test.id),
            "covenant_key": test.covenant_key,
            "test": {
                "test_date": test.test_date.isoformat(),
                "metric": test.metric,
                "operator": test.operator,
                "threshold": covenants.threshold_text(test.threshold),
                "value": None if test.value is None else str(test.value),
            },
            "valid_until": asked.valid_until.isoformat(),
        },
    )


def _waiver_payload(state: dict[str, Any]) -> dict[str, Any]:
    evidence, decided = state["evidence"], state["decided"]
    return {
        "company_id": state["company_id"],
        **decided,
        "evidence": [
            {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in evidence["items"]
        ],
        "note": evidence["note"],
        "rationale": state["draft"]["summary"],
    }


# ---------- PLACE_ON_WATCHLIST and REMOVE_FROM_WATCHLIST ----------

WATCH_REVIEW_MAX_DAYS = watchlist.REVIEW_MAX_DAYS


def _watch_subject(target_id: uuid.UUID, request: BaseModel, __: Loaded) -> str:
    level = WatchlistIn.model_validate(request.model_dump()).level
    return subject_key_for(ActionType.PLACE_ON_WATCHLIST, company_id=target_id, level=level)


def _watch_exit_subject(target_id: uuid.UUID, _: BaseModel, __: Loaded) -> str:
    return subject_key_for(ActionType.REMOVE_FROM_WATCHLIST, company_id=target_id)


def _level_item(company: Company) -> dict[str, Any]:
    level = watchlist.LEVEL_LABEL[company.watch_status]
    if company.watch_status == WatchStatus.STANDARD:
        return item("watchlist", "Current level", level)
    since = company.watch_since.isoformat() if company.watch_since else "an unrecorded date"
    review = (
        f"; review due {company.watch_review_date.isoformat()}" if company.watch_review_date else ""
    )
    return item("watchlist", "Current level", f"{level} since {since}{review}")


def _reason_item(r: watchlist.Reason) -> dict[str, Any]:
    return item(r.kind, r.label, r.value, id=r.id, on=r.on)


# The payload lists hold at most 20 evidence items (`actions.PlaceOnWatchlistPayload`,
# `RemoveFromWatchlistPayload`); the fixed items around the listed ones take up to 5, so at most
# this many listed reasons or open alerts go on the card, the last one a summary of the rest.
WATCH_LIST_MAX = 15
WATCH_REASON_IDS_MAX = 200  # `PlaceOnWatchlistPayload.reason_ids`
_SEVERITY_RANK = {Severity.CRITICAL: 0, Severity.HIGH: 1, Severity.MEDIUM: 2, Severity.LOW: 3}


def _bounded(
    entries: list[tuple[Severity, dict[str, Any]]], kind: str, noun: str
) -> list[dict[str, Any]]:
    """The evidence items, at most `WATCH_LIST_MAX`: when there are more, the most severe first
    (earlier ones first within a severity) and one summary item for the rest, so an account in
    the worst shape still gets a proposal rather than a payload that fails validation."""
    if len(entries) <= WATCH_LIST_MAX:
        return [e for _, e in entries]
    ranked = sorted(entries, key=lambda e: _SEVERITY_RANK.get(e[0], 9))  # stable
    kept = [e for _, e in ranked[: WATCH_LIST_MAX - 1]]
    rest = len(entries) - len(kept)
    return [*kept, item(kind, f"More {noun}", f"and {rest} more")]


async def _load_watch(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    company = await session.get(Company, target_id)
    if company is None:
        raise ProposalRefused("No such account")
    asked = WatchlistIn.model_validate(request.model_dump())
    level = WatchStatus(asked.level)
    if company.watch_status == level:
        raise ProposalRefused(f"The account is on {watchlist.LEVEL_LABEL[level]} already")
    if not on < asked.review_date <= on + timedelta(days=WATCH_REVIEW_MAX_DAYS):
        raise ProposalRefused("The next review must be after today and within a year")
    found = await watchlist.reasons(session, get_settings(), on, company.id)
    if asked.note == watchlist.SCAN_NOTE:
        _check_scan_rule(company, level, found, on)
    items = [_level_item(company)]
    items += _bounded([(r.severity, _reason_item(r)) for r in found], "watchlist", "reasons")
    if not found:
        items.append(
            item(
                "watchlist",
                "Reasons on record",
                "No breached covenant test and no high or critical alert open long enough",
            )
        )
    items.append(item("watchlist", "Level asked for", watchlist.LEVEL_LABEL[level]))
    items.append(item("watchlist", "Action plan", asked.action_plan))
    items.append(
        item("watchlist", "Next review", asked.review_date.isoformat(), on=asked.review_date)
    )
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.PLACE_ON_WATCHLIST.value,
            "company": {"id": str(company.id), "name": company.trading_name or company.legal_name},
            "items": items,
            "note": asked.note,
            "people": await _people(session, company),
        },
        decided={
            "from_level": company.watch_status.value,
            # A move that later came back stales it too (`watchlist.level_changed_since`).
            "level_change_seq": await watchlist.last_level_change(session, company.id),
            "level": level.value,
            "reason_ids": [str(r.id) for r in found][:WATCH_REASON_IDS_MAX],
            "action_plan": asked.action_plan,
            "review_date": asked.review_date.isoformat(),
            **_scan_premise(company, asked),
        },
    )


def _check_scan_rule(
    company: Company, level: WatchStatus, found: list[watchlist.Reason], on: date
) -> None:
    """A scan's entry stands only while the scan's rule still picks the account for that level.
    The scan checks the rule when it queues the child run, but the child runs (and reloads the
    account) only after every early-warning review, so the account may have moved in between: a
    watchlist review recorded (the review date no longer passed), every reason resolved or waived,
    or another entry approved (a REMEDIAL account the rule never moves). The payload's premise is
    read here, so it must be checked here, not trusted from when the scan decided."""
    rule = watchlist.proposed_level(company.watch_status, company.watch_review_date, found, on)
    if rule == level:
        return
    if not found:
        why = "nothing the scan found is still there (resolved or waived since)"
    elif rule is None and company.watch_status == WatchStatus.WATCH:
        due = company.watch_review_date
        why = f"its next review ({due.isoformat() if due else 'unset'}) has not passed"
    elif rule is None:
        why = f"it does not move an account on {watchlist.LEVEL_LABEL[company.watch_status]}"
    else:
        why = f"it now picks {watchlist.LEVEL_LABEL[rule]}"
    raise ProposalRefused(
        f"The portfolio scan's rule no longer picks this account for "
        f"{watchlist.LEVEL_LABEL[level]}: {why}"
    )


def _listed(entries: list[str], limit: int = 500) -> str:
    """`entries` joined with semicolons, as many as fit in an evidence value (`limit`
    characters), then how many more there were."""
    out: list[str] = []
    for i, e in enumerate(entries):
        rest = len(entries) - i - 1
        tail = f"; and {rest} more" if rest else ""
        if len("; ".join([*out, e]) + tail) > limit:
            # The previous round checked that this fits.
            return f"{'; '.join(out)}; and {len(entries) - i} more" if out else f"{len(entries)}"
        out.append(e)
    return "; ".join(out)


def _scan_premise(company: Company, asked: WatchlistIn) -> dict[str, Any]:
    """What a portfolio scan's entry rests on, for `watchlist.scan_entry_stale` at approve and
    apply time: the account's review date when it was proposed (a WATCH account is escalated only
    because that date passed, so a review recorded since moves it and the escalation is stale).
    The scan's entries carry its fixed note; a person's request keeps no premise."""
    if asked.note != watchlist.SCAN_NOTE:
        return {}
    review = company.watch_review_date
    return {"scan": True, "premise_review_date": review.isoformat() if review else None}


async def _load_watch_exit(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    company = await session.get(Company, target_id)
    if company is None:
        raise ProposalRefused("No such account")
    blockers = await watchlist.exit_blockers(session, company)
    if blockers:
        raise ProposalRefused("; ".join(blockers))
    asked = WatchlistExitIn.model_validate(request.model_dump())
    lesser = list(
        await session.scalars(
            select(EarlyWarningSignal)
            .where(
                EarlyWarningSignal.company_id == company.id,
                EarlyWarningSignal.status != EwsStatus.RESOLVED,
                EarlyWarningSignal.severity.in_([Severity.LOW, Severity.MEDIUM]),
            )
            .order_by(EarlyWarningSignal.detected_at)
        )
    )
    open_items = _bounded(
        [
            (
                sig.severity,
                item(
                    "signal",
                    f"{watchlist.TRIGGER_LABEL[sig.trigger]} alert",
                    f"{sig.severity.value.lower()}, {sig.status.value.lower()}",
                    id=sig.id,
                    on=sig.detected_at.date(),
                ),
            )
            for sig in lesser
        ],
        "signal",
        "open alerts",
    )
    # Serious alerts closed while the account was on the watchlist: no open one may block the
    # removal, so the reviewer sees who closed them and when.
    closed_rows = (
        await session.execute(
            select(EarlyWarningSignal, User.full_name)
            .outerjoin(User, User.id == EarlyWarningSignal.resolved_by_id)
            .where(
                EarlyWarningSignal.company_id == company.id,
                EarlyWarningSignal.status == EwsStatus.RESOLVED,
                EarlyWarningSignal.severity.in_(watchlist.SERIOUS),
                *(
                    [
                        EarlyWarningSignal.resolved_at
                        >= datetime.combine(company.watch_since, datetime.min.time(), UTC)
                    ]
                    if company.watch_since
                    else []
                ),
            )
            .order_by(EarlyWarningSignal.resolved_at, EarlyWarningSignal.id)
        )
    ).all()
    closed = [
        f"{watchlist.TRIGGER_LABEL[sig.trigger]} ({sig.severity.value.lower()}) on "
        f"{sig.resolved_at.date().isoformat() if sig.resolved_at else 'no date'} by "
        f"{resolver or 'nobody on record'}"
        for sig, resolver in closed_rows
    ]
    items = [_level_item(company)]
    if company.watch_plan:
        items.append(item("watchlist", "Action plan", company.watch_plan))
    items.append(item("signal", "High or critical alerts open", "none"))
    # One item, so the evidence stays within its 20 items however many there were.
    items.append(
        item(
            "signal",
            "High or critical alerts resolved while on the watchlist",
            _listed(closed) if closed else "none",
        )
    )
    items.append(item("covenant_test", "Breached covenant tests not waived", "none"))
    items += open_items or [item("signal", "Other open alerts", "none")]
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.REMOVE_FROM_WATCHLIST.value,
            "company": {"id": str(company.id), "name": company.trading_name or company.legal_name},
            "items": items,
            "note": asked.note,
            "people": [
                *await _people(session, company),
                *sorted({r for _, r in closed_rows if r}),
            ],
        },
        decided={
            "from_level": company.watch_status.value,
            "level_change_seq": await watchlist.last_level_change(session, company.id),
            "open_items": [
                {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in open_items
            ],
        },
    )


def _watch_payload(state: dict[str, Any]) -> dict[str, Any]:
    evidence, decided = state["evidence"], state["decided"]
    return {
        "company_id": state["company_id"],
        **decided,
        "evidence": [
            {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in evidence["items"]
        ],
        "note": evidence["note"],
        "rationale": state["draft"]["summary"],
    }


# ---------- CREATE_TASK: renewal and annual-review preparation ----------


async def _facility_or_company(session: AsyncSession, target_id: uuid.UUID) -> uuid.UUID | None:
    """A maturity task's target is the facility, an annual-review task's the account."""
    facility_company = await session.scalar(
        select(Facility.company_id).where(Facility.id == target_id)
    )
    return facility_company or await _company_itself(session, target_id)


def _task_subject(_: uuid.UUID, __: BaseModel, loaded: Loaded) -> str:
    return subject_key_for(
        ActionType.CREATE_TASK,
        kind=loaded.decided["kind"],
        target_id=loaded.decided["target_id"],
        due_on=date.fromisoformat(loaded.decided["due_on"]),
    )


async def _load_task(
    session: AsyncSession, target_id: uuid.UUID, request: BaseModel, on: date
) -> Loaded:
    asked = PrepTaskRequest.model_validate(request.model_dump())
    s = get_settings()
    if asked.kind == renewals.MATURITY:
        facility = await session.get(Facility, target_id)
        if facility is None:
            raise ProposalRefused("No such facility")
        company = await session.get(Company, facility.company_id)
        assert company is not None
        found = await renewals.due_items(session, [company], on, s)
        due = next((i for i in found if i.facility_id == facility.id), None)
        if due is None:
            raise ProposalRefused(
                f"The facility does not mature within {s.renewal_window_days} days"
            )
    else:
        maybe = await session.get(Company, target_id)
        if maybe is None:
            raise ProposalRefused("No such account")
        company = maybe
        found = renewals.reviews_due([company], [], {}, on, s)
        due = next((i for i in found if i.kind == renewals.ANNUAL_REVIEW), None)
        if due is None:
            raise ProposalRefused(
                f"The annual credit review is not due within {s.credit_review_window_days} days"
            )
    items: list[dict[str, Any]] = []
    if due.kind == renewals.MATURITY:
        facility = await session.get(Facility, due.target_id)
        assert facility is not None
        items.append(
            item(
                "facility",
                "Facility",
                f"{renewals.product_label(facility.product)}, limit {company.currency} "
                f"{facility.sanctioned_limit:,.2f}, drawn {company.currency} "
                f"{facility.utilized_amount:,.2f}",
                id=facility.id,
            )
        )
        items.append(
            item("facility", "Matures", renewals.when_text(due.due_date, on), on=due.due_date)
        )
        if due.open_renewal_deal_id:
            items.append(item("deal", "Renewal deal", "already open", id=due.open_renewal_deal_id))
    else:
        items.append(
            item(
                "company",
                "Annual credit review",
                renewals.when_text(due.due_date, on),
                on=due.due_date,
            )
        )
        facilities = list(
            await session.scalars(select(Facility).where(Facility.company_id == company.id))
        )
        total = sum((f.sanctioned_limit for f in facilities), start=Decimal(0))
        items.append(
            item(
                "facility",
                "Facilities",
                f"{len(facilities)}, total limit {company.currency} {total:,.2f}",
            )
        )
    items.append(item("company", "KYB status", STATUS_LABEL[company.kyb_status]))
    items.append(item("watchlist", "Credit watch", watchlist.LEVEL_LABEL[company.watch_status]))
    open_alerts = len(
        list(
            await session.scalars(
                select(EarlyWarningSignal.id).where(
                    EarlyWarningSignal.company_id == company.id,
                    EarlyWarningSignal.status != EwsStatus.RESOLVED,
                )
            )
        )
    )
    items.append(item("signal", "Open early-warning alerts", str(open_alerts)))
    title = renewals.task_title(due)
    task_due = renewals.task_due(due, on)
    items.append(item("task", "Task to open", f"{title}; due {task_due.isoformat()}"))
    return Loaded(
        company=company,
        evidence={
            "action": ActionType.CREATE_TASK.value,
            "company": {"id": str(company.id), "name": renewals.name_of(company)},
            "items": items,
            "note": asked.note,
            "people": await _people(session, company),
        },
        decided={
            "kind": due.kind,
            "target_id": str(due.target_id),
            "facility_id": str(due.facility_id) if due.facility_id else None,
            "due_on": due.due_date.isoformat(),
            "title": title,
            "due_date": task_due.isoformat(),
            "assignee_id": str(company.rm_id) if company.rm_id else None,
        },
    )


def _task_payload(state: dict[str, Any]) -> dict[str, Any]:
    evidence, decided = state["evidence"], state["decided"]
    return {
        "company_id": state["company_id"],
        "title": decided["title"],
        "due_date": decided["due_date"],
        "assignee_id": decided["assignee_id"],
        "rationale": state["draft"]["summary"],
        "kind": decided["kind"],
        "facility_id": decided["facility_id"],
        "due_on": decided["due_on"],
        "evidence": [
            {k: i[k] for k in ("id", "kind", "label", "value", "date")} for i in evidence["items"]
        ],
        "note": evidence["note"],
    }


SPECS: dict[ActionType, ProposalSpec] = {
    ActionType.CLEAR_KYB_FLAG: ProposalSpec(
        action=ActionType.CLEAR_KYB_FLAG,
        request_model=ClearKybFlagIn,
        company_of=_company_itself,
        subject_key=_kyb_subject,
        load=_load_kyb,
        payload=_kyb_payload,
    ),
    ActionType.RESOLVE_SCREENING_HIT: ProposalSpec(
        action=ActionType.RESOLVE_SCREENING_HIT,
        request_model=ResolveScreeningHitIn,
        company_of=_result_company,
        subject_key=_screening_subject,
        load=_load_screening,
        payload=_screening_payload,
    ),
    ActionType.REQUEST_COVENANT_WAIVER: ProposalSpec(
        action=ActionType.REQUEST_COVENANT_WAIVER,
        request_model=CovenantWaiverIn,
        company_of=_test_company,
        subject_key=_waiver_subject,
        load=_load_waiver,
        payload=_waiver_payload,
    ),
    ActionType.PLACE_ON_WATCHLIST: ProposalSpec(
        action=ActionType.PLACE_ON_WATCHLIST,
        request_model=WatchlistIn,
        company_of=_company_itself,
        subject_key=_watch_subject,
        load=_load_watch,
        payload=_watch_payload,
    ),
    ActionType.REMOVE_FROM_WATCHLIST: ProposalSpec(
        action=ActionType.REMOVE_FROM_WATCHLIST,
        request_model=WatchlistExitIn,
        company_of=_company_itself,
        subject_key=_watch_exit_subject,
        load=_load_watch_exit,
        payload=_watch_payload,
    ),
    ActionType.CREATE_TASK: ProposalSpec(
        action=ActionType.CREATE_TASK,
        request_model=PrepTaskRequest,
        company_of=_facility_or_company,
        subject_key=_task_subject,
        load=_load_task,
        payload=_task_payload,
        once_ever=True,
    ),
}

# The prefix of each action's subject key, so a live run's action can be read from its key.
# `screening:` runs are hidden from RMs (`access.visible_runs`), so keep that prefix in step.
SUBJECT_PREFIX: dict[ActionType, str] = {
    ActionType.CLEAR_KYB_FLAG: "kyb_flag",
    ActionType.RESOLVE_SCREENING_HIT: SCREENING_SUBJECT_PREFIX,
    ActionType.REQUEST_COVENANT_WAIVER: "waiver",
    ActionType.PLACE_ON_WATCHLIST: watchlist.SUBJECT_PREFIX,
    ActionType.REMOVE_FROM_WATCHLIST: "watch_exit",
    ActionType.CREATE_TASK: renewals.SUBJECT_PREFIX[renewals.MATURITY],
}
# Keys of actions with more than one prefix (an annual-review task is a CREATE_TASK too).
EXTRA_PREFIX: dict[str, ActionType] = {
    renewals.SUBJECT_PREFIX[renewals.ANNUAL_REVIEW]: ActionType.CREATE_TASK,
}


def who_may_ask(roles: Iterable[Role]) -> str:
    """The people who may ask, as a 403 names them: only the account's own RM is tied to the
    account; the other roles (admin aside, who may always) are any holder of the role."""
    roles = set(roles)
    others = [f"a {n}" for n in sorted(ROLE_NAMES[r] for r in roles - {Role.ADMIN, Role.RM})]
    rm = ["the account's relationship manager"] if Role.RM in roles else []
    return " or ".join([*rm, *others]) or "an admin"


def subject_key_for(action: ActionType, **ids: Any) -> str:
    """The one place subject keys are built (formats in CLAUDE.md)."""
    if action == ActionType.CLEAR_KYB_FLAG:
        return f"{SUBJECT_PREFIX[action]}:{ids['company_id']}"
    if action == ActionType.RESOLVE_SCREENING_HIT:
        return f"{SUBJECT_PREFIX[action]}:{ids['result_id']}"
    if action == ActionType.REQUEST_COVENANT_WAIVER:
        return f"{SUBJECT_PREFIX[action]}:{ids['facility_id']}:{ids['covenant_key']}"
    if action == ActionType.PLACE_ON_WATCHLIST:
        return watchlist.subject_key(ids["company_id"], ids["level"])
    if action == ActionType.REMOVE_FROM_WATCHLIST:
        return f"{SUBJECT_PREFIX[action]}:{ids['company_id']}"
    if action == ActionType.CREATE_TASK:
        return renewals.subject_key(ids["kind"], ids["target_id"], ids["due_on"])
    raise LookupError(f"No subject key for {action.value}")


def action_for_subject(subject_key: str) -> ActionType | None:
    prefix = subject_key.split(":", 1)[0]
    found = next((a for a, p in SUBJECT_PREFIX.items() if p == prefix), None)
    return found or EXTRA_PREFIX.get(prefix)


async def ever_proposed(
    session: AsyncSession, subject_key: str, since: datetime | None = None
) -> datetime | None:
    """When a proposal run about `subject_key` that did not fail was first started (since
    `since`, when given), or None if there was none."""
    stmt = select(AgentRun.created_at).where(
        AgentRun.agent_name == AGENT,
        AgentRun.subject_key == subject_key,
        AgentRun.status != AgentRunStatus.FAILED,
    )
    if since is not None:
        stmt = stmt.where(AgentRun.created_at >= since)
    return await session.scalar(stmt.order_by(AgentRun.created_at).limit(1))


def may_propose(user: User, action: ActionType, company: Company) -> bool:
    """Whether `user` may ask for `action` on `company` (an RM only on an account they hold)."""
    roles = proposer_roles_for(action)
    if user.role not in roles:
        return False
    return user.role != Role.RM or company.rm_id == user.id


NOT_FOUND = "Not found"


async def start(
    session: AsyncSession,
    user: User,
    action: ActionType,
    target_id: uuid.UUID,
    request: BaseModel,
) -> AgentRun:
    """Check and record the request and start the run (the caller runs the graph and commits).

    404 for a target on an account the user can't see, 403 for a role that may not ask, 409 when
    the change makes no sense now or is already waiting, 503 while the agent is paused."""
    spec = SPECS[action]
    company_id = await spec.company_of(session, target_id)
    # A target on a hidden account answers exactly like one that doesn't exist.
    if company_id is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_FOUND)
    company = await account_or_404(session, company_id, user, NOT_FOUND)
    if not may_propose(user, action, company):
        roles = proposer_roles_for(action)
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, f"Needs {who_may_ask(roles)} to ask for this."
        )
    try:
        loaded = await spec.load(session, target_id, request, today())
    except ProposalRefused as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    key = spec.subject_key(target_id, request, loaded)
    # An orphaned run (the process stopped mid-run) would hold the subject for ever.
    await runtime.fail_stale_runs(session, subject_key=key)
    if spec.once_ever and (when := await ever_proposed(session, key)):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Already proposed on {when.date()}")
    run = await runtime.create_run(
        session, agent_name=AGENT, user_id=user.id, company_id=company.id, subject_key=key
    )
    fields = request.model_dump(mode="json")
    await audit.record(
        session,
        action="proposal.requested",
        entity_type="agent_run",
        entity_id=run.id,
        payload={
            "action": action.value,
            "target_id": str(target_id),
            "subject_key": key,
            **fields,
        },
        actor_user_id=user.id,
    )
    await audit.record(
        session,
        action="agent.started",
        entity_type="agent_run",
        entity_id=run.id,
        payload={"agent": AGENT, "company_id": str(company.id), "action": action.value},
        actor_user_id=user.id,
    )
    return run


async def start_child(
    session: AsyncSession,
    *,
    action: ActionType,
    target_id: uuid.UUID,
    request: BaseModel,
    parent_run_id: uuid.UUID,
    user_id: uuid.UUID | None,
    actor_agent: str,
) -> AgentRun | None:
    """Start a proposal for a graph that asks for a change (the portfolio scan's watchlist entry).
    The parent already checked the kill switch for `proposal`. The person who started the parent
    (None for cron) is the initiator, so four-eyes keeps them from approving it. None when the
    change makes no sense now or one about the same subject is already waiting."""
    spec = SPECS[action]
    try:
        loaded = await spec.load(session, target_id, request, today())
    except ProposalRefused:
        return None
    key = spec.subject_key(target_id, request, loaded)
    await runtime.fail_stale_runs(session, subject_key=key)
    try:
        run = await runtime.create_run(
            session,
            agent_name=AGENT,
            user_id=user_id,
            company_id=loaded.company.id,
            parent_run_id=parent_run_id,
            parent_checked=True,
            subject_key=key,
        )
    except runtime.ProposalInFlight:
        return None
    await audit.record(
        session,
        action="proposal.requested",
        entity_type="agent_run",
        entity_id=run.id,
        payload={
            "action": action.value,
            "target_id": str(target_id),
            "subject_key": key,
            "parent_run_id": str(parent_run_id),
            **request.model_dump(mode="json"),
        },
        actor_agent=actor_agent,
        actor_user_id=user_id,
    )
    return run


async def start_system(
    session: AsyncSession,
    *,
    action: ActionType,
    target_id: uuid.UUID,
    request: BaseModel,
    actor_agent: str,
) -> AgentRun | None:
    """Start a proposal no person asked for (the renewals job): no initiator, so any eligible
    reviewer may approve it. Checks the kill switch (raises `AgentPaused`). None when the change
    makes no sense now, was asked for before (a once-ever subject) or is already waiting."""
    spec = SPECS[action]
    try:
        loaded = await spec.load(session, target_id, request, today())
    except ProposalRefused:
        return None
    key = spec.subject_key(target_id, request, loaded)
    await runtime.fail_stale_runs(session, subject_key=key)
    if spec.once_ever and await ever_proposed(session, key):
        return None
    try:
        run = await runtime.create_run(
            session, agent_name=AGENT, user_id=None, company_id=loaded.company.id, subject_key=key
        )
    except runtime.ProposalInFlight:
        return None
    await audit.record(
        session,
        action="proposal.requested",
        entity_type="agent_run",
        entity_id=run.id,
        payload={
            "action": action.value,
            "target_id": str(target_id),
            "subject_key": key,
            **request.model_dump(mode="json"),
        },
        actor_agent=actor_agent,
    )
    await audit.record(
        session,
        action="agent.started",
        entity_type="agent_run",
        entity_id=run.id,
        payload={"agent": AGENT, "company_id": str(loaded.company.id), "action": action.value},
        actor_agent=actor_agent,
    )
    return run


async def company_name(session: AsyncSession, company_id: uuid.UUID) -> str | None:
    company = await session.get(Company, company_id)
    return (company.trading_name or company.legal_name) if company else None


def graph_input(
    action: ActionType, target_id: uuid.UUID, company_id: uuid.UUID, request: BaseModel
) -> dict[str, Any]:
    return {
        "action": action.value,
        "target_id": str(target_id),
        "company_id": str(company_id),
        "request": request.model_dump(mode="json"),
    }


async def open_proposals(
    session: AsyncSession, runs_filter: Any, company_id: uuid.UUID
) -> list[dict[str, Any]]:
    """Live proposal runs on an account, with their pending approval item if they have one."""
    rows = await session.execute(
        select(AgentRun.id, AgentRun.subject_key, ApprovalItem.id)
        .outerjoin(
            ApprovalItem,
            (ApprovalItem.agent_run_id == AgentRun.id)
            & (ApprovalItem.status == ApprovalStatus.PENDING),
        )
        .where(
            AgentRun.company_id == company_id,
            AgentRun.agent_name == AGENT,
            AgentRun.subject_key.is_not(None),
            AgentRun.status.in_(LIVE),
            # Not one a stopped process left RUNNING: no approval is coming, and the Ask button
            # must show so the next `start` sweeps it.
            runtime.not_orphaned(),
            runs_filter,
        )
        .order_by(AgentRun.created_at)
    )
    out = []
    for run_id, key, approval_id in rows.all():
        action = action_for_subject(key or "")
        if action is not None:
            out.append(
                {"action": action, "subject_key": key, "run_id": run_id, "approval_id": approval_id}
            )
    return out
