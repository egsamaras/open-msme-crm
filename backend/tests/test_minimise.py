"""Data minimisation and pseudonymisation before prompts (SPEC 4.1, rule 9): per-task allowlists,
the manifest in the trace, person tokens out and real names back, and KYB left alone."""

import json
import re
import uuid
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import guards, llm, minimise, prompts, runtime
from app.agents.context import AgentContext, Tracer
from app.agents.graphs import briefing, cam, demo_followup, ews, kyb
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.models import (
    AgentRun,
    ApprovalItem,
    BeneficialOwner,
    Company,
    Contact,
    Deal,
    EarlyWarningSignal,
    Interaction,
    User,
)
from app.models.base import utcnow
from app.models.enums import AgentRunStatus, EwsTrigger, InteractionType, Severity
from app.services import governance

FALCON = sid("company", "falcon-steel")
GOLDEN_DEAL = sid("deal", "lulu-bakers")
DRAFT = f"{ews.REVIEW}.draft"


# ---------- allowlist (pure) ----------


def _policy(*fields: str, **kw: Any) -> minimise.DataPolicy:
    kw.setdefault("not_pseudonymised", "test")
    return minimise.DataPolicy(task="t", fields=fields, **kw)


def test_the_allowlist_drops_every_field_not_listed_and_counts_them() -> None:
    facts = {
        "company": {"id": "c1", "name": "Falcon Steel", "secret": "x"},
        "contact": {"name": "Amira Haddad", "email": "amira@x.example", "title": "CFO"},
        "signals": [
            {"id": "s1", "metrics": {"a": 1, "b": [1, 2]}, "note": "n"},
            {"id": "s2", "metrics": {"a": 2}, "note": "m"},
        ],
        "extra": [],
    }
    p = _policy("company.id", "company.name", "contact.name", "signals[].metrics")
    sent, manifest = p.minimise(facts)
    assert sent == {
        "company": {"id": "c1", "name": "Falcon Steel"},
        "contact": {"name": "Amira Haddad"},
        "signals": [{"metrics": {"a": 1, "b": [1, 2]}}, {"metrics": {"a": 2}}],
    }
    assert list(sent) == ["company", "contact", "signals"]  # order kept for the prompt
    assert manifest == {
        "fields_sent": [
            "company.id",
            "company.name",
            "contact.name",
            "signals[].metrics.a",
            "signals[].metrics.b[]",
        ],
        # company.secret, contact.email, contact.title, signals[].id, signals[].note, extra
        "fields_withheld": 6,
    }
    assert "amira@x.example" not in json.dumps(sent)


def test_an_absent_parent_stays_null_and_unknown_shapes_are_withheld() -> None:
    p = _policy("contact.name", "company.id")
    sent, manifest = p.minimise({"contact": None, "company": "not a dict"})
    assert sent == {"contact": None}
    assert manifest == {"fields_sent": ["contact"], "fields_withheld": 1}


@pytest.mark.parametrize("path", ["a..b", "", "a[]]", ".a"])
def test_bad_field_paths_are_refused(path: str) -> None:
    with pytest.raises(ValueError, match="Bad field path"):
        _policy(path)


def test_a_policy_names_its_people_or_says_why_there_are_none() -> None:
    with pytest.raises(ValueError, match="say why"):
        minimise.DataPolicy(task="t", fields=("a",))
    with pytest.raises(ValueError, match="say why"):
        minimise.DataPolicy(task="t", fields=("a",), people=("a",), not_pseudonymised="x")
    with pytest.raises(ValueError, match="at least one field"):
        minimise.DataPolicy(task="t", fields=(), not_pseudonymised="x")
    with pytest.raises(LookupError):
        minimise.policy("no.such.task")


def test_every_llm_task_has_a_data_policy_and_the_exemptions_are_kyb_and_the_demo() -> None:
    policies = minimise.registry()
    assert set(policies) == set(prompts.registry())
    assert {t for t, p in policies.items() if p.pseudonymised} == {
        f"{ews.REVIEW}.root_cause",
        DRAFT,
        cam.TASK,
        briefing.TASK,
        "proposal.rationale",
    }
    exempt = policies[kyb.TASK]
    assert (
        exempt.not_pseudonymised and "the document itself is the data" in exempt.not_pseudonymised
    )
    assert exempt.fields == ("id", "doc_type", "text")
    # README and SPEC name exactly these two exemptions; a new one must be documented there too
    assert {t for t, p in policies.items() if not p.pseudonymised} == {
        kyb.TASK,
        demo_followup.TASK,
    }
    demo = policies[demo_followup.TASK].not_pseudonymised
    assert demo and "hold no person names" in demo
    for task in (f"{ews.REVIEW}.root_cause", DRAFT):
        assert not any("email" in f for f in policies[task].fields)
        assert "contact" not in policies[task].fields  # never the whole contact record


# ---------- pseudonyms (pure) ----------


def test_names_become_stable_tokens_except_in_company_names() -> None:
    p = minimise.DataPolicy(
        task="t",
        fields=("company", "contact", "rm", "notes"),
        people=("contact.name", "rm", "owners[]"),
        verbatim=("company.name",),
    )
    facts = {
        "company": {"name": "Amira Haddad Trading", "id": "c1"},
        "contact": {"name": "Amira Haddad"},
        "rm": "Layla Rahman",
        "owners": ["Amira Haddad", "Omar Al Amira"],
        "notes": ["Met AMIRA HADDAD and layla rahman; Omar Al Amira joined.", "Amira alone"],
    }
    names = p.pseudonyms(facts)
    assert names.names == ["Amira Haddad", "Layla Rahman", "Omar Al Amira"]
    masked = names.mask(p.minimise(facts)[0])
    assert masked == {
        "company": {"name": "Amira Haddad Trading", "id": "c1"},
        "contact": {"name": "[PERSON_1]"},
        "rm": "[PERSON_2]",
        "notes": ["Met [PERSON_1] and [PERSON_2]; [PERSON_3] joined.", "[PERSON_1_FIRST] alone"],
    }
    assert minimise.first_name("[PERSON_1]") == "[PERSON_1_FIRST]"
    assert minimise.first_name("Amira Haddad") == "Amira"

    out, result = names.restore(
        {"body": "Dear [PERSON_1_FIRST],\n\nRegards,\n[PERSON_2]", "ids": [], "n": 3}
    )
    assert out == {"body": "Dear Amira,\n\nRegards,\nLayla Rahman", "ids": [], "n": 3}
    assert result.passed and result.blocking and result.guard == "pseudonymisation"


@pytest.mark.parametrize(
    ("text", "span"),
    [
        ("Dear [PERSON_9],", "[PERSON_9]"),  # invented
        ("Dear [PERSON_1, hello", "[PERSON_1"),  # mangled bracket
        ("Dear [person 1],", "[person 1]"),
        ("Regards, PERSON_2", "PERSON_2"),
        ("Hi [PERSON_1_MIDDLE]", "[PERSON_1_MIDDLE]"),
    ],
)
def test_a_token_that_cannot_be_restored_is_a_blocking_finding(text: str, span: str) -> None:
    names = minimise.Pseudonyms(["Amira Haddad", "Layla Rahman"])
    _, result = names.restore({"letter": {"body": text}})
    assert not result.passed and result.blocking
    assert [(f.field, f.span) for f in result.findings] == [("letter.body", span)]
    assert "could not be restored" in minimise.blocking_message(result)


def test_first_names_surnames_and_spacing_variants_are_masked_too() -> None:
    names = minimise.Pseudonyms(
        ["Omar Haddad", "Fatima Al-Sayed", "Bo Li", "Al Mansoori"], keep=("Fatima Foods",)
    )
    text = (
        "Omar spoke to Fatima; Ms Al-Sayed agreed. Fatima  Al-Sayed\tconfirmed, mr haddad "
        "and Mr Sayed too. Bo met Li (bo and li are ordinary words). Al Mansoori and Mansoori "
        "came; Al said no. Fatima Foods ordered."
    )
    assert names.mask(text) == (
        "[PERSON_1_FIRST] spoke to [PERSON_2_FIRST]; Ms [PERSON_2_LAST] agreed. [PERSON_2]"
        "\tconfirmed, mr [PERSON_1_LAST] and Mr [PERSON_2_LAST_1] too. [PERSON_3_FIRST] met "
        "[PERSON_3_LAST] (bo and li are ordinary words). [PERSON_4] and [PERSON_4_LAST] came; "
        "Al said no. Fatima Foods ordered."  # a particle alone and a company name stay
    )
    out, result = names.restore({"t": "[PERSON_2_LAST] and [PERSON_3_LAST], [PERSON_1_FIRST]"})
    assert out == {"t": "Al-Sayed and Li, Omar"} and result.passed
    out, _ = names.restore({"t": names.mask(text)})
    # Every form comes back as the words it replaced, in the name's own casing and spacing.
    assert out["t"] == text.replace("Fatima  Al-Sayed", "Fatima Al-Sayed").replace(
        "mr haddad", "mr Haddad"
    )


@pytest.mark.parametrize(
    ("name", "text"),
    [
        # The patronymic dropped, the surname without its particle, a part on its own.
        ("Saeed bin Ahmed Al Falasi", "Saeed Al Falasi called; Mr Falasi and Ahmed agreed."),
        ("Fatima bint Khalid Al-Mansoori", "Khalid Al-Mansoori signed; Ms Mansoori; Fatima"),
        ("Abu Bakr Al-Hashimi", "(Hashimi) said Abu Bakr; Bakr and Mr Al-Hashimi agreed"),
        ("Abd Al Rahman Al Saud", "Abd Al Rahman wrote; Rahman and Saud"),
        ("Al Mansoori", "Al Mansoori and Mansoori"),
    ],
)
def test_every_form_restores_to_exactly_the_words_it_replaced(name: str, text: str) -> None:
    names = minimise.Pseudonyms([name])
    masked = names.mask(text)
    assert not any(w in masked for w in ("Falasi", "Mansoori", "Hashimi", "Bakr", "Rahman"))
    out, result = names.restore({"t": masked})
    assert out == {"t": text} and result.passed


def test_short_forms_get_their_own_tokens_and_an_unknown_part_is_unrestorable() -> None:
    names = minimise.Pseudonyms(["Saeed bin Ahmed Al Falasi"])
    assert names.mask("Saeed Al Falasi called; Mr Falasi") == (
        "[PERSON_1_FIRST] Al [PERSON_1_LAST_2] called; Mr [PERSON_1_LAST_2]"
    )
    out, result = names.restore({"t": "Mr [PERSON_1_LAST], [PERSON_1_LAST_1]"})
    assert out == {"t": "Mr bin Ahmed Al Falasi, Ahmed"} and result.passed
    _, result = names.restore({"t": "Mr [PERSON_1_LAST_3]"})
    assert [f.span for f in result.findings] == ["[PERSON_1_LAST_3]"]


@pytest.mark.parametrize(
    ("name", "first"),
    [
        ("Abu Bakr Al-Hashimi", "Abu Bakr"),  # leading particles belong to the first name
        ("Umm Salim Al-Harthy", "Umm Salim"),
        ("Fatima bint Khalid Al-Mansoori", "Fatima"),
        ("Al Mansoori", "Al Mansoori"),  # no first name: the whole name, never "Al"
        ("Abu Bakr", "Abu Bakr"),
        ("Fatima", "Fatima"),
    ],
)
def test_the_first_name_token_follows_the_masking_rule_and_never_restores_a_particle(
    name: str, first: str
) -> None:
    names = minimise.Pseudonyms([name])
    assert minimise.first_name(name) == first
    out, result = names.restore({"t": f"Dear {minimise.first_name('[PERSON_1]')},"})
    assert out == {"t": f"Dear {first},"} and result.passed
    if first != name:  # the first name on its own masks to the token it restores from
        assert names.mask(f"Dear {first},") == "Dear [PERSON_1_FIRST],"


@pytest.mark.parametrize(
    ("people", "company", "text", "masked"),
    [
        (
            ["Khalid Al Mansoori"],
            "Al Mansoori",
            "Khalid Al Mansoori called about Al Mansoori",
            "[PERSON_1] called about Al Mansoori",
        ),
        (["Amira Hassan"], "Amira", "Amira Hassan from Amira", "[PERSON_1] from Amira"),
        (  # the longer company name still wins over the name inside it
            ["Amira Haddad"],
            "Amira Haddad Trading",
            "Amira Haddad Trading; Amira Haddad",
            "Amira Haddad Trading; [PERSON_1]",
        ),
    ],
)
def test_a_company_name_never_splits_a_longer_person_name(
    people: list[str], company: str, text: str, masked: str
) -> None:
    assert minimise.Pseudonyms(people, keep=(company,)).mask(text) == masked


def test_a_shared_name_part_goes_to_the_first_person_and_restores_to_the_same_word() -> None:
    # "Amira" is one person's first name and part of another's surname.
    names = minimise.Pseudonyms(["Amira Haddad", "Omar Al Amira"])
    masked = names.mask("Amira and Haddad met Omar Al Amira and Mr Al Amira; Amira again")
    assert masked == (
        "[PERSON_1_FIRST] and [PERSON_1_LAST] met [PERSON_2] and Mr [PERSON_2_LAST]; "
        "[PERSON_1_FIRST] again"
    )
    out, _ = names.restore({"t": masked})
    assert out["t"] == "Amira and Haddad met Omar Al Amira and Mr Al Amira; Amira again"


def test_emails_and_international_phone_numbers_in_free_text_are_removed() -> None:
    names = minimise.Pseudonyms(["Omar Haddad"])
    text = "Mail o.h+x@harbour.example or +973 3912-3456; 2 cheques, BHD 120000 on 2026-10-31."
    assert names.mask(text) == (
        "Mail [email removed] or [phone removed]; 2 cheques, BHD 120000 on 2026-10-31."
    )


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("İlker Demir", "ilker demir called"),
        ("Ilker Demir", "\u0131lker demir called"),  # dotless i
        ("Ay\u015fe K\u0131l\u0131\u00e7", "AY\u015eE KILI\u00c7 called"),
    ],
)
def test_names_in_any_casing_mask_without_a_lookup_error(name: str, text: str) -> None:
    assert minimise.Pseudonyms([name]).mask(text) == "[PERSON_1] called"


def test_restored_text_masks_back_to_the_same_tokens_before_it_is_re_sent() -> None:
    names = minimise.Pseudonyms(["Layla Rahman", "Fatima Al-Sayed"])
    written = "[PERSON_2_FIRST] told [PERSON_1] that [PERSON_2_LAST]'s buyer paid late."
    restored, result = names.restore({"summary": written})
    assert result.passed and restored["summary"].startswith("Fatima told Layla Rahman")
    assert names.mask(restored) == {"summary": written}


def test_a_restored_answer_that_breaks_the_schema_is_a_pseudonymisation_finding() -> None:
    class Short(BaseModel):
        title: str = Field(max_length=20)

    names = minimise.Pseudonyms(["Fatima bint Abdullah Al-Sayed"])
    restored, result = names.restore({"title": "Call [PERSON_1]"})
    assert result.passed
    assert names.validate(Short, restored, result) is None
    assert not result.passed and result.blocking
    assert [f.field for f in result.findings] == ["title"]
    assert "no longer fits the schema (title)" in minimise.blocking_message(result)


# ---------- through ctx.generate, with a recording provider ----------


class Recording:
    """Wraps the mock and keeps exactly what each call handed the provider."""

    name = "recording"
    params: ClassVar[dict[str, Any]] = {}

    def __init__(self, inner: Any = None) -> None:
        self.inner = inner or llm.MockProvider()
        self.calls: list[dict[str, Any]] = []

    async def structured(self, **kw: Any) -> llm.LLMResult:
        self.calls.append(kw)
        result: llm.LLMResult = await self.inner.structured(**kw)
        return result

    def seen(self) -> str:
        """Everything the model was given: system, prompt and the facts the mock reads."""
        return "\n".join(
            c["system"] + c["prompt"] + json.dumps(c["context"], default=str) for c in self.calls
        )


async def _falcon_people(session: AsyncSession) -> tuple[Contact, str]:
    contact = await session.scalar(
        select(Contact)
        .where(Contact.company_id == FALCON)
        .order_by(Contact.is_primary.desc(), Contact.full_name)
        .limit(1)
    )
    company = await session.get(Company, FALCON)
    assert contact is not None and company is not None and company.rm_id
    rm = await session.get(User, company.rm_id)
    assert rm is not None
    return contact, rm.full_name


async def _ews_review(session: AsyncSession) -> tuple[AgentRun, EarlyWarningSignal]:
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
    return run, signal


async def _cleanup(session: AsyncSession, run: AgentRun, signal: EarlyWarningSignal) -> None:
    await session.execute(delete(AgentRun).where(AgentRun.id == run.id))
    await session.execute(delete(EarlyWarningSignal).where(EarlyWarningSignal.id == signal.id))
    await session.commit()


async def test_ews_outreach_names_never_reach_the_model_but_the_approval_has_them(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    contact, rm_name = await _falcon_people(session)
    rec = Recording()
    monkeypatch.setattr(runtime, "get_llm", lambda: rec)
    run, signal = await _ews_review(session)
    try:
        status = await runtime.execute(
            run.id, {"company_id": str(FALCON), "signal_ids": [str(signal.id)]}
        )
        assert status == AgentRunStatus.AWAITING_APPROVAL
        assert [c["task"] for c in rec.calls] == [f"{ews.REVIEW}.root_cause", DRAFT]
        seen = rec.seen()
        first = contact.full_name.split()[0]
        for secret in (contact.full_name, rm_name, contact.email, first):
            assert secret and not re.search(rf"(?<!\w){re.escape(secret)}(?!\w)", seen), secret
        draft_call = rec.calls[1]
        assert draft_call["context"]["contact"] == {"name": "[PERSON_2]", "title": contact.title}
        assert draft_call["context"]["relationship_manager"] == "[PERSON_1]"
        assert "Falcon" in draft_call["prompt"]  # company names are kept

        async with get_sessionmaker()() as s:
            item = await s.scalar(select(ApprovalItem).where(ApprovalItem.agent_run_id == run.id))
            saved = await s.get(AgentRun, run.id)
        assert item is not None and saved is not None
        payload = item.proposed_payload
        assert payload["to_address"] == contact.email  # from state, never from the model
        assert payload["body"].startswith(f"Dear {first},\n\n")
        assert payload["body"].endswith(f"Kind regards,\n{rm_name}")
        assert "PERSON" not in json.dumps(payload) + json.dumps(saved.result)

        events = [e for e in saved.trace if e["type"] == "llm"]
        root, draft = events
        assert draft["prompt"] == draft_call["prompt"]  # the trace shows what the model saw
        assert contact.full_name not in draft["prompt"] and "[PERSON_2]" in draft["prompt"]
        m = draft["manifest"]
        assert m["pseudonymised"] is True and m["people"] == 2
        assert "contact.email" not in m["fields_sent"]
        assert {"contact.name", "contact.title", "relationship_manager"} <= set(m["fields_sent"])
        assert m["fields_withheld"] >= 1  # the email, at least
        assert "contact.name" not in root["manifest"]["fields_sent"]  # root cause needs no one
        for e in (root, draft):
            assert all(isinstance(p, str) for p in e["manifest"]["fields_sent"])
        pseudo = [
            e for e in saved.trace if e["type"] == "guard" and e["guard"] == "pseudonymisation"
        ]
        assert len(pseudo) == 2 and all(e["passed"] and e["blocking"] for e in pseudo)
    finally:
        await _cleanup(session, run, signal)


async def test_an_unrestorable_token_fails_the_run_before_anyone_sees_it(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = llm._MOCK_HANDLERS[DRAFT]

    def invents(facts: dict[str, Any]) -> Any:
        draft = original(facts)
        body = draft.email_body.replace("Kind regards", "Kind regards from [PERSON_7] and")
        return draft.model_copy(update={"email_body": body})

    monkeypatch.setitem(llm._MOCK_HANDLERS, DRAFT, invents)
    run, signal = await _ews_review(session)
    try:
        status = await runtime.execute(
            run.id, {"company_id": str(FALCON), "signal_ids": [str(signal.id)]}
        )
        assert status == AgentRunStatus.FAILED
        async with get_sessionmaker()() as s:
            saved = await s.get(AgentRun, run.id)
            n = await s.scalar(
                select(func.count())
                .select_from(ApprovalItem)
                .where(ApprovalItem.agent_run_id == run.id)
            )
        assert saved is not None and n == 0
        guard = [e for e in saved.trace if e["type"] == "guard"][-1]
        assert guard["guard"] == "pseudonymisation" and guard["task"] == DRAFT
        assert guard["passed"] is False and guard["blocking"] is True
        assert [(f["field"], f["span"]) for f in guard["findings"]] == [
            ("email_body", "[PERSON_7]")
        ]
        # No later guard ran on an answer that was already stopped.
        assert not any(
            e.get("task") == DRAFT and e["guard"] != "pseudonymisation"
            for e in saved.trace
            if e["type"] == "guard"
        )
        error = next(e for e in saved.trace if e["type"] == "error")
        assert error["error"] == "GuardError" and "could not be restored" in error["message"]
        assert [e for e in saved.trace if e["type"] == "llm"][-1]["error"]["type"] == "GuardError"
    finally:
        await _cleanup(session, run, signal)


async def test_a_first_name_the_root_cause_wrote_is_masked_again_in_later_prompts(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    contact, _ = await _falcon_people(session)
    first = contact.full_name.split()[0]
    original = llm._MOCK_HANDLERS[f"{ews.REVIEW}.root_cause"]

    def names_the_contact(facts: dict[str, Any]) -> Any:
        out = original(facts)
        return out.model_copy(
            update={"summary": out.summary + " [PERSON_2_FIRST] said a buyer paid late."}
        )

    monkeypatch.setitem(llm._MOCK_HANDLERS, f"{ews.REVIEW}.root_cause", names_the_contact)
    rec = Recording()
    monkeypatch.setattr(runtime, "get_llm", lambda: rec)
    run, signal = await _ews_review(session)
    brief = None
    try:
        status = await runtime.execute(
            run.id, {"company_id": str(FALCON), "signal_ids": [str(signal.id)]}
        )
        assert status == AgentRunStatus.AWAITING_APPROVAL
        async with get_sessionmaker()() as s:
            stored = await s.get(EarlyWarningSignal, signal.id)
        assert stored is not None and stored.root_cause_summary
        assert stored.root_cause_summary.endswith(f" {first} said a buyer paid late.")

        brief = await runtime.create_run(
            session, agent_name=briefing.AGENT, user_id=sid("user", "rm"), company_id=FALCON
        )
        await session.commit()
        assert await runtime.execute(brief.id, {"company_id": str(FALCON)}) == (
            AgentRunStatus.COMPLETED
        )
        assert [c["task"] for c in rec.calls] == [f"{ews.REVIEW}.root_cause", DRAFT, briefing.TASK]
        draft_call, brief_call = rec.calls[1], rec.calls[2]
        word = re.compile(rf"(?<!\w){re.escape(first)}(?!\w)", re.IGNORECASE)
        for call in (draft_call, brief_call):
            assert not word.search(call["prompt"] + json.dumps(call["context"]))
        assert draft_call["context"]["analysis"]["summary"].endswith(
            " [PERSON_2_FIRST] said a buyer paid late."
        )
        mine = next(s for s in brief_call["context"]["open_signals"] if s["id"] == str(signal.id))
        assert re.search(r"\[PERSON_\d+_FIRST\] said a buyer paid late\.$", mine["root_cause"])
    finally:
        if brief is not None:
            await session.execute(delete(AgentRun).where(AgentRun.id == brief.id))
        await _cleanup(session, run, signal)


async def test_cam_owner_names_go_out_as_tokens_and_come_back_in_the_memo(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    deal = await session.get(Deal, GOLDEN_DEAL)
    assert deal is not None
    owners = list(
        await session.scalars(
            select(BeneficialOwner.full_name).where(BeneficialOwner.company_id == deal.company_id)
        )
    )
    assert owners
    rec = Recording()
    monkeypatch.setattr(runtime, "get_llm", lambda: rec)
    run = await runtime.create_run(
        session,
        agent_name=cam.AGENT,
        user_id=sid("user", "rm"),
        company_id=deal.company_id,
        deal_id=deal.id,
    )
    await session.commit()
    try:
        status = await runtime.execute(run.id, {"deal_id": str(deal.id)})
        assert status == AgentRunStatus.AWAITING_APPROVAL
        seen = rec.seen()
        assert not any(name in seen for name in owners)
        assert [o["name"] for o in rec.calls[0]["context"]["owners"]] == [
            f"[PERSON_{i}]" for i in range(1, len(owners) + 1)
        ]
        async with get_sessionmaker()() as s:
            item = await s.scalar(select(ApprovalItem).where(ApprovalItem.agent_run_id == run.id))
        assert item is not None
        overview = next(
            x["body"] for x in item.proposed_payload["sections"] if x["key"] == "business_overview"
        )
        assert all(name in overview for name in owners)  # every seeded owner is a UBO (>= 25%)
        assert "PERSON" not in json.dumps(item.proposed_payload)
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run.id))
        await session.commit()


async def test_briefing_masks_names_in_free_text_and_never_sends_the_people_list(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    contact, rm_name = await _falcon_people(session)
    note = Interaction(
        id=uuid.uuid4(),
        company_id=FALCON,
        user_id=sid("user", "rm"),
        interaction_type=InteractionType.CALL,
        occurred_at=utcnow(),
        summary=f"{rm_name} called {contact.full_name} about the renewal",
    )
    session.add(note)
    rec = Recording()
    monkeypatch.setattr(runtime, "get_llm", lambda: rec)
    run = await runtime.create_run(
        session, agent_name=briefing.AGENT, user_id=sid("user", "rm"), company_id=FALCON
    )
    await session.commit()
    try:
        assert await runtime.execute(run.id, {"company_id": str(FALCON)}) == (
            AgentRunStatus.COMPLETED
        )
        seen = rec.seen()
        assert contact.full_name not in seen and rm_name not in seen
        sent = rec.calls[0]["context"]
        assert "people" not in sent and "weekly" not in json.dumps(sent)
        assert all("file_name" not in d for d in sent["documents"])
        mine = next(i for i in sent["recent_interactions"] if i["id"] == str(note.id))
        assert mine["summary"] == "[PERSON_1] called [PERSON_2] about the renewal"
        async with get_sessionmaker()() as s:
            saved = await s.get(AgentRun, run.id)
        assert saved is not None
        manifest = next(e for e in saved.trace if e["type"] == "llm")["manifest"]
        assert manifest["pseudonymised"] is True and manifest["people"] >= 2
        assert not any(p.startswith("people") for p in manifest["fields_sent"])
        assert manifest["fields_withheld"] >= 3  # people, weekly utilisation, file names
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run.id))
        await session.execute(delete(Interaction).where(Interaction.id == note.id))
        await session.commit()


# ---------- KYB is exempt; the real-provider path ----------


def _ctx(provider: Any, agent: str) -> AgentContext:
    return AgentContext(
        run_id=uuid.uuid4(),
        thread_id="t",
        agent_name=agent,
        user_id=None,
        llm=provider,
        tracer=Tracer(),
    )


async def test_kyb_extraction_sees_the_document_text_unmasked_but_not_its_file_name() -> None:
    doc_id = str(uuid.uuid4())
    doc = {
        "id": doc_id,
        "company_id": str(uuid.uuid4()),
        "doc_type": "UBO_DECLARATION",
        "file_name": "secret-board-minutes.txt",
        "text": "UBO DECLARATION\nAmira Haddad: 60%\nOmar Saleh: 40%\n",
    }
    rec = Recording()
    ctx = _ctx(rec, kyb.AGENT)
    out = await ctx.generate(
        task=kyb.TASK,
        render=lambda d: f"Document id: {d['id']}\n<document>\n{d['text']}\n</document>",
        schema=kyb.Extraction,
        facts=doc,
        allowed_sources={uuid.UUID(doc_id)},
    )
    assert [o.full_name for o in out.owners] == ["Amira Haddad", "Omar Saleh"]
    assert "Amira Haddad" in rec.calls[0]["prompt"] and "PERSON" not in rec.seen()
    assert rec.calls[0]["context"] == {k: doc[k] for k in ("id", "doc_type", "text")}
    assert "secret-board-minutes" not in rec.seen()
    llm_event = next(e for e in ctx.tracer.events if e["type"] == "llm")
    assert llm_event["manifest"] == {
        "fields_sent": ["doc_type", "id", "text"],
        "fields_withheld": 2,
        "pseudonymised": False,
        "people": 0,
    }
    assert [g.guard for g in ctx.last_guards] == [guards.EXTRACTION_GROUNDING]


class _Msg:
    def __init__(self, text: str) -> None:
        self.content = text
        self.tool_calls: list[dict[str, Any]] = []
        self.response_metadata = {"stop_reason": "end_turn"}
        self.usage_metadata = {"input_tokens": 5, "output_tokens": 5}


class _ChatModel:
    """A stand-in chat model: records the messages, answers with tokens like a real model."""

    def __init__(self, answer: BaseModel) -> None:
        self.answer = answer
        self.calls: list[Any] = []

    def with_structured_output(self, schema: type[BaseModel], include_raw: bool) -> Any:
        model = self

        class Runnable:
            async def ainvoke(self, messages: Any) -> dict[str, Any]:
                model.calls.append(messages)
                raw = _Msg(model.answer.model_dump_json())
                return {"raw": raw, "parsed": model.answer, "parsing_error": None}

        return Runnable()


def _draft_facts() -> dict[str, Any]:
    cid, sid_ = uuid.uuid4(), uuid.uuid4()
    return {
        "company": {"id": str(cid), "name": "Harbour Tiles", "currency": "BHD"},
        "relationship_manager": "Layla Rahman",
        "contact": {"name": "Amira Haddad", "title": "CFO", "email": "amira@harbour.example"},
        "signals": [
            {
                "id": str(sid_),
                "trigger": "BOUNCED_CHEQUES",
                "severity": "LOW",
                "metrics": {"count": 2, "period": "2026-10-31"},
            }
        ],
        "analysis": {
            "summary": "Two cheques bounced; Amira Haddad said a buyer paid late.",
            "likely_causes": ["late receivables"],
            "source_record_ids": [str(sid_)],
        },
    }


async def test_the_real_provider_sees_only_tokens_and_the_output_gets_the_names_back() -> None:
    facts = _draft_facts()
    answer = ews.OutreachDraft(
        email_subject="Catching up on Harbour Tiles",
        email_body=(
            "Dear [PERSON_2_FIRST],\n\nCould we talk this week?\n\nKind regards,\n[PERSON_1]"
        ),
        call_task_title="Call [PERSON_2] at Harbour Tiles",
        escalation_summary="[PERSON_2] told [PERSON_1] that a buyer paid late on 2 cheques.",
        source_record_ids=[uuid.UUID(facts["signals"][0]["id"])],
    )
    model = _ChatModel(answer)
    ctx = _ctx(llm.ChatModelProvider("anthropic", model, "m-1", {"temperature": 0}), ews.REVIEW)
    out = await ctx.generate(
        task=DRAFT,
        render=lambda f: f"Facts (JSON): {prompts.to_json(f)}",
        schema=ews.OutreachDraft,
        facts=facts,
        allowed_sources={uuid.UUID(facts["signals"][0]["id"])},
    )
    [[(_, system), (_, human)]] = model.calls
    for secret in ("Amira", "Haddad", "Layla Rahman", "amira@harbour.example"):
        assert secret not in system + human
    assert '"summary": "Two cheques bounced; [PERSON_2] said a buyer paid late."' in human
    assert (
        out.email_body == "Dear Amira,\n\nCould we talk this week?\n\nKind regards,\nLayla Rahman"
    )
    assert out.call_task_title == "Call Amira Haddad at Harbour Tiles"
    assert out.escalation_summary.startswith("Amira Haddad told Layla Rahman")
    llm_event = next(e for e in ctx.tracer.events if e["type"] == "llm")
    assert "[PERSON_2_FIRST]" in llm_event["response"]  # the raw answer, as the model wrote it
    assert [g.guard for g in ctx.last_guards] == [
        "pseudonymisation",
        guards.NUMBER_GROUNDING,  # on the restored text, against the real facts: "2" is grounded
        guards.CLIENT_LANGUAGE,
    ]
    assert all(g.passed for g in ctx.last_guards)


async def test_the_client_language_guard_still_blocks_after_restoring() -> None:
    facts = _draft_facts()
    answer = ews.OutreachDraft(
        email_subject="Your watchlist status",
        email_body="Dear [PERSON_2_FIRST],\n\nCould we talk this week?\n\nRegards,\n[PERSON_1]",
        call_task_title="Call Harbour Tiles",
        escalation_summary="A buyer paid late on two cheques; worth a call.",
        source_record_ids=[],
    )
    ctx = _ctx(llm.ChatModelProvider("anthropic", _ChatModel(answer), "m-1"), ews.REVIEW)
    with pytest.raises(guards.GuardError, match="internal wording"):
        await ctx.generate(
            task=DRAFT,
            render=lambda f: f"Facts (JSON): {prompts.to_json(f)}",
            schema=ews.OutreachDraft,
            facts=facts,
            allowed_sources=set(),
        )
    assert [(g.guard, g.passed) for g in ctx.last_guards] == [
        ("pseudonymisation", True),
        (guards.NUMBER_GROUNDING, True),
        (guards.CLIENT_LANGUAGE, False),
    ]


async def test_a_restored_name_past_a_length_limit_fails_as_a_traced_guard() -> None:
    facts = _draft_facts()
    facts["contact"]["name"] = "Amira bint Abdullah bin Khalid Al-Haddad"
    subject = "Call [PERSON_2] " + "x" * 239  # 255 characters with the token, the limit
    answer = ews.OutreachDraft(
        email_subject=subject,
        email_body="Dear [PERSON_2_FIRST],\n\nCould we talk this week?\n\nRegards,\n[PERSON_1]",
        call_task_title="Call Harbour Tiles",
        escalation_summary="A buyer paid late on two cheques; worth a call.",
        source_record_ids=[],
    )
    ctx = _ctx(llm.ChatModelProvider("anthropic", _ChatModel(answer), "m-1"), ews.REVIEW)
    with pytest.raises(guards.GuardError, match="no longer fits the schema \\(email_subject\\)"):
        await ctx.generate(
            task=DRAFT,
            render=lambda f: f"Facts (JSON): {prompts.to_json(f)}",
            schema=ews.OutreachDraft,
            facts=facts,
            allowed_sources=set(),
        )
    [pseudo] = ctx.last_guards
    assert pseudo.guard == "pseudonymisation" and pseudo.blocking and not pseudo.passed
    assert [f.field for f in pseudo.findings] == ["email_subject"]
    trace = ctx.tracer.events
    assert [e["type"] for e in trace] == ["llm", "guard"]
    assert trace[0]["error"]["type"] == "GuardError"
    assert governance.failure_kind(trace) == "pseudonymisation"


async def test_a_failure_while_masking_is_traced(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(self: minimise.Pseudonyms, value: Any, path: tuple[str, ...] = ()) -> Any:
        raise KeyError("boom")

    monkeypatch.setattr(minimise.Pseudonyms, "mask", broken)
    ctx = _ctx(Recording(), ews.REVIEW)
    with pytest.raises(KeyError):
        await ctx.generate(
            task=DRAFT,
            render=lambda f: prompts.to_json(f),
            schema=ews.OutreachDraft,
            facts=_draft_facts(),
            allowed_sources=set(),
        )
    [event] = ctx.tracer.events
    assert event["type"] == "llm" and event["task"] == DRAFT
    assert event["error"]["type"] == "KeyError"
    assert event["manifest"]["pseudonymised"] is True  # how far it got


CURLY = chr(0x2019)


@pytest.mark.parametrize(
    ("stored", "text", "masked"),
    [
        ("Priya D'Souza", f"Ms D{CURLY}Souza called", "Ms [PERSON_1_LAST] called"),
        (f"Priya D{CURLY}Souza", "Ms D'Souza called", "Ms [PERSON_1_LAST] called"),
        ("Priya D'Souza", "Ms Souza called", "Ms [PERSON_1_LAST_1] called"),
        ("Sean O'Brien", "Mr Brien called", "Mr [PERSON_1_LAST_1] called"),
    ],
)
def test_any_apostrophe_masks_and_the_part_after_one_is_masked_too(
    stored: str, text: str, masked: str
) -> None:
    names = minimise.Pseudonyms([stored])
    assert names.mask(text) == masked
    restored, result = names.restore({"t": masked})
    assert result.findings == []
    assert "PERSON" not in restored["t"]
