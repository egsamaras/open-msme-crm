"""Versioned prompts, real JSON payloads, the full LLM trace and the fingerprint on approvals."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, ClassVar

import pytest
from httpx import AsyncClient
from pydantic import BaseModel

from app.agents import llm, prompts, runtime
from app.agents.context import TRACE_TEXT_CAP
from app.agents.graphs import briefing, cam, demo_followup, ews, kyb
from app.api.routes.agents import model_fingerprint
from app.db.seed import sid
from tests.conftest import login

FALCON = sid("company", "falcon-steel")
TASKS = {
    demo_followup.TASK,
    briefing.TASK,
    cam.TASK,
    f"{ews.REVIEW}.root_cause",
    f"{ews.REVIEW}.draft",
    kyb.TASK,
    "proposal.rationale",
}
DEMO_PROMPT_HASH = "4cf4c8801867"  # first 12 hex digits; edit a prompt -> bump its version too


# ---------- registry ----------


def test_every_llm_task_has_a_versioned_prompt_and_a_mock() -> None:
    reg = prompts.registry()
    assert set(reg) == TASKS
    for task, p in reg.items():
        assert p.id == task and p.version and p.purpose and p.system
        assert task in llm._MOCK_HANDLERS
        assert len(p.hash) == 64
        if p.max_tokens is None:
            assert p.hash == prompts.sha256(p.system)
    with pytest.raises(LookupError):
        prompts.get("no.such.task")


def test_prompt_text_and_hash_are_stable() -> None:
    p = prompts.get(demo_followup.TASK)
    assert p.system.startswith("You are an assistant to a bank relationship manager. Propose ONE")
    assert "\n" not in p.system  # wrapped lines in the file join with single spaces
    assert p.hash.startswith(DEMO_PROMPT_HASH)
    assert p.hash == prompts.get(demo_followup.TASK).hash


SOURCE = "---\nid: t.x\nversion: 2\npurpose: test\n---\nLine one\nline two.\n\nNext paragraph.\n"


def test_parse_joins_lines_and_a_changed_prompt_changes_the_hash() -> None:
    p = prompts.parse(SOURCE)
    assert (p.id, p.version, p.purpose) == ("t.x", "2", "test")
    assert p.system == "Line one line two.\n\nNext paragraph."
    assert prompts.parse(SOURCE.replace("one", "one ")).hash == p.hash  # whitespace only
    assert prompts.parse(SOURCE.replace("two", "2")).hash != p.hash


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("no header", "starts with"),
        ("---\nid: a\n", "not closed"),
        ("---\nid a\n---\ntext", "not 'key: value'"),
        ("---\nid: a\nversion: 1\n---\ntext", "missing purpose"),
        ("---\nid: a\nversion: 1\npurpose: p\n---\n\n", "empty"),
    ],
)
def test_parse_rejects_malformed_files(source: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        prompts.parse(source)


class _A(BaseModel):
    text: str


class _B(BaseModel):
    text: str
    extra: int


def test_a_prompts_own_max_tokens_is_part_of_its_hash() -> None:
    """The limit in the front matter decides whether an answer is cut off, so changing it
    changes the fingerprint even when the text and version stay the same."""
    plain = prompts.parse(SOURCE)
    with_limit = prompts.parse(SOURCE.replace("version: 2\n", "version: 2\nmax_tokens: 12000\n"))
    lower = prompts.parse(SOURCE.replace("version: 2\n", "version: 2\nmax_tokens: 4000\n"))
    assert with_limit.system == plain.system == lower.system
    assert with_limit.max_tokens == 12000
    assert len({plain.hash, with_limit.hash, lower.hash}) == 3
    memo = prompts.get("cam_draft.sections")
    assert memo.max_tokens is not None and memo.hash != prompts.sha256(memo.system)


def test_schema_hash_follows_the_output_model() -> None:
    assert prompts.schema_hash(_A) == prompts.schema_hash(_A)
    assert prompts.schema_hash(_A) != prompts.schema_hash(_B)


def test_prompt_facts_are_real_json() -> None:
    facts = {
        "z": Decimal("1.50"),
        "id": uuid.UUID(int=1),
        "at": datetime(2026, 1, 2, tzinfo=UTC),
        "name": "Café 'Najm'",
        "none": None,
        "ok": True,
    }
    text = prompts.to_json(facts)
    assert list(json.loads(text)) == list(facts)  # keys stay in the order given
    assert json.loads(text)["z"] == "1.50" and json.loads(text)["none"] is None
    assert "Café" in text
    with pytest.raises(TypeError):
        prompts.to_json({"x": object()})


# ---------- trace ----------


async def _run_demo(client: AsyncClient) -> dict[str, Any]:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
    assert r.status_code == 202, r.text
    return dict((await client.get(f"/api/agent-runs/{r.json()['id']}")).json())


def _llm_event(run: dict[str, Any]) -> dict[str, Any]:
    return next(e for e in run["trace"] if e["type"] == "llm")


async def test_llm_event_records_prompt_fingerprint_prompts_and_answer(
    client: AsyncClient,
) -> None:
    run = await _run_demo(client)
    e = _llm_event(run)
    spec = prompts.get(demo_followup.TASK)
    assert (e["prompt_id"], e["prompt_version"], e["prompt_hash"]) == (
        spec.id,
        spec.version,
        spec.hash,
    )
    assert e["schema_hash"] == prompts.schema_hash(demo_followup.FollowUpDraft)
    assert e["params"] == {} and e["provider"] == "mock" and e["model"] == "mock"
    assert e["system"] == spec.system and e["system_chars"] == len(spec.system)
    label, _, payload = e["prompt"].partition("(JSON): ")
    assert label == "Account facts "
    assert json.loads(payload)["company"]["id"] == str(FALCON)
    assert e["prompt_chars"] == len(e["prompt"])
    answer = json.loads(e["response"])
    assert answer["source_record_ids"] == e["cited"]
    assert e["stop_reason"] == "end_turn" and "error" not in e
    assert e["input_tokens"] == len(e["prompt"]) // 4  # the mock's estimate, unchanged


async def test_a_parse_failure_is_traced_and_fails_the_run(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Broken:
        name = "fake"
        params: ClassVar[dict[str, Any]] = {"temperature": 0, "max_tokens": 4096}

        async def structured(self, **_: Any) -> llm.LLMResult:
            raise llm.ModelOutputError(
                "Model output did not match FollowUpDraft",
                detail="title: Field required",
                model="fake-1",
                raw_text="x" * (TRACE_TEXT_CAP + 10),
                stop_reason="end_turn",  # a cut-off answer is not repaired (test_llm_repair)
                input_tokens=900,
                output_tokens=4096,
                ms=12,
            )

    monkeypatch.setattr(runtime, "get_llm", lambda: Broken())
    run = await _run_demo(client)
    assert run["status"] == "FAILED"
    e = _llm_event(run)
    assert e["error"] == {"type": "ModelOutputError", "message": "title: Field required"}
    assert e["model"] == "fake-1" and e["stop_reason"] == "end_turn"
    # The provider's max_tokens is replaced by the task's own limit (LLM_MAX_TOKENS here).
    assert e["params"] == {"temperature": 0, "max_tokens": 8192}
    assert (e["attempt"], e["attempts_allowed"], e["outcome"]) == (1, 2, "repaired")
    assert [x["outcome"] for x in run["trace"] if x["type"] == "llm"] == ["repaired", "failed"]
    assert len(e["response"]) == TRACE_TEXT_CAP and e["response_chars"] == TRACE_TEXT_CAP + 10
    assert e["prompt_hash"] == prompts.get(demo_followup.TASK).hash
    last = run["trace"][-1]
    assert last["type"] == "error" and last["error"] == "ModelOutputError"


async def test_a_provider_crash_is_traced_too(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Down:
        name = "fake"
        params: ClassVar[dict[str, Any]] = {}

        async def structured(self, **_: Any) -> llm.LLMResult:
            raise ConnectionError("upstream timed out")

    monkeypatch.setattr(runtime, "get_llm", lambda: Down())
    run = await _run_demo(client)
    assert run["status"] == "FAILED"
    e = _llm_event(run)
    assert e["error"] == {"type": "ConnectionError", "message": "upstream timed out"}
    assert "response" not in e and e["prompt"].startswith("Account facts (JSON): ")


async def test_uncited_ids_are_traced_with_the_error(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cites_a_stranger(facts: dict[str, Any]) -> demo_followup.FollowUpDraft:
        good = demo_followup._mock_draft(facts)
        return good.model_copy(update={"source_record_ids": [uuid.uuid4()]})

    monkeypatch.setitem(llm._MOCK_HANDLERS, demo_followup.TASK, cites_a_stranger)
    run = await _run_demo(client)
    assert run["status"] == "FAILED"
    e = _llm_event(run)
    assert e["error"]["type"] == "CitationError" and len(e["rejected_citations"]) == 1
    assert e["response"]  # the answer that was rejected is kept for review


async def test_cited_records_skip_a_repaired_attempt(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 1 cites the account (allowed) and a stray id, so it is repaired; attempt 2 cites
    only a facility. The run view lists what the accepted answer used: the facility alone."""
    answers: list[demo_followup.FollowUpDraft] = []

    def stray_then_facility(facts: dict[str, Any]) -> demo_followup.FollowUpDraft:
        draft = demo_followup._mock_draft(facts)
        company, facility = draft.source_record_ids
        cited = [company, uuid.uuid4()] if not answers else [facility]
        answers.append(draft.model_copy(update={"source_record_ids": cited}))
        return answers[-1]

    monkeypatch.setitem(llm._MOCK_HANDLERS, demo_followup.TASK, stray_then_facility)
    run = await _run_demo(client)
    assert [e["outcome"] for e in run["trace"] if e["type"] == "llm"] == ["repaired", "ok"]
    facility = answers[-1].source_record_ids[0]
    assert str(FALCON) in _llm_event(run)["cited"]  # the thrown-away answer cited the account
    assert {c["id"] for c in run["cited_records"]} == {str(facility)}


# ---------- real-provider path (no network: a stand-in chat model) ----------


class _Msg:
    def __init__(self, content: Any, tool_calls: list[dict[str, Any]], meta: dict[str, Any]):
        self.content = content
        self.tool_calls = tool_calls
        self.response_metadata = meta
        self.usage_metadata = {"input_tokens": 11, "output_tokens": 7}


class _ChatModel:
    def __init__(self, answer: dict[str, Any]) -> None:
        self.answer = answer
        self.calls: list[Any] = []

    def with_structured_output(self, schema: type[BaseModel], include_raw: bool) -> Any:
        assert include_raw is True
        model = self

        class Runnable:
            async def ainvoke(self, messages: Any) -> dict[str, Any]:
                model.calls.append(messages)
                return model.answer

        return Runnable()


async def test_chat_model_provider_returns_raw_text_and_stop_reason() -> None:
    raw = _Msg(
        [{"type": "text", "text": "Here it is."}, {"type": "tool_use", "id": "t1"}],
        [{"name": "_A", "args": {"text": "hi"}, "id": "t1"}],
        {"stop_reason": "tool_use"},
    )
    model = _ChatModel({"raw": raw, "parsed": _A(text="hi"), "parsing_error": None})
    provider = llm.ChatModelProvider("anthropic", model, "m-1", {"temperature": 0})
    result = await provider.structured(task="t", system="S", prompt="P", schema=_A, context={})
    assert model.calls == [[("system", "S"), ("human", "P")]]
    assert result.output == _A(text="hi") and result.model == "m-1"
    assert result.raw_text == 'Here it is.\n[{"name": "_A", "args": {"text": "hi"}}]'
    assert result.stop_reason == "tool_use"
    assert (result.input_tokens, result.output_tokens) == (11, 7)
    assert provider.params == {"temperature": 0}


async def test_chat_model_provider_raises_with_the_answer_on_a_parse_error() -> None:
    raw = _Msg("not json", [], {"finish_reason": "length"})
    model = _ChatModel({"raw": raw, "parsed": None, "parsing_error": ValueError("bad JSON")})
    provider = llm.ChatModelProvider("openai_compatible", model, "m-2")
    with pytest.raises(llm.ModelOutputError, match="did not match _A") as info:
        await provider.structured(task="t", system="S", prompt="P", schema=_A, context={})
    err = info.value
    assert (err.detail, err.raw_text, err.stop_reason) == ("bad JSON", "not json", "length")
    assert err.model == "m-2" and err.input_tokens == 11 and provider.params == {}


def test_raw_text_handles_missing_and_plain_messages() -> None:
    assert llm.raw_text(None) == "" and llm.stop_reason(None) is None
    assert llm.raw_text(_Msg("plain", [], {})) == "plain"


def test_real_providers_trace_their_parameters() -> None:
    from app.core.config import Settings

    s = Settings(llm_provider="anthropic", anthropic_api_key="test-key", llm_model="m")
    assert llm.build_provider(s).params == {"max_tokens": 8192}  # no temperature: see below
    s = Settings(llm_provider="openai_compatible", llm_base_url="http://127.0.0.1:1", llm_model="m")
    assert llm.build_provider(s).params == {"temperature": 0, "max_tokens": 8192}


# ---------- fingerprint on approvals ----------


async def test_approval_carries_the_model_fingerprint(client: AsyncClient) -> None:
    run = await _run_demo(client)
    items = (await client.get("/api/approvals")).json()
    item = next(i for i in items if i["run"]["id"] == run["id"])
    spec = prompts.get(demo_followup.TASK)
    assert item["model_fingerprint"] == {
        "provider": "mock",
        "model": "mock",
        "prompt_id": spec.id,
        "prompt_version": spec.version,
        "prompt_hash": spec.hash,
    }
    one = (await client.get(f"/api/approvals/{item['id']}")).json()
    assert one["model_fingerprint"] == item["model_fingerprint"]


def test_fingerprint_uses_the_latest_llm_call_and_is_null_without_one() -> None:
    assert model_fingerprint([{"type": "tool"}, {"type": "node"}]) is None
    trace = [
        {"type": "llm", "provider": "mock", "model": "a", "prompt_id": "x.root_cause"},
        {"type": "llm", "provider": "mock", "model": "b", "prompt_id": "x.draft"},
        {"type": "interrupt"},
    ]
    fp = model_fingerprint(trace)
    assert fp is not None and fp.model == "b" and fp.prompt_id == "x.draft"
    old = model_fingerprint([{"type": "llm", "provider": "mock", "model": "mock"}])
    assert old is not None and old.prompt_hash is None  # traced before prompts were versioned
