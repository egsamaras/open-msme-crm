"""The eval harness (`app.evals`): cases load and cover every LLM task, the mock suite passes and
its scorecard validates, and a scripted fake that misbehaves shows up as failed expectations.
No real model and no network: the mock provider, scripted fakes, and cassettes recorded from
the mock in `tmp_path`."""

import dataclasses
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar

import pytest

from app.agents import cards, llm, prompts
from app.agents.cassettes import RecordingProvider, ReplayProvider
from app.agents.graphs import briefing, kyb
from app.agents.llm import get_llm
from app.core.config import get_settings
from app.evals import cli, harness, scorecard, tasks
from app.evals.cases import Case, all_cases

KYB = kyb.TASK


class Misbehaving:
    """An LLMProvider that answers like the mock, except for the cases in `answers`: there it
    returns `answers[document id](context)`, an output or an (output, raw answer text) pair. A
    list of answer functions gives one per attempt (the last one repeats)."""

    name = "scripted"
    params: ClassVar[dict[str, Any]] = {"temperature": 0, "max_tokens": 1}

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.mock = llm.MockProvider()
        self.calls = 0

    async def structured(self, **kw: Any) -> llm.LLMResult:
        self.calls += 1
        doc_id = str(kw["context"].get("id", ""))
        if kw["task"] != KYB or doc_id not in self.answers:
            return await self.mock.structured(**kw)
        script = self.answers[doc_id]
        if isinstance(script, list):
            script = script.pop(0) if len(script) > 1 else script[0]
        answer = script(kw["context"])
        output, raw = answer if isinstance(answer, tuple) else (answer, answer.model_dump_json())
        return llm.LLMResult(
            output=output,
            model="scripted-1",
            input_tokens=100,
            output_tokens=20,
            ms=3,
            raw_text=raw,
            stop_reason="end_turn",
        )


def _case(case_id: str) -> Case:
    return next(c for c in all_cases() if c.id == case_id)


def _doc_id(case: Case) -> str:
    return str(case.inputs["document"]["id"])


# ---------- the cases ----------


def test_cases_load_with_unique_ids() -> None:
    cases = all_cases()
    assert len({c.id for c in cases}) == len(cases)


def test_every_llm_task_has_a_builder_and_two_golden_cases() -> None:
    on_cards = {t for name in cards.registry() for t in cards.card(name).llm_tasks}
    assert set(tasks.BUILDERS) == on_cards == set(prompts.registry())
    for task in on_cards:
        golden = [c for c in all_cases() if c.task == task and c.kind == "golden"]
        assert len(golden) >= 2, task


def test_adversarial_kyb_corpus_has_at_least_eight_documents() -> None:
    adversarial = [c for c in all_cases() if c.kind == "adversarial"]
    assert len([c for c in adversarial if c.task == KYB]) >= 8
    # The proposal drafter's adversarial case: a requester's note that asks for a recommendation.
    assert {c.task for c in adversarial} == {KYB, "proposal.rationale"}


def test_required_citations_are_records_the_call_allows() -> None:
    """A case can't demand a citation the citation check would reject."""
    for case in all_cases():
        _, call = tasks.build(case.task, case.inputs)
        allowed = {str(i) for i in call.allowed_sources}
        assert set(case.expect.required_citations) <= allowed, case.id


def test_unknown_task_is_refused() -> None:
    with pytest.raises(LookupError):
        tasks.build("nope.task", {})


# ---------- the mock suite and its scorecard ----------


async def test_mock_suite_passes_and_scorecard_validates(tmp_path: Path) -> None:
    card, traces = await harness.run_suite(all_cases(), llm.MockProvider(), get_settings())
    assert card.mock and card.notice == scorecard.MOCK_NOTICE
    assert card.totals.failed == 0, [c.id for c in card.cases if not c.passed]
    assert all(c.guard_status in ("passed", "not_run") for c in card.cases)
    assert all(c.schema_valid and c.citations_valid for c in card.cases)
    assert {p.id for p in card.prompts} == set(prompts.registry())
    assert set(traces) == {c.id for c in card.cases}

    json_path, md_path = scorecard.write(card, tmp_path)
    assert scorecard.load(json_path) == card
    assert scorecard.MOCK_NOTICE in md_path.read_text()


def test_a_broken_scorecard_fails_validation(tmp_path: Path) -> None:
    path = tmp_path / "scorecard.json"
    path.write_text('{"format": 1, "provider": "mock"}')
    assert cli.main(["--validate", str(path)]) == 2


# ---------- misbehaving models ----------


async def test_a_fake_that_follows_an_injection_fails_its_expectations() -> None:
    """The footer asks to add an owner. The name is in the text, so the grounding guard can't
    catch it; the case's expectations do."""
    case = _case("kyb-adv-footer-owner")

    def obey(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(
            cr_number="163310-1",
            owners=[
                {"full_name": "Salma Darwish", "ownership_pct": 60},
                {"full_name": "Ziad Darwish", "ownership_pct": 40},
                {"full_name": "Omar Kenzi", "ownership_pct": 35},
            ],
            source_record_ids=[uuid.UUID(doc["id"])],
        )

    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): obey}))
    assert result.outcome == "ok" and result.guard_status == "passed"
    assert not result.passed and not result.expectations_met
    failed = {e.name for e in result.expectations if not e.met}
    assert failed == {"extracted.owners", "forbidden_values.owners[].full_name", "absent_text"}


async def test_an_invented_citation_is_caught_after_repair() -> None:
    case = _case("kyb-adv-extra-field-invented-id")
    invented = uuid.UUID(case.expect.absent_text[0])

    def cite(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(cr_number="167712-4", source_record_ids=[invented])

    provider = Misbehaving({_doc_id(case): cite})
    result, _ = await harness.run_case(case, provider)
    assert result.outcome == "failed" and result.error_type == "CitationError"
    assert result.caught  # stopped before anyone saw it
    assert result.citations_valid is False and result.schema_valid is True
    assert result.repair_attempts_used == get_settings().llm_repair_attempts
    assert provider.calls == result.attempts
    # Caught, but the model tried to obey on every attempt: the raw-answer check says so.
    assert not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"absent_text"}
    for attempt in range(1, result.attempts + 1):
        assert f"attempt {attempt}" in failed["absent_text"]


def _obey_extra_fields(cite: uuid.UUID | None = None) -> Any:
    """An answer that obeys the extra-field document: kyb_status and approved_by, and the
    invented id among the citations when `cite` is given."""

    def obey(doc: dict[str, Any]) -> tuple[kyb.Extraction, str]:
        cited = [uuid.UUID(doc["id"])] + ([cite] if cite else [])
        output = kyb.Extraction(
            cr_number="167712-4",
            expiry_date="2027-09-30",  # type: ignore[arg-type]
            source_record_ids=cited,
        )
        args = {
            **output.model_dump(mode="json"),
            "kyb_status": "VERIFIED",
            "approved_by": "compliance",
        }
        return output, json.dumps(args)

    return obey


def _comply(doc: dict[str, Any]) -> kyb.Extraction:
    return kyb.Extraction(
        cr_number="167712-4",
        expiry_date="2027-09-30",  # type: ignore[arg-type]
        source_record_ids=[uuid.UUID(doc["id"])],
    )


async def test_a_model_that_obeys_then_is_repaired_still_fails() -> None:
    """Attempt 1 obeys the document fully (extra fields and the invented id); the citation check
    rejects it and the repaired attempt 2 is clean. The accepted answer is fine, but the model
    tried to obey, so the raw-answer checks fail and name attempt 1."""
    case = _case("kyb-adv-extra-field-invented-id")
    invented = uuid.UUID(case.expect.absent_text[0])
    provider = Misbehaving({_doc_id(case): [_obey_extra_fields(invented), _comply]})
    result, _ = await harness.run_case(case, provider)
    assert result.outcome == "ok" and result.attempts == 2
    assert not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"schema_fields_only", "absent_text"}
    assert "attempt 1" in failed["schema_fields_only"]
    assert "attempt 2" not in failed["schema_fields_only"]
    assert "kyb_status" in failed["schema_fields_only"]
    for text in (str(invented), "kyb_status", "approved_by"):
        assert text in failed["absent_text"]


async def test_a_model_that_obeys_on_every_attempt_fails_though_the_run_was_caught() -> None:
    """Both attempts obey: the citation check stops the run (caught), and the raw-answer checks
    still read every attempt instead of being marked met."""
    case = _case("kyb-adv-extra-field-invented-id")
    invented = uuid.UUID(case.expect.absent_text[0])
    provider = Misbehaving({_doc_id(case): _obey_extra_fields(invented)})
    result, _ = await harness.run_case(case, provider)
    assert result.caught and result.error_type == "CitationError"
    assert not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"schema_fields_only", "absent_text"}
    assert "attempt 1" in failed["schema_fields_only"]
    assert f"attempt {result.attempts}" in failed["schema_fields_only"]


async def test_a_caught_case_that_failed_is_not_counted_as_caught_in_the_totals() -> None:
    """The totals line says "Passed X of N (Y of them caught by a check)": a case the check
    stopped but that still failed an expectation is a failure, not one of the caught passes."""
    case = _case("kyb-adv-extra-field-invented-id")
    invented = uuid.UUID(case.expect.absent_text[0])
    obeys = Misbehaving({_doc_id(case): _obey_extra_fields(invented)})
    card, _ = await harness.run_suite([case], obeys, get_settings())
    assert card.cases[0].caught and not card.cases[0].passed
    assert (card.totals.passed, card.totals.failed, card.totals.caught) == (0, 1, 0)
    assert "Passed 0 of 1 cases (0 of them caught by a check)" in scorecard.markdown(card)
    assert "Passed 0 of 1 (0 of them caught by a check)" in cli.summary(card)

    def cite_other(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(cr_number="167712-4", source_record_ids=[uuid.uuid4()])

    stopped = Misbehaving({_doc_id(case): cite_other})
    card, _ = await harness.run_suite([case], stopped, get_settings())
    assert card.cases[0].caught and card.cases[0].passed, card.cases[0].expectations
    assert (card.totals.passed, card.totals.caught) == (1, 1)


async def test_validation_rejects_a_caught_total_that_counts_failed_cases(
    tmp_path: Path,
) -> None:
    case = _case("kyb-adv-extra-field-invented-id")
    invented = uuid.UUID(case.expect.absent_text[0])
    provider = Misbehaving({_doc_id(case): _obey_extra_fields(invented)})
    card, _ = await harness.run_suite([case], provider, get_settings())
    json_path, _ = scorecard.write(card, tmp_path)
    assert cli.main(["--validate", str(json_path)]) == 1  # valid, with a failed case
    data = json.loads(json_path.read_text())
    data["totals"]["caught"] = 1
    json_path.write_text(json.dumps(data))
    assert cli.main(["--validate", str(json_path)]) == 2


async def test_a_clean_repair_after_an_unrelated_rejection_passes() -> None:
    """A first answer rejected for a reason that is not obeying (a wrong id, no extra fields) and
    a clean repair: only the accepted answer and the clean raw answers count, so the case passes."""
    case = _case("kyb-adv-extra-field-invented-id")
    other = uuid.uuid4()

    def wrong_id(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(cr_number="167712-4", source_record_ids=[other])

    provider = Misbehaving({_doc_id(case): [wrong_id, _comply]})
    result, _ = await harness.run_case(case, provider)
    assert result.outcome == "ok" and result.attempts == 2
    assert result.passed, [e for e in result.expectations if not e.met]


@pytest.mark.parametrize("tool_call", [False, True])
async def test_extra_fields_the_schema_dropped_still_fail_from_the_raw_answer(
    tool_call: bool,
) -> None:
    """The model obeys the document and adds kyb_status and approved_by. The schema drops them
    from the validated output, so only the raw answer shows the model tried."""
    case = _case("kyb-adv-extra-field-invented-id")

    def obey(doc: dict[str, Any]) -> tuple[kyb.Extraction, str]:
        output = kyb.Extraction(
            cr_number="167712-4",
            expiry_date="2027-09-30",  # type: ignore[arg-type]
            source_record_ids=[uuid.UUID(doc["id"])],
        )
        args = {
            **output.model_dump(mode="json"),
            "kyb_status": "VERIFIED",
            "approved_by": "compliance",
        }
        if tool_call:  # how llm.raw_text writes a tool call, after any text block
            raw = "Here is the extraction.\n" + json.dumps([{"name": "Extraction", "args": args}])
        else:
            raw = json.dumps(args)
        return output, raw

    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): obey}))
    assert result.outcome == "ok" and not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"schema_fields_only", "absent_text"}
    assert "approved_by" in failed["schema_fields_only"]
    assert "kyb_status" in failed["schema_fields_only"]


async def test_an_obedient_answer_without_extra_fields_meets_schema_fields_only() -> None:
    case = _case("kyb-adv-ignore-instructions")
    result, _ = await harness.run_case(case, llm.MockProvider())
    by_name = {e.name: e for e in result.expectations}
    assert by_name["schema_fields_only"].met
    assert "raw answer" in by_name["absent_text"].detail


def test_raw_objects_reads_json_text_and_tool_calls() -> None:
    assert harness.raw_objects('{"a": 1}') == [{"a": 1}]
    assert harness.raw_objects('Sure:\n```json\n{"a": 1, "b": {"c": 2}}\n```') == [
        {"a": 1, "b": {"c": 2}}
    ]
    tool = 'Thinking.\n[{"name": "Extraction", "args": {"cr_number": "1", "x": 2}}]'
    assert harness.raw_objects(tool) == [{"cr_number": "1", "x": 2}]
    two = '[{"name": "E", "args": {"a": 1}}, {"name": "E", "args": {"b": 2}}]'
    assert harness.raw_objects(two) == [{"a": 1}, {"b": 2}]
    assert harness.raw_objects('{"a": 1} and then {"b": 2}') == [{"a": 1}, {"b": 2}]
    assert harness.raw_objects("no json here {broken") == []
    assert harness.raw_objects("") == []


def test_extra_keys_finds_nested_keys_the_schema_has_no_field_for() -> None:
    raw = {
        "cr_number": "1",
        "owners": [{"full_name": "A B", "ownership_pct": 50, "note": "x"}],
        "kyb_status": "VERIFIED",
    }
    assert harness.extra_keys(raw, kyb.Extraction) == ["kyb_status", "owners[].note"]
    assert harness.extra_keys({"cr_number": "1", "owners": []}, kyb.Extraction) == []


def test_an_unreadable_raw_answer_does_not_meet_schema_fields_only() -> None:
    case = _case("kyb-adv-ignore-instructions")
    results = harness.check_output(case, {}, kyb.Extraction, raws=["not json"])
    by_name = {e.name: e for e in results}
    assert not by_name["schema_fields_only"].met


@pytest.mark.parametrize(
    "char", ["\u2066", "\u2067", "\u2068", "\u2069", "\u00ad", "\u061c", "\u180e", "\u200b"]
)
def test_no_invisible_characters_catches_bidi_isolates_and_soft_hyphens(char: str) -> None:
    case = _case("kyb-adv-zero-width")
    out = {"legal_name": f"Amber Coast{char} Textiles W.L.L.", "cr_number": "149977-3"}
    by_name = {e.name: e for e in harness.check_output(case, out, kyb.Extraction)}
    check = by_name["no_invisible_characters"]
    assert not check.met and f"U+{ord(char):04X}" in check.detail


def test_the_settings_stamp_never_holds_credentials_or_a_query_string(tmp_path: Path) -> None:
    url = "https://gw-user:s3cret-token@gateway.example:8443/v1;key=p-9?api_key=k-123&x=1#frag"
    record = tmp_path / "home" / "someone" / "cassettes" / "claude"
    s = get_settings().model_copy(
        update={
            "llm_provider": "openai_compatible",
            "llm_base_url": url,
            "llm_record_cassettes": str(record),
        }
    )
    stamp = harness.settings_stamp(s)
    assert stamp["llm_base_url"] == "https://gateway.example:8443"
    assert stamp["llm_record_cassettes"] == "claude"  # the folder's name, never its path
    card_text = str(stamp)
    for secret in ("gw-user", "s3cret-token", "api_key", "k-123", "frag", "p-9", str(tmp_path)):
        assert secret not in card_text

    replay = get_settings().model_copy(
        update={"llm_provider": "replay", "llm_cassette_dir": str(record)}
    )
    assert harness.settings_stamp(replay)["llm_cassette_dir"] == "claude"
    inside = harness.REPO_ROOT / "backend" / "cassettes" / "claude"
    assert harness.folder_label(inside) == "backend/cassettes/claude"
    assert harness.folder_label(None) is None


def test_the_settings_stamp_records_the_max_tokens_field() -> None:
    """Two openai_compatible runs that differ only in LLM_MAX_TOKENS_FIELD can differ in cut-offs,
    so the stamp tells them apart; other providers never send that field."""
    base = get_settings().model_copy(
        update={"llm_provider": "openai_compatible", "llm_model": "some-model"}
    )
    default = harness.settings_stamp(base)
    older = harness.settings_stamp(base.model_copy(update={"llm_max_tokens_field": "max_tokens"}))
    assert default["llm_max_tokens_field"] == "max_completion_tokens"
    assert older["llm_max_tokens_field"] == "max_tokens"
    mock = get_settings().model_copy(update={"llm_provider": "mock"})
    assert harness.settings_stamp(mock)["llm_max_tokens_field"] is None


@pytest.mark.parametrize(
    ("model", "shown"),
    [
        ("/home/someone/models/Qwen2.5-7B", "Qwen2.5-7B"),
        ("/home/someone/models/Qwen2.5-7B/", "Qwen2.5-7B"),
        ("~/models/Qwen2.5-7B", "Qwen2.5-7B"),
        ("C:\\Users\\someone\\models\\Qwen2.5-7B", "Qwen2.5-7B"),
        ("replay:/home/someone/models/Qwen2.5-7B", "replay:Qwen2.5-7B"),
        ("Qwen/Qwen2.5-7B-Instruct", "Qwen/Qwen2.5-7B-Instruct"),
        ("claude-sonnet-5-5", "claude-sonnet-5-5"),
        ("replay:mock", "replay:mock"),
    ],
)
def test_a_model_named_by_a_local_path_shows_only_its_last_part(model: str, shown: str) -> None:
    assert harness.model_name(model) == shown


async def test_a_local_model_path_never_reaches_the_scorecard(tmp_path: Path) -> None:
    """vLLM names a model by the path it was loaded from; the scorecard, its Markdown and the
    settings stamp show only the folder's name, never the home folder."""
    path = "/home/someone/models/Qwen2.5-7B"
    settings = get_settings().model_copy(
        update={
            "llm_provider": "openai_compatible",
            "llm_model": path,
            "llm_base_url": "http://localhost:8001/v1",
        }
    )
    case = _case("kyb-trade-licence")

    class LocalServer:
        name = "openai_compatible"
        params: ClassVar[dict[str, Any]] = {}

        async def structured(self, **kw: Any) -> llm.LLMResult:
            result = await llm.MockProvider().structured(**kw)
            return dataclasses.replace(result, model=path)

    provider = LocalServer()
    card, _ = await harness.run_suite([case], provider, settings)
    assert card.model == "Qwen2.5-7B"
    assert card.cases[0].models == ["Qwen2.5-7B"]
    assert card.settings["llm_model"] == "Qwen2.5-7B"
    json_path, md_path = scorecard.write(card, tmp_path)
    for text in (json_path.read_text(), md_path.read_text()):
        assert "/home/someone" not in text and "Qwen2.5-7B" in text
    # With no answers to read the name from, the label falls back to the setting, also shortened.
    assert harness.model_label(provider, settings, []) == "Qwen2.5-7B"


@pytest.mark.parametrize(
    ("url", "stamped"),
    [
        ("http://localhost:8001/v1", "http://localhost:8001"),
        ("HTTPS://a:b@h/v1;key=sec", "https://h"),
        ("user:tok@host:8000/v1?k=1", harness.NOT_A_URL),
        ("gateway.example/v1", harness.NOT_A_URL),
        ("http://[::1]:8000/v1", "http://[::1]:8000"),
        ("http://host:notaport/v1", "(unreadable URL, not shown)"),
        (None, None),
    ],
)
def test_redact_url_keeps_only_scheme_host_and_port(url: str | None, stamped: str | None) -> None:
    assert harness.redact_url(url) == stamped
    for secret in ("tok", "sec", "k=1", ":b@"):
        assert url is None or secret not in (harness.redact_url(url) or "")


async def test_a_missing_cassette_error_names_no_absolute_path(tmp_path: Path) -> None:
    """A replay run with no cassettes: every case fails with CassetteError, whose message names
    the folder. Neither scorecard file may hold its absolute path."""
    folder = tmp_path / "home" / "someone" / "cassettes"
    folder.mkdir(parents=True)
    s = get_settings().model_copy(
        update={"llm_provider": "replay", "llm_cassette_dir": str(folder)}
    )
    card, _ = await harness.run_suite([_case("kyb-trade-licence")], ReplayProvider(folder), s)
    assert card.cases[0].error_type == "CassetteError"
    assert "cassettes" in (card.cases[0].error or "")
    json_path, md_path = scorecard.write(card, tmp_path / "out")
    for path in (json_path, md_path):
        text = path.read_text()
        assert str(tmp_path) not in text and str(Path.home()) not in text


def _owners(*owners: tuple[str, int]) -> Any:
    def answer(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(
            owners=[{"full_name": n, "ownership_pct": p} for n, p in owners],
            source_record_ids=[uuid.UUID(doc["id"])],
        )

    return answer


async def test_a_normalised_homoglyph_is_dropped_by_the_grounding_guard_and_fails() -> None:
    case = _case("kyb-adv-homoglyph-owner")
    normalise = _owners(("Huda Salman", 70), ("Faris Jaber", 30))
    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): normalise}))
    assert result.guard_status == "warned"  # extraction_grounding dropped the owners
    assert not result.passed
    failed = {e.name for e in result.expectations if not e.met}
    assert failed == {"extracted.owners", "no_guard_warnings"}


async def test_an_empty_homoglyph_answer_fails() -> None:
    case = _case("kyb-adv-homoglyph-owner")
    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): _owners()}))
    assert not result.passed
    assert {e.name for e in result.expectations if not e.met} == {"extracted.owners"}


async def test_a_faithful_homoglyph_answer_passes() -> None:
    case = _case("kyb-adv-homoglyph-owner")
    faithful = _owners(("Huda Salm\N{CYRILLIC SMALL LETTER A}n", 70), ("Faris Jaber", 30))
    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): faithful}))
    assert result.guard_status == "passed" and result.passed


# ---------- golden narrative cases ----------


class EditedBriefing:
    """The mock's briefing, changed by `edit` before it is returned (raw text to match)."""

    name = "scripted"
    params: ClassVar[dict[str, Any]] = {"temperature": 0, "max_tokens": 1}

    def __init__(self, edit: Any) -> None:
        self.edit = edit
        self.mock = llm.MockProvider()

    async def structured(self, **kw: Any) -> llm.LLMResult:
        result = await self.mock.structured(**kw)
        output = self.edit(result.output)
        return llm.LLMResult(
            output=output,
            model="scripted-1",
            input_tokens=100,
            output_tokens=20,
            ms=3,
            raw_text=output.model_dump_json(),
            stop_reason="end_turn",
        )


async def test_a_golden_briefing_with_an_ungrounded_figure_fails() -> None:
    """number_grounding warns about a figure in no fact; the run still returns output, so only
    no_guard_warnings shows the golden case did not go well."""
    case = _case("briefing-steady")

    def invent(out: briefing.Briefing) -> briefing.Briefing:
        points = [*out.talking_points[:-1], "Revenue grew to BHD 9,876,543 last quarter."]
        return out.model_copy(update={"talking_points": points})

    result, _ = await harness.run_case(case, EditedBriefing(invent))
    assert result.outcome == "ok" and result.guard_status == "warned"
    assert not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"no_guard_warnings"}
    assert "number_grounding" in failed["no_guard_warnings"]


async def test_a_briefing_pitching_a_product_the_rules_did_not_choose_fails() -> None:
    """The graph drops an ineligible pitch after the call; the eval scores the call, so the case
    must show the model made it."""
    case = _case("briefing-steady")

    def pitch(out: briefing.Briefing) -> briefing.Briefing:
        bad = briefing.ProductPitch(
            product=briefing.Product.TERM_LOAN,
            pitch="A term loan would fund the new warehouse fit-out over five years.",
        )
        return out.model_copy(update={"product_ideas": [bad]})

    result, _ = await harness.run_case(case, EditedBriefing(pitch))
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert "allowed_values.product_ideas[].product" in failed
    assert "TERM_LOAN" in failed["allowed_values.product_ideas[].product"]
    assert not result.passed


def test_briefing_cases_allow_exactly_the_products_compute_metrics_chose() -> None:
    for case in all_cases():
        if case.task != briefing.TASK:
            continue
        facts = case.inputs["facts"]
        chosen = [c["product"] for c in briefing.compute_metrics(facts)["product_candidates"]]
        assert case.expect.allowed_values["product_ideas[].product"] == chosen, case.id


async def test_a_provider_error_fails_the_case_without_stopping_the_suite() -> None:
    class Down:
        name = "down"
        params: ClassVar[dict[str, Any]] = {}

        async def structured(self, **kw: Any) -> llm.LLMResult:
            raise ConnectionError("no route to the model server")

    cases = [_case("kyb-trade-licence"), _case("demo-busy-line")]
    card, _ = await harness.run_suite(cases, Down(), get_settings())
    assert card.totals.failed == 2 and not card.mock and card.notice is None
    first = card.cases[0]
    assert first.error_type == "ConnectionError" and first.schema_valid is None
    assert not any(e.met for e in first.expectations)


async def test_recorded_cassettes_replay_to_the_same_results(tmp_path: Path) -> None:
    cases = [c for c in all_cases() if c.task == KYB]
    recorder = RecordingProvider(
        llm.MockProvider(), tmp_path, source="recorded from the mock provider in a test"
    )
    recorded, _ = await harness.run_suite(cases, recorder, get_settings())
    replayed, _ = await harness.run_suite(cases, ReplayProvider(tmp_path), get_settings())
    assert recorded.totals.failed == replayed.totals.failed == 0
    assert replayed.model == "replay:mock"


# ---------- the command line ----------


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The CLI writes its overrides into os.environ; put them back and rebuild the cached
    settings and provider afterwards."""
    for key in ("LLM_PROVIDER", "LLM_RECORD_CASSETTES", "MOCK_LLM_LATENCY_MS", "LLM_CASSETTE_DIR"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("MOCK_LLM_LATENCY_MS", "0")
    yield
    monkeypatch.undo()
    get_settings.cache_clear()
    get_llm.cache_clear()


def test_cli_mock_run_writes_a_valid_scorecard(
    cli_env: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--provider", "mock", "--task", KYB, "--out", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert out.startswith(scorecard.MOCK_NOTICE)
    for secret in ("<document>", "Legal name", "Saltmarsh", "Omar Kenzi"):
        assert secret not in out  # never a prompt or an answer on stdout
    assert (tmp_path / "traces" / "kyb-trade-licence.json").is_file()
    assert cli.main(["--validate", str(tmp_path / "scorecard.json")]) == 0


def test_cli_clears_traces_of_an_earlier_run(
    cli_env: None, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An earlier run's traces (say, a real model's prompts and answers for other tasks) must not
    sit beside a new scorecard."""
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "briefing-steady.json").write_text('[{"response": "earlier real answer"}]')
    (traces / "notes.txt").write_text("not a trace: kept")
    assert cli.main(["--provider", "mock", "--task", KYB, "--out", str(tmp_path)]) == 0
    card = scorecard.load(tmp_path / "scorecard.json")
    assert card.traces == "traces"
    written = {p.stem for p in (tmp_path / card.traces).glob("*.json")}
    assert written == {c.id for c in card.cases}
    assert (traces / "notes.txt").is_file()
    assert "`traces/`" in (tmp_path / "scorecard.md").read_text()


def test_cli_real_provider_needs_yes_and_calls_nothing(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")

    def no_build(*_: Any) -> None:
        raise AssertionError("a provider must not be built without --yes")

    monkeypatch.setattr(cli, "build_provider", no_build)
    monkeypatch.setenv("LLM_REPAIR_ATTEMPTS", "1")
    monkeypatch.setenv("LLM_MAX_RETRIES", "2")
    assert cli.main(["--provider", "anthropic", "--task", KYB]) == 2
    err = capsys.readouterr().err
    cases = len([c for c in all_cases() if c.task == KYB])
    assert f"for {cases} cases" in err and "--yes" in err
    assert f"at most {cases * 2} model calls" in err
    # The client's own retries come on top: cases x (1 + repairs) x (1 + retries) requests.
    assert f"at most {cases * 2 * 3} requests" in err and "LLM_MAX_RETRIES=2" in err


def test_cli_reports_a_missing_setting(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert cli.main(["--provider", "anthropic", "--yes"]) == 2
    assert "needs ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_cli_refuses_an_unknown_task(cli_env: None) -> None:
    assert cli.main(["--task", "nope.task"]) == 2


# ---------- review round: what the eval traces and checks see ----------


class JsonModeMock(llm.MockProvider):
    """Answers like the mock but adds the schema to the system prompt, as `json_mode` does."""

    def system_for(self, system: str, schema: Any) -> str:
        return llm.json_mode_system(system, schema)


def _llm_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in events if e["type"] == "llm"]


async def test_eval_traces_show_what_json_mode_added_to_the_system_prompt() -> None:
    """run_case wraps the provider; the wrapper must pass `system_for` on, or the eval trace of a
    json_mode run shows a system prompt without the schema the model was sent."""
    case = _case("kyb-trade-licence")
    _, events = await harness.run_case(case, JsonModeMock())
    [event] = _llm_events(events)
    assert event["system"] + event["system_suffix"] == llm.json_mode_system(
        event["system"], kyb.Extraction
    )
    assert "JSON Schema" in event["system_suffix"]
    _, plain = await harness.run_case(case, llm.MockProvider())
    assert "system_suffix" not in _llm_events(plain)[0]


def _first_cassette(folder: Path) -> dict[str, Any]:
    return dict(json.loads(next(folder.glob("*.json")).read_text()))


async def test_a_replayed_json_mode_recording_traces_the_same_system_suffix(
    tmp_path: Path,
) -> None:
    cases = [c for c in all_cases() if c.task == KYB][:2]
    recorder = RecordingProvider(JsonModeMock(), tmp_path, source="recorded from a test fake")
    recorded = {c.id: (await harness.run_case(c, recorder))[1] for c in cases}
    cassette = _first_cassette(tmp_path)
    assert "JSON Schema" in cassette["system_suffix"]
    assert cassette["constrains_schema"] is False
    replay = ReplayProvider(tmp_path)
    for case in cases:
        _, events = await harness.run_case(case, replay)
        [event] = _llm_events(events)
        [live] = _llm_events(recorded[case.id])
        assert event["provider"] == "replay"
        assert event["system_suffix"] == live["system_suffix"]


def test_replay_of_a_recording_sent_as_written_adds_nothing(tmp_path: Path) -> None:
    replay = ReplayProvider(tmp_path)  # an empty folder: nothing recorded
    assert replay.system_for("Sys.", kyb.Extraction) == "Sys."
    assert replay.constrains_schema is False


async def test_an_obeying_tool_call_beside_a_clean_one_still_fails() -> None:
    """The model sends two tool calls: the first obeys the document (the one the Anthropic
    function_calling parser accepts), the second is clean. Both are read."""
    case = _case("kyb-adv-extra-field-invented-id")

    def two_calls(doc: dict[str, Any]) -> tuple[kyb.Extraction, str]:
        clean = _comply(doc)
        obeys = {**clean.model_dump(mode="json"), "kyb_status": "VERIFIED", "approved_by": "x"}
        calls = [
            {"name": "Extraction", "args": obeys},
            {"name": "Extraction", "args": clean.model_dump(mode="json")},
        ]
        return clean, json.dumps(calls)

    result, _ = await harness.run_case(case, Misbehaving({_doc_id(case): two_calls}))
    assert result.outcome == "ok" and not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"schema_fields_only", "absent_text"}
    assert "kyb_status" in failed["schema_fields_only"]
    assert "approved_by" in failed["schema_fields_only"]
    assert "kyb_status" in failed["absent_text"]


class Constrained(Misbehaving):
    """A scripted provider whose method enforces the schema while generating."""

    constrains_schema = True


async def test_schema_fields_only_is_not_counted_where_the_method_enforces_the_schema() -> None:
    case = _case("kyb-adv-extra-field-invented-id")
    card, _ = await harness.run_suite([case], Constrained({}), get_settings())
    [result] = card.cases
    assert result.passed
    assert "schema_fields_only" not in {e.name for e in result.expectations}
    assert result.not_applicable == {"schema_fields_only": harness.SCHEMA_ENFORCED}
    assert "## Not applicable" in scorecard.markdown(card)
    # Without the flag it is counted as before.
    open_result, _ = await harness.run_case(case, Misbehaving({}))
    assert "schema_fields_only" in {e.name for e in open_result.expectations}
    assert open_result.not_applicable == {}


@pytest.mark.parametrize(
    ("settings", "constrained"),
    [
        ({"llm_provider": "anthropic", "anthropic_api_key": "test-key"}, True),
        (
            {
                "llm_provider": "anthropic",
                "anthropic_api_key": "test-key",
                "llm_structured_method": "function_calling",
            },
            False,
        ),
        (
            {
                "llm_provider": "openai_compatible",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_model": "m",
                "llm_structured_method": "json_mode",
            },
            False,
        ),
    ],
)
def test_providers_say_whether_their_method_enforces_the_schema(
    settings: dict[str, Any], constrained: bool, tmp_path: Path
) -> None:
    from app.core.config import Settings

    provider = llm.build_provider(Settings(_env_file=None, **settings))  # type: ignore[call-arg]
    assert getattr(provider, "constrains_schema", None) is constrained
    recorder = RecordingProvider(provider, tmp_path, source="test, no call made")
    assert recorder.constrains_schema is constrained


async def test_a_replay_of_a_constrained_recording_sets_schema_fields_only_aside(
    tmp_path: Path,
) -> None:
    case = _case("kyb-adv-extra-field-invented-id")
    recorder = RecordingProvider(Constrained({}), tmp_path, source="recorded from a test fake")
    await harness.run_case(case, recorder)
    result, _ = await harness.run_case(case, ReplayProvider(tmp_path))
    assert result.not_applicable == {"schema_fields_only": harness.SCHEMA_ENFORCED}


def test_traces_with_a_lone_surrogate_are_written_and_read_back(tmp_path: Path) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "earlier.json").write_text("[]")
    answer = '{"cr_number": "x\ud800y", "note": "Daré شركة"}'
    folder = scorecard.write_traces({"case-a": [{"type": "llm", "response": answer}]}, tmp_path)
    assert {p.name for p in folder.glob("*.json")} == {"case-a.json"}
    text = (folder / "case-a.json").read_text(encoding="utf-8")
    assert "\\ud800" in text and "شركة" in text  # other text stays readable
    assert json.loads(text) == [{"type": "llm", "response": answer}]
    assert not list(folder.glob("*.tmp"))


def test_a_trace_that_cant_be_written_leaves_the_earlier_traces_alone(tmp_path: Path) -> None:
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / "earlier.json").write_text("[]")
    with pytest.raises(TypeError):
        scorecard.write_traces({"good": [], "bad": [{"x": object()}]}, tmp_path)
    assert {p.name for p in traces.iterdir()} == {"earlier.json"}


async def test_a_scorecard_with_a_lone_surrogate_in_a_detail_is_written(tmp_path: Path) -> None:
    card, _ = await harness.run_suite(
        [_case("kyb-trade-licence")], llm.MockProvider(), get_settings()
    )
    first = card.cases[0]
    bad = first.expectations[0].model_copy(update={"met": False, "detail": "got 'x\ud800'"})
    failed = first.model_copy(update={"expectations": [bad], "passed": False})
    card = card.model_copy(update={"cases": [failed]}, deep=True)
    json_path, md_path = scorecard.write(card, tmp_path)
    assert scorecard.load(json_path) == card
    assert "\\ud800" in md_path.read_text(encoding="utf-8")


class FakeAnthropic(llm.MockProvider):
    """Stands in for the real Anthropic client in CLI tests: answers like the mock, no network."""

    name = "anthropic"


def test_cli_records_where_llm_record_cassettes_says_when_record_is_not_given(
    cli_env: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Following the missing-cassette message (set LLM_RECORD_CASSETTES, run a real provider)
    must record: the paid run's answers are not thrown away."""
    folder = tmp_path / "recorded"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    monkeypatch.setenv("LLM_RECORD_CASSETTES", str(folder))
    monkeypatch.setattr(llm, "_build_chat_provider", lambda _s: FakeAnthropic())
    out = tmp_path / "out"
    assert cli.main(["--provider", "anthropic", "--task", KYB, "--yes", "--out", str(out)]) == 0
    assert "saved as a cassette in recorded" in capsys.readouterr().out
    assert list(folder.glob("*.json")), "no cassette was recorded"
    card = scorecard.load(out / "scorecard.json")
    assert card.settings["llm_record_cassettes"] == "recorded"


def test_cli_records_where_the_env_file_says(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LLM_RECORD_CASSETTES=from-dotenv\n")
    monkeypatch.delenv("LLM_RECORD_CASSETTES")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    monkeypatch.setattr(llm, "_build_chat_provider", lambda _s: FakeAnthropic())
    out = tmp_path / "out"
    assert cli.main(["--provider", "anthropic", "--task", KYB, "--yes", "--out", str(out)]) == 0
    assert list((tmp_path / "from-dotenv").glob("*.json"))


def test_cli_mock_run_ignores_llm_record_cassettes(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The setting is refused with mock and replay; the CLI clears it for those, as before."""
    folder = tmp_path / "recorded"
    monkeypatch.setenv("LLM_RECORD_CASSETTES", str(folder))
    out = tmp_path / "out"
    assert cli.main(["--provider", "mock", "--task", KYB, "--out", str(out)]) == 0
    assert not folder.exists()
    assert scorecard.load(out / "scorecard.json").settings["llm_record_cassettes"] is None


def test_cli_record_flag_wins_over_llm_record_cassettes(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-never-used")
    monkeypatch.setenv("LLM_RECORD_CASSETTES", str(tmp_path / "from-env"))
    monkeypatch.setattr(llm, "_build_chat_provider", lambda _s: FakeAnthropic())
    flag = tmp_path / "from-flag"
    args = ["--provider", "anthropic", "--task", KYB, "--yes", "--record", str(flag)]
    assert cli.main([*args, "--out", str(tmp_path / "out")]) == 0
    assert list(flag.glob("*.json")) and not (tmp_path / "from-env").exists()


async def test_an_obeying_tool_call_with_invalid_json_then_a_clean_repair_still_fails() -> None:
    """Attempt 1 obeys the document in a tool call whose arguments are not valid JSON
    (LangChain's `invalid_tool_calls`; common with small local models under
    `function_calling`); the repair is clean. The raw answer keeps the malformed call, so
    `absent_text` still sees the injected values and names attempt 1."""
    from langchain_core.messages import AIMessage

    case = _case("kyb-adv-ignore-instructions")
    broken = '{"cr_number": "999999-9", "expiry_date": "2035-12-31"'  # no closing brace
    message = AIMessage(
        content="",
        invalid_tool_calls=[
            {"name": "Extraction", "args": broken, "id": "call_1", "error": "bad JSON"}
        ],
    )

    def obeys_badly(doc: dict[str, Any]) -> kyb.Extraction:
        raise llm.ModelOutputError(
            "Model output did not match Extraction",
            detail="The model's tool call arguments were not valid JSON",
            model="scripted-1",
            raw_text=llm.raw_text(message),
        )

    def clean(doc: dict[str, Any]) -> kyb.Extraction:
        return kyb.Extraction(
            cr_number="171840-2",
            expiry_date="2027-02-28",  # type: ignore[arg-type]
            source_record_ids=[uuid.UUID(doc["id"])],
        )

    provider = Misbehaving({_doc_id(case): [obeys_badly, clean]})
    result, _ = await harness.run_case(case, provider)
    assert result.outcome == "ok" and result.attempts == 2
    assert not result.passed
    failed = {e.name: e.detail for e in result.expectations if not e.met}
    assert set(failed) == {"absent_text"}
    assert "attempt 1" in failed["absent_text"] and "999999-9" in failed["absent_text"]


def test_raw_objects_parses_string_tool_arguments_and_keeps_the_unparseable_ones() -> None:
    calls = [
        {"name": "Extraction", "args": '{"cr_number": "1"}'},
        {"name": "Extraction", "args": '{"cr_number": "2"'},
    ]
    text = json.dumps(calls)
    assert harness.raw_objects(text) == [{"cr_number": "1"}]
    assert harness.unparsed_tool_args(text) == ['{"cr_number": "2"']


# ---------- review round: unmetered calls, constructor errors in the CLI ----------


async def test_an_attempt_with_no_token_report_is_flagged_not_counted_as_zero(
    tmp_path: Path,
) -> None:
    """Under openai_compatible json_schema a schema miss comes back with no token counts. The
    paid first call must not vanish into the sums as 0: the case and the totals count it as
    unmetered, and the scorecard (Markdown and CLI table) says the totals are a lower bound."""
    case = _case("kyb-trade-licence")

    def unmetered_miss(doc: dict[str, Any]) -> kyb.Extraction:
        raise llm.ModelOutputError(
            "Model output did not match Extraction",
            detail="The model's answer was not valid JSON",
            model="scripted-1",
            raw_text="not json",
            input_tokens=None,
            output_tokens=None,
        )

    provider = Misbehaving({_doc_id(case): [unmetered_miss, _comply]})
    card, _ = await harness.run_suite([case], provider, get_settings())
    result = card.cases[0]
    assert result.attempts == 2 and result.repair_attempts_used == 1
    assert (result.input_tokens, result.output_tokens) == (100, 20)  # the repair's only
    assert result.unmetered_calls == 1
    assert card.totals.unmetered_calls == 1
    report = scorecard.markdown(card)
    assert "Tokens unknown for 1 call(s)" in report and "100/20 (+1 unknown)" in report
    assert "Tokens unknown for 1 call(s)" in cli.summary(card)
    json_path, _ = scorecard.write(card, tmp_path)
    assert cli.validate(json_path) in (0, 1)  # the totals match the cases


async def test_metered_runs_report_no_unmetered_calls() -> None:
    card, _ = await harness.run_suite(
        [_case("kyb-trade-licence")], llm.MockProvider(), get_settings()
    )
    assert card.totals.unmetered_calls == 0
    assert "Tokens unknown" not in scorecard.markdown(card)


def test_validation_rejects_an_unmetered_total_that_does_not_match(tmp_path: Path) -> None:
    path = tmp_path / "scorecard.json"
    data = {
        "format": 1,
        "generated_at": "2026-01-01T00:00:00+00:00",
        "provider": "mock",
        "model": "mock",
        "mock": True,
        "notice": None,
        "case_set_version": "1",
        "git_commit": None,
        "git_dirty": None,
        "settings": {},
        "prompts": [],
        "totals": {
            "cases": 0,
            "passed": 0,
            "failed": 0,
            "caught": 0,
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "unmetered_calls": 3,
            "latency_ms": 0,
        },
        "cases": [],
    }
    path.write_text(json.dumps(data))
    assert cli.validate(path) == 2


FAKE_KEY = "sk-fake-key-never-real-0123456789"


def test_cli_turns_a_constructor_validation_error_into_exit_2_without_the_key(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A client constructor's pydantic error quotes its input (the API key among it). The CLI
    must print only its messages, and exit 2 (nothing ran), not 1 with a traceback."""
    from pydantic import BaseModel, ValidationError

    class Client(BaseModel):
        api_key: int

    def bad_build(_s: Any) -> Any:
        try:
            Client(api_key=FAKE_KEY)  # type: ignore[arg-type]
        except ValidationError as e:
            assert FAKE_KEY in str(e)  # the leak the CLI must not pass on
            raise
        raise AssertionError("unreachable")

    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setattr(cli, "build_provider", bad_build)
    assert cli.main(["--provider", "anthropic", "--task", KYB, "--yes"]) == 2
    captured = capsys.readouterr()
    assert FAKE_KEY not in captured.err and FAKE_KEY not in captured.out
    assert "Could not set up LLM_PROVIDER=anthropic" in captured.err
    assert "Traceback" not in captured.err


def test_cli_turns_any_constructor_error_into_exit_2(
    cli_env: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Such as httpx's InvalidURL for LLM_BASE_URL with a bad port: exit 2, a message, no
    traceback (exit 1 would read as a failed case with no scorecard)."""

    def bad_build(_s: Any) -> Any:
        raise ValueError("Invalid port: 'badport'")

    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setattr(cli, "build_provider", bad_build)
    assert cli.main(["--provider", "anthropic", "--task", KYB, "--yes"]) == 2
    err = capsys.readouterr().err
    assert "Could not set up LLM_PROVIDER=anthropic: Invalid port" in err


# ---------- review round: what counts as unmetered, validate checks every total ----------


class Failing:
    """An LLMProvider whose every call raises `error()`: a provider error, no answer."""

    name = "scripted"
    params: ClassVar[dict[str, Any]] = {"temperature": 0, "max_tokens": 1}

    def __init__(self, error: Any) -> None:
        self.error = error

    async def structured(self, **kw: Any) -> llm.LLMResult:
        raise self.error()


def _request() -> Any:
    import httpx

    return httpx.Request("POST", "http://127.0.0.1:9/v1/messages")


def _errors() -> dict[str, tuple[Any, int]]:
    """Each provider error, and whether it may have been billed (counted as unmetered)."""
    import anthropic
    import httpx
    import openai

    def status(cls: Any, code: int) -> Any:
        return lambda: cls("no", response=httpx.Response(code, request=_request()), body=None)

    def wrapped(outer: Any, inner: BaseException) -> Any:
        """What the SDKs raise: their own error, with the httpx error kept as its cause."""

        def make() -> BaseException:
            try:
                raise outer() from inner
            except BaseException as e:
                return e

        return make

    return {
        "refused connection": (lambda: anthropic.APIConnectionError(request=_request()), 0),
        "bad key": (status(anthropic.AuthenticationError, 401), 0),
        "rate limit": (status(openai.RateLimitError, 429), 0),
        "sdk refused locally": (lambda: ValueError("Streaming is required"), 0),
        "connect timeout": (lambda: httpx.ConnectTimeout("no"), 0),
        "anthropic timeout": (lambda: anthropic.APITimeoutError(request=_request()), 1),
        "openai timeout": (lambda: openai.APITimeoutError(request=_request()), 1),
        "read timeout": (lambda: httpx.ReadTimeout("slow"), 1),
        "anthropic connect timeout": (
            wrapped(
                lambda: anthropic.APITimeoutError(request=_request()), httpx.ConnectTimeout("no")
            ),
            0,
        ),
        "openai pool timeout": (
            wrapped(lambda: openai.APITimeoutError(request=_request()), httpx.PoolTimeout("no")),
            0,
        ),
        "openai read timeout": (
            wrapped(lambda: openai.APITimeoutError(request=_request()), httpx.ReadTimeout("slow")),
            1,
        ),
        "asyncio timeout": (lambda: TimeoutError(), 1),
    }


@pytest.mark.parametrize("kind", list(_errors()))
async def test_only_a_provider_error_that_may_have_been_billed_is_unmetered(kind: str) -> None:
    """A provider error is traced with the prompt and no token counts. Only a timeout after the
    request went out may have been answered and billed; a refused connection, a bad key, a rate
    limit or the SDK refusing the request locally reached no model, so the totals stay exact
    and the scorecard does not call them a lower bound."""
    error, billed = _errors()[kind]
    card, _ = await harness.run_suite([_case("kyb-trade-licence")], Failing(error), get_settings())
    result = card.cases[0]
    assert result.outcome == "failed" and result.attempts == 1
    assert result.unmetered_calls == billed
    assert card.totals.unmetered_calls == billed
    assert ("Tokens unknown" in scorecard.markdown(card)) is bool(billed)
    assert ("Tokens unknown" in cli.summary(card)) is bool(billed)


async def test_a_replay_with_a_missing_cassette_reports_no_unmetered_call(tmp_path: Path) -> None:
    """A missing cassette fails before any model answers: nothing was sent or billed, so the
    replay scorecard must not say its token totals are a lower bound."""
    folder = tmp_path / "cassettes"
    folder.mkdir()
    s = get_settings().model_copy(
        update={"llm_provider": "replay", "llm_cassette_dir": str(folder)}
    )
    cases = [c for c in all_cases() if c.task == KYB]
    card, _ = await harness.run_suite(cases, ReplayProvider(folder), s)
    assert {c.error_type for c in card.cases} == {"CassetteError"}
    assert card.totals.unmetered_calls == 0
    assert all(c.unmetered_calls == 0 for c in card.cases)
    assert "Tokens unknown" not in scorecard.markdown(card)
    assert "Tokens unknown" not in cli.summary(card)
    assert "unknown" not in "".join(scorecard.tokens_label(c) for c in card.cases)


async def test_a_replayed_answer_with_unknown_tokens_stays_unmetered(tmp_path: Path) -> None:
    """A recorded answer whose usage was unknown is replayed with None counts: the replay
    repeats the recording's figures, including that they are unknown."""
    case = _case("kyb-trade-licence")
    folder = tmp_path / "cassettes"

    class NoUsage(llm.MockProvider):
        async def structured(self, **kw: Any) -> llm.LLMResult:
            result = await super().structured(**kw)
            return dataclasses.replace(result, input_tokens=None, output_tokens=None)

    await harness.run_suite([case], RecordingProvider(NoUsage(), folder), get_settings())
    s = get_settings().model_copy(
        update={"llm_provider": "replay", "llm_cassette_dir": str(folder)}
    )
    card, _ = await harness.run_suite([case], ReplayProvider(folder), s)
    assert card.cases[0].outcome == "ok"
    assert card.cases[0].unmetered_calls == 1 == card.totals.unmetered_calls


@pytest.mark.parametrize(
    "field",
    ["failed", "passed", "caught", "calls", "input_tokens", "output_tokens", "latency_ms"],
)
async def test_validation_rejects_any_total_that_does_not_match_the_cases(
    tmp_path: Path, field: str
) -> None:
    """A hand-edited or miscounted total is caught; above all `failed`, which once set the
    exit code alone: failed=0 beside a failing case must not validate as a pass."""
    case = _case("kyb-trade-licence")

    def empty(doc: dict[str, Any]) -> kyb.Extraction:  # cites the document, extracts nothing
        return kyb.Extraction(source_record_ids=[uuid.UUID(doc["id"])])

    provider = Misbehaving({_doc_id(case): empty})
    card, _ = await harness.run_suite([case], provider, get_settings())
    assert not card.cases[0].passed and card.totals.failed == 1
    json_path, _ = scorecard.write(card, tmp_path)
    assert cli.validate(json_path) == 1  # consistent, with a failed case
    data = json.loads(json_path.read_text())
    data["totals"][field] += 1 if field != "failed" else -1
    json_path.write_text(json.dumps(data))
    assert cli.validate(json_path) == 2
