"""Deterministic output guards (SPEC 4.1, rules 3 to 5): ungrounded figures, internal wording in
client text and KYB values that aren't in the document, and the reviewer's acknowledgement."""

import uuid
from datetime import date, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import guards, llm, prompts, runtime
from app.agents.graphs import cam, ews, kyb
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.models import (
    AgentRun,
    ApprovalItem,
    AuditEvent,
    BeneficialOwner,
    Company,
    Document,
    EarlyWarningSignal,
)
from app.models.base import utcnow
from app.models.enums import AgentRunStatus, DocumentType, EwsTrigger, ScreeningStatus, Severity
from app.services.kyb import ExtractedFields, reconcile
from tests.conftest import login

OASIS_DEAL = sid("deal", "oasis-clinics")  # working capital, in underwriting
OASIS_OWNER = sid("owner", "oasis-clinics", 0)  # seeded as a possible sanctions match
FALCON = sid("company", "falcon-steel")


# ---------- number grounding ----------


def _ungrounded(text: str, facts: Any) -> list[str]:
    return [f.span for f in guards.number_grounding({"body": text}, facts).findings]


@pytest.mark.parametrize(
    ("prose", "facts"),
    [
        ("Revenue of BHD 1,234,567.00 this year.", {"revenue": "1234567"}),
        ("Revenue of 1234567.", {"revenue": D("1234567.00")}),
        ("Lines are 12.5% drawn.", {"utilisation": "0.125"}),
        ("A ratio of 0.125.", {"utilisation_pct": 12.5}),
        ("Requests BHD 1.2M.", {"amount": "1234567.89"}),
        ("Requests BHD 250K, about 0.25 million.", {"amount": 250000}),
        ("DSCR of 1.24x.", {"dscr": "1.2449"}),
        ("The balance fell 23.5%.", {"change_pct": "-23.5"}),
        ("3 cheques bounced.", {"bounced": ["a", "b", "c"]}),  # counting records given
        ("Utilisation is 92% (see the note).", {"note": "latest utilisation 92% drawn"}),
    ],
)
def test_figures_match_the_facts_whatever_their_format(prose: str, facts: Any) -> None:
    assert _ungrounded(prose, facts) == []


def test_dates_years_list_markers_ordinals_and_ids_are_not_figures() -> None:
    prose = (
        "1. Expires on 2027-03-01 (30/11/2026, 5 March 2027, Nov 2026) in FY 2026.\n"
        "(2) The 3rd review in Q3 cited 5d0c7a52-3f0e-4b51-8f6a-0c2b9a7e1d34."
    )
    assert _ungrounded(prose, {}) == []


@pytest.mark.parametrize(
    ("prose", "facts", "span"),
    [
        ("Revenue will reach BHD 9,876,543.", {"revenue": "1234567"}, "BHD 9,876,543"),
        ("Requests BHD 1.3M.", {"amount": "1234567"}, "BHD 1.3M"),  # outside 1.25M-1.35M
        ("DSCR of 1.25x.", {"dscr": "1.2449"}, "1.25x"),  # 1.2449 shows as 1.24
        ("Margins of 40%.", {"margin": "0.38"}, "40%"),
        ("Growth of 7 per cent in 2 quarters.", {"growth": "7"}, "2"),
    ],
)
def test_a_figure_the_model_was_not_given_is_a_warning(prose: str, facts: Any, span: str) -> None:
    result = guards.number_grounding({"body": prose}, facts)
    assert not result.passed and result.blocking is False
    assert [f.span for f in result.findings] == [span]
    assert result.findings[0].field == "body"


@pytest.mark.parametrize(
    ("prose", "facts", "span"),
    [
        # An amount is never 100 times a fact (only % against a fraction is).
        ("Exposure is AED 1.2 million.", {"exposure": 12000}, "AED 1.2 million"),
        ("Exposure is AED 120.", {"exposure": "1.2"}, "AED 120"),
        ("Up to 200 cheques.", {"alerts": ["a", "b"]}, "200"),  # a list of 2 isn't 200
        ("Utilisation of 9200%.", {"utilisation_pct": "92"}, "9200%"),
        # Dates, list markers and years don't hide figures that aren't one of those.
        ("These 12 may lapse.", {"x": 1}, "12"),
        ("There were bounced cheques (14) this month.", {"x": 1}, "14"),
        ("A limit of 2000 cheques.", {"x": 1}, "2000"),
        ("2000 cheques bounced.", {"x": 1}, "2000"),
        # A decimal is never read as its integer part, so it can't be grounded by one.
        ("Revenue of AED 4.5mn.", {"revenue": 4}, "AED 4.5mn"),
    ],
)
def test_magnitude_and_hidden_figures_are_warnings(prose: str, facts: Any, span: str) -> None:
    assert _ungrounded(prose, facts) == [span]


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("AED 4.5mn", D(4_500_000)),
        ("AED 4.5MN", D(4_500_000)),
        ("AED 4.5 mn", D(4_500_000)),
        ("AED 1.5BN", D(1_500_000_000)),
        ("AED 1.5bn", D(1_500_000_000)),
        ("AED 1.5 Million", D(1_500_000)),
        ("AED 2 Billion", D(2_000_000_000)),
        ("AED 250 Thousand", D(250_000)),
        ("AED 3.2M", D(3_200_000)),
        ("AED 40 k", D(40_000)),
        ("12.5pp", D("12.5")),
        ("1.24x", D("1.24")),
    ],
)
def test_multiplier_suffixes_in_any_case(text: str, value: D) -> None:
    assert [f.value for f in guards.figures(text)] == [value]


def test_figures_in_year_context_or_after_a_list_separator_are_not_checked() -> None:
    prose = (
        "Causes: (1) a seasonal dip, (2) late payers. Since 2024 and in 2025 the balance fell; "
        "by the end of 2026 it should recover. The May 2027 review."
    )
    assert _ungrounded(prose, {}) == []


@pytest.mark.parametrize(
    "prose",
    [
        "Revenue for 2026 was BHD 125,000.",
        "As of 2026, revenue was BHD 125,000.",
        "For the first half of 2026 revenue held up.",
        "Year-end 2026 balances held up.",
        "The 2026 figures show BHD 125,000 of revenue.",
        "In 2026 revenue softened.",
        "Revenue YTD 2026 is BHD 125,000.",
        "Under CBB 2025 rules the line stays open.",
    ],
)
def test_years_in_ordinary_prose_are_grounded_by_the_dates_given(prose: str) -> None:
    facts = {"period_end": "2026-12-31", "revenue": "125000", "rules_from": date(2025, 1, 1)}
    assert _ungrounded(prose, facts) == []


def test_a_year_no_date_supplies_needs_year_context() -> None:
    facts = {"period_end": "2026-12-31"}
    assert D(2026) in guards.fact_values(facts) and D(12) not in guards.fact_values(facts)
    # Year context and an acronym before it still make a bare year a year without any fact.
    prose = "Revenue for 2024 was flat. YTD 2024 is flat. Under CBB 2024 rules it stays."
    assert _ungrounded(prose, {}) == []
    # Without year context or a date in the facts, a year-sized figure is checked.
    assert _ungrounded("Revenue 2024 balances were flat.", {}) == ["2024"]
    assert _ungrounded("Revenue 2024 balances were flat.", facts) == ["2024"]
    # "of" alone is not year context: a count stays a figure.
    assert _ungrounded("A total of 2000 was bounced.", {}) == ["2000"]


@pytest.mark.parametrize(
    ("text", "span", "value"),
    [
        ("Revenue BD125,000.", "BD125,000", D(125000)),
        ("Revenue BD 12,600.", "BD 12,600", D(12600)),
        ("Revenue BD125k.", "BD125k", D(125000)),
        ("Revenue BHD125,000.", "BHD125,000", D(125000)),
        ("Ahmed Ali,40%", "40%", D(40)),
        ("Revenue,1,250,000", "1,250,000", D(1250000)),
        ("Revenue YTD 2026 is high", "2026", D(2026)),
        ("under CBB 2025 rules", "2025", D(2025)),
    ],
)
def test_currency_prefixes_and_commas_before_a_figure(text: str, span: str, value: D) -> None:
    found = guards.figures(text, skip_years=False)
    assert [(f.span, f.value) for f in found] == [(span, value)]


def test_an_invented_bd_amount_is_caught() -> None:
    assert _ungrounded("Revenue fell to BD12,600.", {"revenue": "125000"}) == ["BD12,600"]


def test_a_nan_fact_is_ignored_not_a_crash() -> None:
    facts = {"name": "Nan", "t": float("nan"), "inf": "Infinity", "rise": "12"}
    assert _ungrounded("Rose 12%.", facts) == []
    assert guards.fact_values(facts) == {D(12)}


def test_findings_name_the_field_and_skip_cited_ids() -> None:
    output = {
        "talking_points": ["Fine", "Up 99%"],
        "source_record_ids": ["11111111-1111-4111-8111-111111111111"],
        "pitches": [{"product": "FX_LINE", "reason": "LC usage of 42"}],
    }
    found = guards.number_grounding(output, {"x": 1}).findings
    assert [(f.field, f.span) for f in found] == [
        ("talking_points[1]", "99%"),
        ("pitches[0].reason", "42"),
    ]


# ---------- client language ----------


def test_the_banned_terms_are_a_named_constant() -> None:
    labels = [label for label, _ in guards.CLIENT_BANNED_TERMS]
    assert labels == [
        "early warning",
        "EWS",
        "warning signal",
        "watchlist",
        "risk grade or rating",
        "grade or rating value",
        "grade out of 10",
        "scorecard",
        "severity",
        "severity label",
        "alert trigger code",
        "internal threshold name",
        "flagged",
        "escalation",
    ]
    assert guards.CLIENT_FACING_FIELDS == {"ews_review.draft": ("email_subject", "email_body")}


@pytest.mark.parametrize(
    "phrase",
    [
        "We saw an early-warning signal",
        "Our Early Warning system",
        "the EWS scan",
        "you are on our watch list",
        "your risk rating changed",
        "your internal grade",
        "now rated 7",
        "grade 7/10",
        "our scorecard",
        "a HIGH alert",
        "CRITICAL",
        "high severity",
        "the UTILIZATION_SPIKE rule",
        "above EWS_UTILIZATION_PCT",
        "your account was flagged",
        "this was escalated to credit",
        "an escalation",
    ],
)
def test_internal_wording_is_caught(phrase: str) -> None:
    assert guards.banned_terms(phrase), phrase


def test_ordinary_client_wording_passes() -> None:
    text = (
        "Dear Amal, I hope business is going well. Demand has been high this season; could we "
        "talk this week about whether your facilities still fit? I also wanted to flag that "
        "costs have escalated across the sector. Kind regards, Layla"
    )
    result = guards.client_language(
        {"email_subject": "Catching up", "email_body": text}, ("email_subject", "email_body")
    )
    assert result.passed and result.blocking is True


def test_dates_and_the_known_names_are_not_internal_wording() -> None:
    facts = {
        "company": {"name": "GULF HIGH-TECH TRADING"},
        "contact": {"name": "Grade 1 Contracting"},  # a name the facts give, used as it is
        "relationship_manager": "Layla",
    }
    body = (
        "Dear team at Grade 1 Contracting, could you please send the documents by 20/10/2026 "
        "(or 7/10/2026)? GULF HIGH-TECH TRADING has been a valued client. Kind regards, Layla"
    )
    output = {"email_subject": "Catching up on GULF HIGH-TECH TRADING", "email_body": body}
    fields = ("email_subject", "email_body")
    assert guards.client_language(output, fields, guards.known_names(facts)).passed
    # Without the names, the company's own name would read as a severity label and a grade.
    found = {s for _, s in guards.banned_terms(body)}
    assert found == {"Grade 1"}
    assert guards.banned_terms("GULF HIGH-TECH TRADING") == []
    assert guards.banned_terms("by 20/10/2026") == []


@pytest.mark.parametrize(
    "phrase", ["Your account is CRITICAL.", "Severity: HIGH", "a MEDIUM-risk account", "rated LOW"]
)
def test_severity_labels_next_to_risk_words_or_alone_are_caught(phrase: str) -> None:
    assert "severity label" in {label for label, _ in guards.banned_terms(phrase)}, phrase


def test_client_language_is_skipped_when_the_email_is_not_proposed() -> None:
    draft = ews.OutreachDraft(
        email_subject="Your HIGH alert",
        email_body="Your account was flagged by our early warning system for escalation.",
        call_task_title="Call the client",
        escalation_summary="HIGH-severity CASHFLOW_DROP signal; escalate to credit.",
        source_record_ids=[],
    )
    task = f"{ews.REVIEW}.draft"
    _, ran = guards.run(task, draft, {}, shown=ews.ROUTE_FIELDS["escalation"])
    assert [r.guard for r in ran] == ["number_grounding"]
    _, ran = guards.run(task, draft, {}, shown=ews.ROUTE_FIELDS["call"])
    assert [r.guard for r in ran] == ["number_grounding"]
    _, ran = guards.run(task, draft, {}, shown=ews.ROUTE_FIELDS["outreach"])
    assert guards.blocking_message(ran) is not None
    _, ran = guards.run(task, draft, {})
    assert guards.blocking_message(ran) is not None


def test_number_grounding_checks_only_the_fields_the_route_shows() -> None:
    draft = ews.OutreachDraft(
        email_subject="A quick catch-up",
        email_body="Could we book a 45-minute call on Tuesday at 10?",
        call_task_title="Call the client",
        escalation_summary="Balances fell by BHD 9,876,543 over the quarter.",
        source_record_ids=[],
    )
    task = f"{ews.REVIEW}.draft"

    def spans(route: str) -> list[tuple[str, str]]:
        _, ran = guards.run(task, draft, {}, shown=ews.ROUTE_FIELDS[route])
        return [(f.field, f.span) for r in ran for f in r.findings]

    assert spans("escalation") == [("escalation_summary", "BHD 9,876,543")]
    assert spans("outreach") == [("email_body", "45"), ("email_body", "10")]
    assert spans("call") == []


@pytest.mark.parametrize("route", ["escalation", "outreach", "call"])
def test_route_fields_are_the_draft_fields_each_proposal_uses(route: str) -> None:
    draft = {
        f: f"<{f}>"
        for f in ("email_subject", "email_body", "call_task_title", "escalation_summary")
    }
    state = {
        "company_id": str(FALCON),
        "signal_ids": [],
        "draft": draft,
        "analysis": {"summary": "s"},
        "context": {"contact": {"email": "a@example.com"}},
    }
    payload = getattr(ews, f"propose_{route}")(state)["payload"]
    used = {f for f, v in draft.items() if v in payload.values()}
    assert used == set(ews.ROUTE_FIELDS[route])


def test_known_names_also_without_the_legal_suffix() -> None:
    facts = {"company": {"name": "Grade 1 Contracting W.L.L."}, "contact": {"name": "Sara Ali"}}
    assert guards.known_names(facts) == [
        "Grade 1 Contracting W.L.L.",
        "Grade 1 Contracting",
        "Sara Ali",
    ]
    for name, short in [
        ("Gulf Foods Trading Co. LLC", "Gulf Foods Trading"),
        ("Pearl Logistics B.S.C. (c)", "Pearl Logistics"),
        ("Dilmun Clinics S.P.C.", "Dilmun Clinics"),
        ("Seef Retail WLL", "Seef Retail"),
        ("Coast Ltd", "Coast"),
        ("Plain Name", "Plain Name"),
    ]:
        assert guards.without_legal_suffix(name) == short
    output = {
        "email_subject": "Catching up",
        "email_body": "Dear team at Grade 1 Contracting's office, could we talk this week?",
    }
    found = guards.client_language(
        output, ("email_subject", "email_body"), guards.known_names(facts)
    )
    assert found.passed
    assert not guards.client_language(output, ("email_body",), ["Other Co. W.L.L."]).passed


# ---------- extraction grounding ----------


def test_document_dates_in_the_usual_formats() -> None:
    text = "Issued 5 March 2026; expires 01/03/2027. Renewed March 7, 2025 and 2027.04.01."
    assert guards.document_dates(text) == {
        date(2026, 3, 5),
        date(2027, 3, 1),
        date(2025, 3, 7),
        date(2027, 4, 1),
    }


@pytest.mark.parametrize(
    "written",
    [
        "Expiry Date: 01-Mar-2027",
        "Expiry Date: 01 Mar 2027",
        "Expiry Date: 01/Mar/2027",
        "Expiry Date: 1-MAR-27",
        "Expires on the 1st of March 2027",
        "Expiry: 1 Mar 27",
        "Expiry: Mar 1, 27",
    ],
)
def test_licence_date_formats_keep_a_correct_expiry(written: str) -> None:
    assert guards.document_dates(written) == {date(2027, 3, 1)}
    out = _extracted(expiry_date="2027-03-01")
    cleaned, result = guards.extraction_grounding(out, f"TRADE LICENCE\n{written}\n")
    assert result.passed and cleaned["expiry_date"] == "2027-03-01"
    assert guards.unreadable_fields([result]) == []


def _extracted(**kw: Any) -> dict[str, Any]:
    base = ExtractedFields().model_dump(mode="json")
    return {**base, **kw}


def test_extracted_values_found_after_normalising_are_kept() -> None:
    text = (
        "LEGAL NAME:  falcon   steel  WLL\nCR No: 123-4\nExpiry: 01/03/2027\n"
        "Revenue: BHD 1,234,567\nAli Hassan: 40%\nSara Ahmed: 0.6\n"
    )
    out = _extracted(
        legal_name="Falcon Steel WLL",
        cr_number="123-4",
        expiry_date="2027-03-01",
        revenue="1234567.00",
        owners=[
            {"full_name": "ali hassan", "ownership_pct": "40.00"},
            {"full_name": "Sara Ahmed", "ownership_pct": "60"},
        ],
    )
    cleaned, result = guards.extraction_grounding(out, text)
    assert result.passed and cleaned == out


def test_amounts_with_multiplier_suffixes_are_found() -> None:
    text = "Revenue for FY2025: AED 4.5mn\nEBITDA: AED 1.2 Million\n"
    out = _extracted(revenue="4500000", ebitda="1200000")
    cleaned, result = guards.extraction_grounding(out, text)
    assert result.passed and cleaned == out


def test_a_value_100_times_off_is_unreadable() -> None:
    text = "Revenue: AED 4,500,000\nEBITDA: AED 1,200,000\nAli Hassan: 25%\nSara Ahmed: 75%\n"
    out = _extracted(
        revenue="45000",
        ebitda="120000000",
        owners=[
            {"full_name": "Ali Hassan", "ownership_pct": "0.25"},  # would be 0.25%, under UBO
            {"full_name": "Sara Ahmed", "ownership_pct": "75"},
        ],
    )
    cleaned, result = guards.extraction_grounding(out, text)
    assert [f.field for f in result.findings] == [
        "revenue",
        "ebitda",
        "owners[0].ownership_pct",
    ]
    assert cleaned["revenue"] is None and cleaned["ebitda"] is None and cleaned["owners"] == []


def test_a_value_not_in_the_text_becomes_unreadable() -> None:
    text = "Legal name: Falcon Steel WLL\nExpiry: 2027-03-01\nAli Hassan: 40%\nSara Ahmed: 60%\n"
    out = _extracted(
        legal_name="Falcon Steel Holdings",
        cr_number="999-9",
        expiry_date="2028-03-01",
        owners=[
            {"full_name": "Ali Hassan", "ownership_pct": "40"},
            {"full_name": "Sara Ahmed", "ownership_pct": "55"},
        ],
    )
    cleaned, result = guards.extraction_grounding(out, text)
    assert result.blocking is False
    assert [f.field for f in result.findings] == [
        "cr_number",
        "legal_name",
        "expiry_date",
        "owners[1].ownership_pct",
    ]
    assert cleaned["legal_name"] is None and cleaned["cr_number"] is None
    assert cleaned["expiry_date"] is None
    assert cleaned["owners"] == []  # a partial list would read as an owner leaving
    assert guards.unreadable_fields([result]) == [
        "cr_number",
        "expiry_date",
        "legal_name",
        "owners",
    ]


def test_unreadable_fields_go_to_a_person() -> None:
    r = reconcile(
        doc_type=DocumentType.TRADE_LICENSE,
        fields=ExtractedFields(),
        problems=[],
        unreadable=["expiry_date", "legal_name"],
        company={"cr_number": "1"},
        owners=[],
        annual_revenue=None,
        annual_ebitda=None,
        ubo_threshold=D(25),
        today=date(2026, 11, 23),
    )
    assert r.discrepancies == [  # no second "missing expiry" for the same field
        {
            "kind": "unreadable",
            "detail": "the expiry date read from it is not in the document text",
        },
        {"kind": "unreadable", "detail": "the legal name read from it is not in the document text"},
    ]
    assert r.owner_changes_only is False


def test_every_guarded_task_has_a_prompt() -> None:
    tasks = guards.NARRATIVE_TASKS | set(guards.CLIENT_FACING_FIELDS) | guards.EXTRACTION_TASKS
    assert tasks <= set(prompts.registry())


# ---------- in the graphs ----------


async def _run(client: AsyncClient, run_id: str) -> dict[str, Any]:
    return dict((await client.get(f"/api/agent-runs/{run_id}")).json())


async def _approval(client: AsyncClient, run_id: str) -> dict[str, Any]:
    items = (await client.get("/api/approvals")).json()
    return next(i for i in items if i["run"]["id"] == run_id)


@pytest.fixture
async def oasis_screened_clear(session: AsyncSession) -> Any:
    """The screening gate would block approving Oasis' memo; this test is about the guards."""

    async def owner_status(value: ScreeningStatus) -> None:
        await session.execute(
            update(BeneficialOwner)
            .where(BeneficialOwner.id == OASIS_OWNER)
            .values(sanctions_status=value)
        )
        await session.commit()

    await owner_status(ScreeningStatus.CLEAR)
    yield
    await owner_status(ScreeningStatus.PENDING)


@pytest.mark.usefixtures("oasis_screened_clear")
async def test_an_ungrounded_figure_needs_the_reviewers_acknowledgement(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = llm._MOCK_HANDLERS[cam.TASK]

    def invents_a_figure(ctx: dict[str, Any]) -> Any:
        draft = original(ctx)
        extra = " Revenue should reach BHD 9,876,543 next year."
        return draft.model_copy(update={"executive_summary": draft.executive_summary + extra})

    monkeypatch.setitem(llm._MOCK_HANDLERS, cam.TASK, invents_a_figure)
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/agents/cam/{OASIS_DEAL}")
    assert r.status_code == 202, r.text
    run = await _run(client, r.json()["id"])
    assert run["status"] == "AWAITING_APPROVAL"  # a warning, not a stop
    kinds = [e["type"] for e in run["trace"] if e["type"] in ("llm", "guard")]
    assert kinds == ["llm", "guard", "guard"]  # pseudonymisation, then number grounding
    event = [e for e in run["trace"] if e["type"] == "guard"][-1]
    assert event["guard"] == "number_grounding" and event["task"] == cam.TASK
    assert event["passed"] is False and event["blocking"] is False
    reason = "BHD 9,876,543 is not a figure the model was given"
    assert event["findings"] == [
        {"field": "executive_summary", "span": "BHD 9,876,543", "reason": reason}
    ]

    await login(client, "credit@demo.local")
    item = await _approval(client, run["id"])
    warning = {"guard": "number_grounding", "field": "executive_summary", "reason": reason}
    assert item["guard_warnings"] == [warning]
    url = f"/api/approvals/{item['id']}/resolve"
    r = await client.post(url, json={"decision": "APPROVE"})
    assert r.status_code == 409 and "1 guard warning" in r.json()["detail"]
    edited = {**item["proposed_payload"], "rationale": "Checked the revenue line myself."}
    r = await client.post(url, json={"decision": "APPROVE", "payload": edited})
    assert r.status_code == 409
    assert (await client.get(f"/api/approvals/{item['id']}")).json()["status"] == "PENDING"

    r = await client.post(url, json={"decision": "APPROVE", "acknowledge_warnings": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED" and r.json()["guard_warnings"] == [warning]
    payload = await session.scalar(
        select(AuditEvent.payload).where(
            AuditEvent.entity_id == item["id"], AuditEvent.action == "approval.resolved"
        )
    )
    assert payload is not None and payload["acknowledged_warnings"] == [warning]


async def test_internal_wording_in_the_client_email_fails_the_run(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = llm._MOCK_HANDLERS[f"{ews.REVIEW}.draft"]

    def leaks(facts: dict[str, Any]) -> Any:
        draft = original(facts)
        body = draft.email_body + "\n\nOur early warning system has put you on a watchlist."
        return draft.model_copy(update={"email_body": body})

    monkeypatch.setitem(llm._MOCK_HANDLERS, f"{ews.REVIEW}.draft", leaks)
    signal = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=FALCON,
        trigger=EwsTrigger.BOUNCED_CHEQUES,
        severity=Severity.LOW,
        metrics={"count": 2, "period": "2026-10-31"},
        detected_at=utcnow(),
    )
    session.add(signal)
    run = await runtime.create_run(
        session, agent_name=ews.REVIEW, user_id=sid("user", "rm"), company_id=FALCON
    )
    await session.commit()
    try:
        status = await runtime.execute(
            run.id, {"company_id": str(FALCON), "signal_ids": [str(signal.id)]}
        )
        assert status == AgentRunStatus.FAILED
        async with get_sessionmaker()() as s:
            saved = await s.get(AgentRun, run.id)
            assert saved is not None
            n = await s.scalar(
                select(func.count())
                .select_from(ApprovalItem)
                .where(ApprovalItem.agent_run_id == run.id)
            )
        assert n == 0  # nobody is shown the draft
        guard = next(
            e for e in saved.trace if e["type"] == "guard" and e["guard"] == "client_language"
        )
        assert guard["passed"] is False and guard["blocking"] is True
        assert {f["span"] for f in guard["findings"]} == {"early warning", "watchlist"}
        assert {f["field"] for f in guard["findings"]} == {"email_body"}
        error = next(e for e in saved.trace if e["type"] == "error")
        assert error["error"] == "GuardError" and "internal wording" in error["message"]
        llm_event = [e for e in saved.trace if e["type"] == "llm"][-1]
        assert llm_event["error"]["type"] == "GuardError"
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run.id))
        await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id == signal.id))
        await session.commit()


async def test_wording_in_an_unused_email_does_not_stop_an_escalation(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = llm._MOCK_HANDLERS[f"{ews.REVIEW}.draft"]

    def leaks(facts: dict[str, Any]) -> Any:
        draft = original(facts)
        body = draft.email_body + (
            "\n\nYour account was flagged with a HIGH CASHFLOW_DROP. A 45-minute call at 10?"
        )
        return draft.model_copy(update={"email_body": body})

    monkeypatch.setitem(llm._MOCK_HANDLERS, f"{ews.REVIEW}.draft", leaks)
    signal = EarlyWarningSignal(
        id=uuid.uuid4(),
        company_id=FALCON,  # has a contact email, so only the severity keeps the email unsent
        trigger=EwsTrigger.BOUNCED_CHEQUES,
        severity=Severity.HIGH,
        metrics={"count": 4, "period": "2026-10-31"},
        detected_at=utcnow(),
    )
    session.add(signal)
    run = await runtime.create_run(
        session, agent_name=ews.REVIEW, user_id=sid("user", "rm"), company_id=FALCON
    )
    await session.commit()
    try:
        status = await runtime.execute(
            run.id, {"company_id": str(FALCON), "signal_ids": [str(signal.id)]}
        )
        assert status == AgentRunStatus.AWAITING_APPROVAL
        async with get_sessionmaker()() as s:
            saved = await s.get(AgentRun, run.id)
            assert saved is not None
            actions = list(
                await s.scalars(
                    select(ApprovalItem.action_type).where(ApprovalItem.agent_run_id == run.id)
                )
            )
        assert [a.value for a in actions] == ["ESCALATE_EWS"]
        ran = {e["guard"] for e in saved.trace if e["type"] == "guard"}
        assert "client_language" not in ran
        # The unsent email's figures don't ask the escalation's reviewer for an acknowledgement.
        draft_guards = [
            e for e in saved.trace if e["type"] == "guard" and e["task"] == f"{ews.REVIEW}.draft"
        ]
        assert draft_guards and all(e["passed"] for e in draft_guards)
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run.id))
        await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id == signal.id))
        await session.commit()


async def test_a_kyb_value_not_in_the_text_goes_to_compliance_not_auto_verify(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = llm._MOCK_HANDLERS[kyb.TASK]

    def misreads(doc: dict[str, Any]) -> Any:
        return original(doc).model_copy(update={"legal_name": "Phantom Trading WLL"})

    monkeypatch.setitem(llm._MOCK_HANDLERS, kyb.TASK, misreads)
    company = await session.get(Company, FALCON)
    assert company is not None
    expiry = utcnow().date() + timedelta(days=400)
    text = (
        f"TRADE LICENCE\nLegal name: {company.legal_name}\nCR number: {company.cr_number}\n"
        f"Expiry date: {expiry.isoformat()}\n"
    )
    await login(client, "compliance@demo.local")
    r = await client.post(
        "/api/documents/upload",
        data={"company_id": str(FALCON), "doc_type": "TRADE_LICENSE"},
        files={"file": ("guard licence.txt", text.encode(), "text/plain")},
    )
    assert r.status_code == 202, r.text
    run = await _run(client, r.json()["id"])
    try:
        # Without the guard this clean licence would be verified with no one looking.
        assert run["status"] == "AWAITING_APPROVAL"
        assert run["result"]["extracted"]["legal_name"] is None
        assert run["result"]["extracted"]["cr_number"] == company.cr_number
        event = next(e for e in run["trace"] if e["type"] == "guard")
        assert event["guard"] == "extraction_grounding" and event["passed"] is False
        assert [f["field"] for f in event["findings"]] == ["legal_name"]
        doc = await session.get(Document, uuid.UUID(run["result"]["document_id"]))
        assert doc is not None and doc.verification_status.value == "PENDING"

        item = await _approval(client, run["id"])
        assert item["action_type"] == "FLAG_KYB"
        assert item["proposed_payload"]["discrepancies"] == [
            {
                "kind": "unreadable",
                "detail": "the legal name read from it is not in the document text",
            }
        ]
        assert [w["field"] for w in item["guard_warnings"]] == ["legal_name"]

        # Rejecting never needs the acknowledgement (an admin: four-eyes bars the uploader).
        await login(client, "admin@demo.local")
        r = await client.post(
            f"/api/approvals/{item['id']}/resolve",
            json={"decision": "REJECT", "note": "The name was misread; the licence is fine."},
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "REJECTED"
        payload = await session.scalar(
            select(AuditEvent.payload).where(
                AuditEvent.entity_id == item["id"], AuditEvent.action == "approval.resolved"
            )
        )
        assert payload is not None and payload["acknowledged_warnings"] == []
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == uuid.UUID(run["id"])))
        await session.execute(
            delete(Document).where(Document.id == uuid.UUID(run["result"]["document_id"]))
        )
        await session.commit()


def test_dates_ground_only_their_year_not_every_small_count() -> None:
    facts = {"bounced_cheques": 5, "as_of": "2026-11-14", "expiry_date": date(2027, 3, 9)}
    assert (
        guards.number_grounding({"t": "Revenue for 2026 and 2027 held up."}, facts).findings == []
    )
    for text in (
        "There were 3 bounced cheques.",
        "There were 9 bounced cheques.",
        "14 cheques bounced.",
        "11 cheques bounced.",
    ):
        assert guards.number_grounding({"t": text}, facts).findings, text
    assert guards.number_grounding({"t": "There were 5 bounced cheques."}, facts).findings == []
