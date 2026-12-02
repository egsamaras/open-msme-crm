"""A real `ChatAnthropic` for the default model (`claude-sonnet-5-5`) on a mock transport. Current
Claude models can't be forced to call a tool, so LangChain's default structured-output method
(function_calling) lets a prose answer through as an `OutputParserException` raised inside the
model step, out of reach of the include_raw fallback. The app therefore asks for Claude's
structured outputs (`json_schema`, sent as `output_config.format`) by default, where a bad answer
is an ordinary parsing error with its raw text, tokens and stop reason; builds the
function_calling runnable itself (`llm.anthropic_tool_runnable`) so that method keeps them too;
and maps any `OutputParserException` that still escapes to a repairable `ModelOutputError`. No
real model and no network are ever used."""

import json
import uuid
from typing import Any

import anthropic
import httpx2
import pytest
from langchain_core.exceptions import OutputParserException

from app.agents import llm, prompts
from app.agents.context import AgentContext, Tracer
from app.agents.graphs import demo_followup
from app.core.config import Settings

COMPANY = uuid.uuid4()
GOOD = demo_followup.FollowUpDraft(
    title="Call about the facility review",
    due_in_days=7,
    rationale="The account is due its annual review.",
    source_record_ids=[COMPANY],
)
PROSE = "Here is a follow-up: call the client next week about the facility review."


def _message(text: str, stop: str = "end_turn") -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-5-5",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop,
        "stop_sequence": None,
        "usage": {"input_tokens": 120, "output_tokens": 30},
    }


class Server:
    """Answers each Messages API request with the next scripted (text, stop_reason)."""

    def __init__(self, *answers: tuple[str, str]) -> None:
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        text, stop = self.answers.pop(0)
        return httpx2.Response(200, json=_message(text, stop))


def _provider(server: Server, **settings: Any) -> llm.ChatModelProvider:
    """The provider `build_provider` makes for the default Anthropic model, its client pointed
    at `server`."""
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        llm_provider="anthropic",
        anthropic_api_key="test-key",
        llm_max_retries=0,
        **settings,
    )
    assert s.llm_model == "claude-sonnet-5-5"  # the default model is the one under test
    provider = llm.build_provider(s)
    assert isinstance(provider, llm.ChatModelProvider)
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        base_url="http://anthropic.test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
    )
    provider._model.__dict__["_async_client"] = client  # the cached client, per model copy
    return provider


async def _call(provider: llm.ChatModelProvider) -> llm.LLMResult:
    return await provider.structured(
        task=demo_followup.TASK,
        system="System prompt.",
        prompt="User prompt.",
        schema=demo_followup.FollowUpDraft,
        context={},
    )


async def test_the_default_model_asks_for_structured_outputs() -> None:
    server = Server((GOOD.model_dump_json(), "end_turn"))
    result = await _call(_provider(server))
    assert result.output == GOOD
    assert (result.input_tokens, result.output_tokens, result.stop_reason) == (120, 30, "end_turn")
    request = server.requests[0]
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert "tools" not in request and "tool_choice" not in request
    # No temperature: claude-sonnet-5-5 refuses any but its own, so sending 0 failed every call.
    assert "temperature" not in request and request["max_tokens"] == 8192


async def test_a_prose_answer_is_a_model_output_error_with_its_trace() -> None:
    with pytest.raises(llm.ModelOutputError) as info:
        await _call(_provider(Server((PROSE, "end_turn"))))
    e = info.value
    assert (e.raw_text, e.stop_reason, e.input_tokens, e.output_tokens) == (
        PROSE,
        "end_turn",
        120,
        30,
    )


async def test_a_prose_answer_is_repaired_through_generate() -> None:
    server = Server((PROSE, "end_turn"), (GOOD.model_dump_json(), "end_turn"))
    ctx = AgentContext(
        run_id=uuid.uuid4(),
        thread_id="t",
        agent_name=demo_followup.AGENT,
        user_id=None,
        llm=_provider(server),
        tracer=Tracer(),
    )
    out = await ctx.generate(
        task=demo_followup.TASK,
        render=lambda f: f"Account facts (JSON): {prompts.to_json(f)}",
        schema=demo_followup.FollowUpDraft,
        facts={"company": {"id": str(COMPANY), "name": "Harbour Tiles"}, "facilities": []},
        allowed_sources={COMPANY},
    )
    assert out == GOOD and len(server.requests) == 2
    first, second = (e for e in ctx.tracer.events if e["type"] == "llm")
    assert (first["outcome"], second["outcome"]) == ("repaired", "ok")
    assert first["response"] == PROSE and first["input_tokens"] == 120


async def test_an_answer_cut_off_at_max_tokens_fails_at_once_naming_the_limit() -> None:
    server = Server(('{"title": "Call ab', "max_tokens"), (GOOD.model_dump_json(), "end_turn"))
    ctx = AgentContext(
        run_id=uuid.uuid4(),
        thread_id="t",
        agent_name=demo_followup.AGENT,
        user_id=None,
        llm=_provider(server),
        tracer=Tracer(),
    )
    with pytest.raises(llm.ModelOutputError, match="Raise LLM_MAX_TOKENS"):
        await ctx.generate(
            task=demo_followup.TASK,
            render=lambda f: "facts",
            schema=demo_followup.FollowUpDraft,
            facts={"company": {"id": str(COMPANY), "name": "Harbour Tiles"}, "facilities": []},
            allowed_sources={COMPANY},
        )
    assert len(server.requests) == 1
    [event] = [e for e in ctx.tracer.events if e["type"] == "llm"]
    assert event["stop_reason"] == "max_tokens" and event["response"] == '{"title": "Call ab'


class ToolServer(Server):
    """Like Server, but an answer given as a dict is sent as a call of the schema's tool."""

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(json.loads(request.content))
        answer, stop = self.answers.pop(0)
        body = _message("", stop)
        if isinstance(answer, dict):
            tool = self.requests[-1]["tools"][0]["name"]
            body["content"] = [
                {"type": "tool_use", "id": "toolu_test", "name": tool, "input": answer}
            ]
        else:
            body["content"] = [{"type": "text", "text": answer}]
        return httpx2.Response(200, json=body)


async def test_function_calling_answers_through_the_tool_on_the_default_model() -> None:
    server = ToolServer((GOOD.model_dump(mode="json"), "tool_use"))
    provider = _provider(server, llm_structured_method="function_calling")
    result = await _call(provider)
    assert result.output == GOOD
    assert (result.input_tokens, result.output_tokens, result.stop_reason) == (120, 30, "tool_use")
    request = server.requests[0]
    assert request["tools"][0]["name"] == "FollowUpDraft"
    # claude-sonnet-5-5 can't be forced to call a tool: the request must not try. It does turn
    # parallel tool use off, so the model sends one call (the parser reads only the first).
    assert request["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert "output_config" not in request


async def test_function_calling_prose_keeps_its_text_tokens_and_stop_reason() -> None:
    # On a model that can't be forced to call a tool, langchain-anthropic's own runnable raised
    # a bare OutputParserException and lost all three; the app's own runnable keeps them.
    provider = _provider(ToolServer((PROSE, "end_turn")), llm_structured_method="function_calling")
    with pytest.raises(llm.ModelOutputError) as info:
        await _call(provider)
    e = info.value
    assert (e.raw_text, e.stop_reason, e.input_tokens, e.output_tokens) == (
        PROSE,
        "end_turn",
        120,
        30,
    )
    assert e.model == "claude-sonnet-5-5"


async def test_function_calling_cut_off_at_max_tokens_fails_at_once() -> None:
    # A long preamble that hits max_tokens before any tool call: it used to come back with no
    # stop reason and was repaired with the same limit. Now it is a cut-off, never repaired.
    server = ToolServer(
        ("Let me think about this account first. " * 50, "max_tokens"),
        (GOOD.model_dump(mode="json"), "tool_use"),
    )
    ctx = AgentContext(
        run_id=uuid.uuid4(),
        thread_id="t",
        agent_name=demo_followup.AGENT,
        user_id=None,
        llm=_provider(server, llm_structured_method="function_calling"),
        tracer=Tracer(),
    )
    with pytest.raises(llm.ModelOutputError, match="Raise LLM_MAX_TOKENS"):
        await ctx.generate(
            task=demo_followup.TASK,
            render=lambda f: "facts",
            schema=demo_followup.FollowUpDraft,
            facts={"company": {"id": str(COMPANY), "name": "Harbour Tiles"}, "facilities": []},
            allowed_sources={COMPANY},
        )
    assert len(server.requests) == 1
    [event] = [e for e in ctx.tracer.events if e["type"] == "llm"]
    assert (event["stop_reason"], event["outcome"], event["input_tokens"]) == (
        "max_tokens",
        "failed",
        120,
    )


async def test_function_calling_forces_the_tool_where_the_model_allows_it() -> None:
    server = ToolServer((GOOD.model_dump(mode="json"), "tool_use"))
    provider = _provider(server, llm_structured_method="function_calling")
    provider._model = provider._model.model_copy(update={"model": "claude-older-test"})
    provider._model.__dict__["_async_client"] = provider_client(server)
    result = await _call(provider)
    assert result.output == GOOD
    assert server.requests[0]["tool_choice"] == {
        "type": "tool",
        "name": "FollowUpDraft",
        "disable_parallel_tool_use": True,
    }


def provider_client(server: Server) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key="test-key",
        base_url="http://anthropic.test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(server)),
    )


async def test_an_output_parser_exception_raised_in_the_client_is_a_model_output_error() -> None:
    e = OutputParserException("no tool was called")
    converted = llm._escaped_output_error(e, demo_followup.FollowUpDraft, "m", 5)
    assert isinstance(converted, llm.ModelOutputError)
    # Its usage was lost with the message: unknown, never 0.
    assert (converted.input_tokens, converted.output_tokens) == (None, None)


def test_an_output_parser_exception_keeps_the_answer_it_carries() -> None:
    e = OutputParserException("Invalid json output", llm_output="not json at all")
    converted = llm._escaped_output_error(e, demo_followup.FollowUpDraft, "m", 5)
    assert isinstance(converted, llm.ModelOutputError)
    assert (converted.raw_text, converted.ms) == ("not json at all", 5)
    assert converted.problems == ()  # nothing from the answer goes into a repair note


# ---------- a large max_tokens reaches the send stage with the default timeout ----------


def _closed_port_provider(**settings: Any) -> llm.ChatModelProvider:
    """The provider `build_provider` makes, with its real SDK clients (built from the app's own
    timeout) pointed at 127.0.0.1:9, a closed local port: a request that gets as far as sending
    fails to connect, and nothing leaves the machine."""
    s = Settings(  # type: ignore[call-arg]
        _env_file=None,
        llm_provider="anthropic",
        anthropic_api_key="test-key",
        llm_max_retries=0,
        **settings,
    )
    provider = llm.build_provider(s)
    assert isinstance(provider, llm.ChatModelProvider)
    provider._model = provider._model.model_copy(update={"anthropic_api_url": "http://127.0.0.1:9"})
    return provider


@pytest.mark.parametrize(
    ("settings", "max_tokens"),
    [({"llm_max_tokens": 32000}, None), ({}, 32000)],  # LLM_MAX_TOKENS, or a prompt's limit
)
async def test_a_large_max_tokens_is_sent_with_the_default_timeout(
    settings: dict[str, Any], max_tokens: int | None
) -> None:
    """With the SDK's own Timeout(600, connect=5), the default LLM_TIMEOUT_SECONDS equalled the
    SDK's DEFAULT_TIMEOUT and the SDK refused any call above about 21,333 max_tokens before
    sending it ("Streaming is required ..."). The request must reach the connection stage."""
    provider = _closed_port_provider(**settings)
    assert Settings(_env_file=None).llm_timeout_seconds == 600  # type: ignore[call-arg]
    with pytest.raises(anthropic.APIConnectionError):
        await provider.structured(
            task=demo_followup.TASK,
            system="System prompt.",
            prompt="User prompt.",
            schema=demo_followup.FollowUpDraft,
            context={},
            max_tokens=max_tokens,
        )


def test_the_sync_client_works_and_sends_a_large_max_tokens() -> None:
    """The sync path builds LangChain's cached httpx client from the timeout, which must be
    hashable (an SDK Timeout object raised TypeError there)."""
    provider = _closed_port_provider(llm_max_tokens=32000)
    with pytest.raises(anthropic.APIConnectionError):
        provider._model.invoke("Hello")
