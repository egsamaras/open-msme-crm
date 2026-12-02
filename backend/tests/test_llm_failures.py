"""Answers that fail in ways a repair can't fix, and what the trace records for them: unknown
token counts, refusals and filtered answers, answers cut off by the context window, the system
prompt `json_mode` actually sends, and a client timeout long enough for a non-streamed answer.
A scripted provider answers; no real model and no network are ever used."""

import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import openai
import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.agents import llm
from app.agents.cassettes import RecordingProvider
from app.agents.graphs import demo_followup
from app.core.config import Settings
from app.models.enums import AgentRunStatus
from app.services import governance
from tests.test_llm_providers import FakeChatModel
from tests.test_llm_repair import COMPANY, Scripted, _ctx, _draft, _events, _generate


def _escaped_validation_error() -> llm.ModelOutputError:
    """What the openai SDK's own parse failure becomes: the call was made, its usage is lost."""
    try:
        demo_followup.FollowUpDraft.model_validate({"title": "x"})
    except ValidationError as e:
        converted = llm._escaped_output_error(e, demo_followup.FollowUpDraft, "m", 7)
    assert converted is not None
    return converted


def _stopped(reason: str, tokens: int | None = 40) -> llm.ModelOutputError:
    return llm.ModelOutputError(
        "Model output did not match the schema",
        detail="no structured output",
        model="scripted-1",
        raw_text="",
        stop_reason=reason,
        input_tokens=tokens,
        output_tokens=5 if tokens is not None else None,
        ms=3,
    )


# ---------- finding 0: unknown token counts are not zero ----------


def test_an_escaped_parse_error_has_unknown_token_counts() -> None:
    e = _escaped_validation_error()
    assert (e.input_tokens, e.output_tokens) == (None, None)
    assert e.problems  # still repairable, with the schema check's messages


async def test_an_escaped_parse_error_is_traced_without_token_fields_and_not_metered() -> None:
    ctx = _ctx(Scripted(_escaped_validation_error(), _draft(COMPANY)), demo_followup.AGENT)
    assert await _generate(ctx) == _draft(COMPANY)
    first, second = _events(ctx)
    assert first["outcome"] == "repaired" and first["ms"] == 7
    assert "input_tokens" not in first and "output_tokens" not in first
    assert (second["input_tokens"], second["output_tokens"]) == (100, 20)
    row = governance.RunRow(
        uuid.uuid4(), demo_followup.AGENT, AgentRunStatus.COMPLETED, ctx.tracer.events
    )
    usage = governance.run_stats([row], [], {}, set(), None).llm
    # Two calls were made; only the second has a known count, so the average is its own.
    assert (usage.calls, usage.total_tokens, usage.avg_tokens_per_call) == (2, 120, 120)


async def test_a_good_answer_with_no_usage_report_is_traced_without_token_fields() -> None:
    """An OpenAI-compatible server that sends no `usage`: the successful call is not traced as
    0 in / 0 out (which governance would count as metered), just like a failed one."""
    draft = _draft(COMPANY)
    model = FakeChatModel(parsed=draft, raw=AIMessage(content=draft.model_dump_json()))
    provider = llm.ChatModelProvider("openai_compatible", model, "local-model", {})
    ctx = _ctx(provider, demo_followup.AGENT)
    assert await _generate(ctx) == draft
    (event,) = _events(ctx)
    assert event["outcome"] == "ok"
    assert "input_tokens" not in event and "output_tokens" not in event
    row = governance.RunRow(
        uuid.uuid4(), demo_followup.AGENT, AgentRunStatus.COMPLETED, ctx.tracer.events
    )
    usage = governance.run_stats([row], [], {}, set(), Decimal("0.01")).llm
    # A call was made, but its usage is unknown: no tokens, no average, no cost from it.
    assert (usage.calls, usage.total_tokens, usage.avg_tokens_per_call) == (1, 0, None)


# ---------- finding 2: refusals and filtered answers are not repaired ----------


@pytest.mark.parametrize(
    ("reason", "says"),
    [("refusal", "declined to answer"), ("content_filter", "withheld the model's answer")],
)
async def test_a_refused_or_filtered_answer_fails_at_once(reason: str, says: str) -> None:
    provider = Scripted(_stopped(reason), _draft(COMPANY))
    ctx = _ctx(provider, demo_followup.AGENT)
    with pytest.raises(llm.ModelOutputError, match=says) as info:
        await _generate(ctx)
    assert len(provider.calls) == 1  # no second, paid call
    assert "not valid JSON" not in str(info.value)
    [event] = _events(ctx)
    assert (event["outcome"], event["stop_reason"]) == ("failed", reason)
    assert says in event["error"]["message"]


async def test_the_openai_refusal_and_filter_errors_keep_their_stop_reason() -> None:
    # ContentFilterFinishReasonError from the openai SDK becomes stop reason content_filter.
    e = openai.ContentFilterFinishReasonError()
    converted = llm._escaped_output_error(e, demo_followup.FollowUpDraft, "m", 2)
    assert converted is not None and converted.stop_reason in llm.DECLINED


# ---------- finding 4: the context window ----------


async def test_an_answer_cut_off_by_the_context_window_fails_at_once_naming_it() -> None:
    provider = Scripted(_stopped("model_context_window_exceeded"), _draft(COMPANY))
    ctx = _ctx(provider, demo_followup.AGENT)
    with pytest.raises(llm.ModelOutputError, match="context window") as info:
        await _generate(ctx)
    assert len(provider.calls) == 1
    assert "Raise LLM_MAX_TOKENS" not in str(info.value)
    [event] = _events(ctx)
    assert event["outcome"] == "failed" and "context window" in event["error"]["message"]


def test_the_context_window_stop_reason_counts_as_cut_off() -> None:
    assert "model_context_window_exceeded" in llm.TRUNCATED


# ---------- finding 5: the system prompt as sent ----------


class JsonMode(Scripted):
    """A scripted provider that adds to the system prompt, like `json_mode` does."""

    def system_for(self, system: str, schema: Any) -> str:
        return llm.json_mode_system(system, schema)


async def test_the_trace_shows_what_json_mode_adds_to_the_system_prompt() -> None:
    provider = JsonMode(_draft(COMPANY))
    ctx = _ctx(provider, demo_followup.AGENT)
    await _generate(ctx)
    [event] = _events(ctx)
    sent = llm.json_mode_system(event["system"], demo_followup.FollowUpDraft)
    assert event["system"] + event["system_suffix"] == sent
    assert "JSON Schema" in event["system_suffix"]


async def test_no_system_suffix_when_the_prompt_is_sent_as_written() -> None:
    ctx = _ctx(Scripted(_draft(COMPANY)), demo_followup.AGENT)
    await _generate(ctx)
    [event] = _events(ctx)
    assert "system_suffix" not in event and "system_sent" not in event


def test_the_real_json_mode_provider_and_its_recorder_report_the_system_sent(
    tmp_path: Path,
) -> None:
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        llm_provider="openai_compatible",
        llm_base_url="http://127.0.0.1:1/v1",
        llm_model="m",
        llm_structured_method="json_mode",
    )
    provider = llm.build_provider(s)
    recorder = RecordingProvider(provider, tmp_path, source="test, through a fake")
    schema = demo_followup.FollowUpDraft
    expected = llm.json_mode_system("Sys.", schema)
    assert provider.system_for("Sys.", schema) == expected  # type: ignore[attr-defined]
    assert recorder.system_for("Sys.", schema) == expected


# ---------- finding 3: the timeout covers a whole non-streamed answer ----------


def test_the_default_timeout_is_long_enough_for_a_non_streamed_answer() -> None:
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    # The SDKs' own non-streaming defaults; anything shorter cuts off long answers (the credit
    # memo), and the client then retries and can bill the same answer again.
    assert s.llm_timeout_seconds >= anthropic.DEFAULT_TIMEOUT.read  # type: ignore[operator]
    assert s.llm_timeout_seconds >= openai.DEFAULT_TIMEOUT.read  # type: ignore[operator]
