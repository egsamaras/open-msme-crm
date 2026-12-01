"""LLM providers behind one interface (SPEC 2, 4.1 rule 8).

Agents ask for *structured* output only: a Pydantic model. `mock` (the default) returns
deterministic output from a handler registered per task, so the real graphs, checkpointer and
approvals run end to end with no API key. `anthropic` and `openai_compatible` call real models;
the latter works with any OpenAI-compatible endpoint (vLLM, Ollama, LM Studio, a gateway), which
is how you keep data in-house.
"""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol, TypeVar, cast

from pydantic import BaseModel

from app.core.config import Settings, get_settings

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class LLMResult:
    output: BaseModel
    model: str
    input_tokens: int
    output_tokens: int
    ms: int
    raw_text: str = ""  # what the model sent back, for the trace (never for the server log)
    stop_reason: str | None = None


class ModelOutputError(ValueError):
    """The model answered, but not with the schema asked for. Carries the answer for the trace."""

    def __init__(
        self,
        message: str,
        *,
        detail: str,
        model: str,
        raw_text: str = "",
        stop_reason: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        ms: int = 0,
    ) -> None:
        super().__init__(message)
        self.detail = detail
        self.model = model
        self.raw_text = raw_text
        self.stop_reason = stop_reason
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.ms = ms


class LLMProvider(Protocol):
    name: str
    params: dict[str, Any]  # model parameters worth tracing (temperature, max_tokens)

    async def structured(
        self, *, task: str, system: str, prompt: str, schema: type[T], context: dict[str, Any]
    ) -> LLMResult: ...


# ---- Mock ----

MockHandler = Callable[[dict[str, Any]], BaseModel]
_MOCK_HANDLERS: dict[str, MockHandler] = {}


def mock_handler(task: str) -> Callable[[MockHandler], MockHandler]:
    """Register the deterministic mock output for an agent task."""

    def register(fn: MockHandler) -> MockHandler:
        _MOCK_HANDLERS[task] = fn
        return fn

    return register


def has_mock_handler(task: str) -> bool:
    return task in _MOCK_HANDLERS


class MockProvider:
    name = "mock"

    def __init__(self, latency_ms: int = 0) -> None:
        self._latency_ms = latency_ms
        self.params: dict[str, Any] = {}

    async def structured(
        self, *, task: str, system: str, prompt: str, schema: type[T], context: dict[str, Any]
    ) -> LLMResult:
        if task not in _MOCK_HANDLERS:
            raise LookupError(f"No mock handler registered for task {task!r}")
        start = time.perf_counter()
        if self._latency_ms > 0:  # MOCK_LLM_LATENCY_MS: pace the demo like a real model
            await asyncio.sleep(self._latency_ms / 1000)
        output = schema.model_validate(_MOCK_HANDLERS[task](context).model_dump())
        raw_text = output.model_dump_json()
        return LLMResult(
            output=output,
            model="mock",
            input_tokens=len(prompt) // 4,  # rough, for the trace only
            output_tokens=len(raw_text) // 4,
            ms=int((time.perf_counter() - start) * 1000),
            raw_text=raw_text,
            stop_reason="end_turn",
        )


# ---- Real models via LangChain ----


def raw_text(message: Any) -> str:
    """The model's answer as text: its text content, then any tool calls (where structured
    output arrives with tool calling) as JSON."""
    if message is None:
        return ""
    content = getattr(message, "content", "")
    if isinstance(content, str):
        parts = [content] if content else []
    else:
        parts = [
            str(b.get("text", "")) if isinstance(b, dict) else str(b)
            for b in content
            if not isinstance(b, dict) or b.get("type") == "text"
        ]
    calls = getattr(message, "tool_calls", None) or []
    if calls:
        parts.append(
            json.dumps(
                [{"name": c.get("name"), "args": c.get("args")} for c in calls],
                ensure_ascii=False,
                default=str,
            )
        )
    return "\n".join(p for p in parts if p)


def stop_reason(message: Any) -> str | None:
    """Anthropic reports `stop_reason`, OpenAI-compatible servers `finish_reason`."""
    meta = getattr(message, "response_metadata", None) or {}
    reason = meta.get("stop_reason") or meta.get("finish_reason")
    return str(reason) if reason else None


class ChatModelProvider:
    def __init__(
        self, name: str, model: Any, model_name: str, params: dict[str, Any] | None = None
    ) -> None:
        self.name = name
        self._model = model
        self._model_name = model_name
        self.params = params or {}

    async def structured(
        self, *, task: str, system: str, prompt: str, schema: type[T], context: dict[str, Any]
    ) -> LLMResult:
        start = time.perf_counter()
        runnable = self._model.with_structured_output(schema, include_raw=True)
        result = cast(
            dict[str, Any], await runnable.ainvoke([("system", system), ("human", prompt)])
        )
        raw = result.get("raw")
        usage = getattr(raw, "usage_metadata", None) or {}
        ms = int((time.perf_counter() - start) * 1000)
        error = result.get("parsing_error")
        if error or result.get("parsed") is None:
            raise ModelOutputError(
                f"Model output did not match {schema.__name__}",
                detail=str(error) if error else "The model returned no structured output",
                model=self._model_name,
                raw_text=raw_text(raw),
                stop_reason=stop_reason(raw),
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                ms=ms,
            )
        return LLMResult(
            output=result["parsed"],
            model=self._model_name,
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            ms=ms,
            raw_text=raw_text(raw),
            stop_reason=stop_reason(raw),
        )


def build_provider(s: Settings) -> LLMProvider:
    if s.llm_provider == "mock":
        return MockProvider(latency_ms=s.mock_llm_latency_ms)
    if s.llm_provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        if not s.anthropic_api_key:
            raise ValueError("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY")
        params: dict[str, Any] = {"temperature": 0, "max_tokens": 4096}
        anthropic = ChatAnthropic(model=s.llm_model, api_key=s.anthropic_api_key, **params)
        return ChatModelProvider("anthropic", anthropic, s.llm_model, params)
    from langchain_openai import ChatOpenAI

    if not s.llm_base_url:
        raise ValueError("LLM_PROVIDER=openai_compatible needs LLM_BASE_URL")
    params = {"temperature": 0}
    openai = ChatOpenAI(
        model=s.llm_model,
        base_url=s.llm_base_url,
        api_key=s.openai_api_key or "not-needed",
        **params,
    )
    return ChatModelProvider("openai_compatible", openai, s.llm_model, params)


@lru_cache
def get_llm() -> LLMProvider:
    return build_provider(get_settings())
