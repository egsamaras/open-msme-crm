"""`ChatModelProvider` against a fake LangChain-like chat model: how a structured answer, a parse
failure, missing usage data and tool calls become an `LLMResult` or a `ModelOutputError`. The
fake answers like `with_structured_output(..., include_raw=True)` does; no real model and no
network are ever used."""

from typing import Any

import pytest
from langchain_core.messages import AIMessage
from pydantic import BaseModel

from app.agents import llm


class Answer(BaseModel):
    title: str
    due_in_days: int


GOOD = Answer(title="Call about the review", due_in_days=7)


class FakeChatModel:
    """A stand-in chat model whose structured-output runnable returns a fixed
    `{parsed, parsing_error, raw}` and keeps the options and messages it was given."""

    def __init__(self, *, parsed: Any = None, parsing_error: Any = None, raw: Any = None) -> None:
        self.reply = {"parsed": parsed, "parsing_error": parsing_error, "raw": raw}
        self.options: list[dict[str, Any]] = []
        self.messages: list[Any] = []

    def with_structured_output(self, schema: type[BaseModel], **options: Any) -> Any:
        self.options.append({"schema": schema, **options})
        model = self

        class Runnable:
            async def ainvoke(self, messages: Any) -> dict[str, Any]:
                model.messages.append(messages)
                return dict(model.reply)

        return Runnable()


def _provider(model: FakeChatModel, method: str | None = None) -> llm.ChatModelProvider:
    return llm.ChatModelProvider("test-fake", model, "fake-model-1", {"temperature": 0}, method)


async def _call(provider: llm.ChatModelProvider) -> llm.LLMResult:
    return await provider.structured(
        task="demo_followup.draft",
        system="System prompt.",
        prompt="User prompt.",
        schema=Answer,
        context={},
    )


def _message(content: Any = "", *, usage: dict[str, int] | None = None, **meta: Any) -> AIMessage:
    message = AIMessage(content=content, response_metadata=meta)
    if usage is not None:
        message.usage_metadata = {**usage, "total_tokens": sum(usage.values())}  # type: ignore[typeddict-item]
    return message


async def test_a_parsed_answer_carries_tokens_raw_text_and_stop_reason() -> None:
    raw = _message(
        GOOD.model_dump_json(),
        usage={"input_tokens": 120, "output_tokens": 30},
        stop_reason="end_turn",
    )
    model = FakeChatModel(parsed=GOOD, raw=raw)
    result = await _call(_provider(model))
    assert result.output == GOOD
    assert (result.model, result.input_tokens, result.output_tokens) == ("fake-model-1", 120, 30)
    assert result.raw_text == GOOD.model_dump_json()
    assert result.stop_reason == "end_turn"
    assert model.messages == [[("system", "System prompt."), ("human", "User prompt.")]]
    assert model.options == [{"schema": Answer, "include_raw": True}]  # no method: the default


async def test_openai_compatible_reports_finish_reason_and_passes_the_method() -> None:
    raw = _message(GOOD.model_dump_json(), finish_reason="stop")
    model = FakeChatModel(parsed=GOOD, raw=raw)
    result = await _call(_provider(model, "function_calling"))
    assert result.stop_reason == "stop"
    assert model.options[0]["method"] == "function_calling"


async def test_missing_usage_metadata_leaves_the_token_counts_unknown() -> None:
    """A server that sends no `usage` gives no count: None, never 0 (which would be metered)."""
    result = await _call(_provider(FakeChatModel(parsed=GOOD, raw=_message("{}"))))
    assert (result.input_tokens, result.output_tokens) == (None, None)
    assert result.stop_reason is None  # nor any stop reason


async def test_a_parsing_error_raises_model_output_error_with_the_raw_text() -> None:
    raw = _message(
        'Here you go: {"title": "Call"}',
        usage={"input_tokens": 80, "output_tokens": 12},
        stop_reason="end_turn",
    )
    model = FakeChatModel(parsing_error=ValueError("due_in_days: Field required"), raw=raw)
    with pytest.raises(llm.ModelOutputError, match="did not match Answer") as caught:
        await _call(_provider(model))
    e = caught.value
    assert e.detail == "due_in_days: Field required"
    assert e.raw_text == 'Here you go: {"title": "Call"}'
    assert (e.model, e.stop_reason, e.input_tokens, e.output_tokens) == (
        "fake-model-1",
        "end_turn",
        80,
        12,
    )


async def test_no_parsed_answer_raises_even_without_a_parsing_error() -> None:
    raw = _message("I can't help with that.", stop_reason="max_tokens")
    with pytest.raises(llm.ModelOutputError) as caught:
        await _call(_provider(FakeChatModel(parsed=None, raw=raw)))
    assert caught.value.detail == "The model returned no structured output"
    assert caught.value.raw_text == "I can't help with that."
    assert caught.value.stop_reason == "max_tokens"


async def test_tool_call_content_shows_in_the_raw_text() -> None:
    raw = AIMessage(
        content=[
            {"type": "text", "text": "Drafting the task."},
            {"type": "tool_use", "id": "t1", "name": "Answer", "input": {}},
        ],
        tool_calls=[{"name": "Answer", "args": GOOD.model_dump(), "id": "t1"}],
    )
    result = await _call(_provider(FakeChatModel(parsed=GOOD, raw=raw)))
    text, calls = result.raw_text.split("\n", 1)
    assert text == "Drafting the task."  # the tool_use block itself is not repeated as text
    assert (
        calls
        == '[{"name": "Answer", "args": {"title": "Call about the review", "due_in_days": 7}}]'
    )


async def test_no_raw_message_gives_empty_raw_text() -> None:
    with pytest.raises(llm.ModelOutputError) as caught:
        await _call(_provider(FakeChatModel(parsing_error="bad JSON", raw=None)))
    assert (caught.value.raw_text, caught.value.input_tokens) == ("", None)  # no usage: unknown
