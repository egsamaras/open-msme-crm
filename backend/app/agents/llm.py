"""LLM providers behind one interface (SPEC 2, 4.1 rule 8).

Agents ask for *structured* output only: a Pydantic model. `mock` (the default) returns
deterministic output from a handler registered per task, so the real graphs, checkpointer and
approvals run end to end with no API key. `anthropic` and `openai_compatible` call real models;
the latter works with any OpenAI-compatible endpoint (vLLM, Ollama, LM Studio, a gateway), which
is how you keep data in-house. `replay` answers from recorded cassettes and
`LLM_RECORD_CASSETTES` records them from a real provider (`app.agents.cassettes`).
"""

import asyncio
import importlib
import json
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol, TypeVar, cast

from pydantic import BaseModel, ValidationError

from app.core.config import Settings, SettingsError, get_settings, llm_config_problem

T = TypeVar("T", bound=BaseModel)


@dataclass(frozen=True)
class LLMResult:
    output: BaseModel
    model: str
    # None when the provider reported no count (an OpenAI-compatible server may send no
    # `usage`): the `llm` event then leaves the field out, so governance treats the call as
    # unmetered instead of counting it as 0 tokens.
    input_tokens: int | None
    output_tokens: int | None
    ms: int
    raw_text: str = ""  # what the model sent back, for the trace (never for the server log)
    stop_reason: str | None = None


def public_model_name(model: str) -> str:
    """A model name as a page or a scorecard anyone may see shows it. A local server (vLLM by
    default) names a model by the path it was loaded from, which would carry a home folder and
    the OS user name: an absolute or `~` path (POSIX or Windows) shows only its last part. A hub
    id such as `org/model` is kept as it is."""
    stripped = model.strip()
    if stripped.startswith("~") or PurePosixPath(stripped).is_absolute():
        return PurePosixPath(stripped.rstrip("/")).name or "(a local path, not shown)"
    if PureWindowsPath(stripped).is_absolute():
        return PureWindowsPath(stripped.rstrip("\\/")).name or "(a local path, not shown)"
    return model


# Stop reasons that mean the answer hit its token limit: Anthropic's and OpenAI's spelling.
OUT_OF_TOKENS = frozenset({"max_tokens", "length"})
# Anthropic's stop reason for an answer cut off because the prompt and the answer together
# filled the model's context window (LangChain normalises it to `context_exceeded`).
CONTEXT_FULL = frozenset({"model_context_window_exceeded"})
# Every stop reason that means the answer was cut off before it was complete.
TRUNCATED = OUT_OF_TOKENS | CONTEXT_FULL
# Stop reasons that mean the model declined to answer (Anthropic) or the provider withheld the
# answer (OpenAI's content filter): asking again with the same prompts would get the same.
DECLINED = frozenset({"refusal", "content_filter"})


class ModelOutputError(ValueError):
    """The model answered, but not with the schema asked for. Carries the answer for the trace.

    `detail` is the parser's own message, for the trace only: it can quote the model's answer.
    `problems` is what a repair note may say back to the model (`schema_problems`): field
    locations and validator messages, never a value the model wrote. The token counts are None
    when the provider's usage report was lost with the answer (a parse error raised inside the
    client): the call was still made and paid for, but how much is unknown, and the trace and
    governance must not count it as zero."""

    def __init__(
        self,
        message: str,
        *,
        detail: str,
        model: str,
        raw_text: str = "",
        stop_reason: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        ms: int = 0,
        problems: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.problems = problems
        self.detail = detail
        self.model = model
        self.raw_text = raw_text
        self.stop_reason = stop_reason
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.ms = ms


class LLMProvider(Protocol):
    name: str
    # Model parameters worth tracing (temperature, max_tokens). A provider that lists max_tokens
    # here takes the per-call `max_tokens` (the task's effective limit) in its place.
    params: dict[str, Any]

    async def structured(
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        context: dict[str, Any],
        max_tokens: int | None = None,
        # Which attempt of `ctx.generate` this is (1, then 2+ for repairs). Only the cassettes
        # use it, so two attempts with identical prompts keep separate recordings.
        attempt: int = 1,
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
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        context: dict[str, Any],
        max_tokens: int | None = None,  # a mock answer has no length limit
        attempt: int = 1,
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
    """The model's answer as text: its text content and any refusal text, then its tool calls
    (where structured output arrives with tool calling) as a JSON list of `{"name", "args"}`.

    A tool call whose arguments were not valid JSON (LangChain's `invalid_tool_calls`) is in
    that list too, its `args` the raw argument string, so a malformed answer is still traced,
    and the eval checks that read every attempt's raw answer still see what it said. A refusal
    (OpenAI's `refusal` field, or a refusal content block) is kept as text: the trace shows why
    there was no answer."""
    if message is None:
        return ""
    content = getattr(message, "content", "")
    parts: list[str] = []
    if isinstance(content, str):
        if content:
            parts.append(content)
    else:
        for b in content:
            if not isinstance(b, dict):
                parts.append(str(b))
            elif b.get("type") == "text":
                parts.append(str(b.get("text", "")))
            elif b.get("type") == "refusal":
                parts.append(str(b.get("refusal") or ""))
    refusal = (getattr(message, "additional_kwargs", None) or {}).get("refusal")
    if refusal and str(refusal) not in parts:
        parts.append(str(refusal))
    calls = [
        {"name": c.get("name"), "args": c.get("args")}
        for c in (
            *(getattr(message, "tool_calls", None) or []),
            *(getattr(message, "invalid_tool_calls", None) or []),
        )
    ]
    if calls:
        parts.append(json.dumps(calls, ensure_ascii=False, default=str))
    return "\n".join(p for p in parts if p)


def refused(message: Any, error: object = None) -> bool:
    """Whether the model declined to answer although its stop reason does not say so: an
    OpenAI(-compatible) structured-output refusal ends with finish_reason `stop`, the reason
    only in the message's `refusal` field (LangChain raises `ModelRefusalError` on it inside the
    include_raw parser, so it arrives as `parsing_error`) and in the normalised finish reason."""
    refusal_error = getattr(sys.modules.get("langchain_core.exceptions"), "ModelRefusalError", None)
    if isinstance(refusal_error, type) and isinstance(error, refusal_error):
        return True
    if message is None:
        return False
    meta = getattr(message, "response_metadata", None) or {}
    if meta.get("normalized_finish_reason") == "refusal":
        return True
    if (getattr(message, "additional_kwargs", None) or {}).get("refusal"):
        return True
    content = getattr(message, "content", "")
    return not isinstance(content, str) and any(
        isinstance(b, dict) and b.get("type") == "refusal" for b in content
    )


def _tokens(usage: Any, field: str) -> int | None:
    """One token count from a usage report (a dict or an SDK object), or None if it has none."""
    value = usage.get(field) if isinstance(usage, dict) else getattr(usage, field, None)
    return None if value is None else int(value)


def stop_reason(message: Any) -> str | None:
    """Anthropic reports `stop_reason`, OpenAI-compatible servers `finish_reason`."""
    meta = getattr(message, "response_metadata", None) or {}
    reason = meta.get("stop_reason") or meta.get("finish_reason")
    return str(reason) if reason else None


_PROBLEMS_CAP = 10  # validation errors listed in a repair note
_PROBLEM_MSG_CAP = 200  # characters of each validator message
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _schema_names(schema: type[BaseModel] | None) -> set[str]:
    """Every property name anywhere in `schema` (nested models included)."""
    if schema is None:
        return set()
    names: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                names.update(str(k) for k in props)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    try:
        walk(schema.model_json_schema())
    except Exception:  # a schema LangChain accepts but pydantic can't describe: no names
        return set()
    return names


def _validation_error(error: object) -> ValidationError | None:
    """The pydantic ValidationError behind `error`, following its causes (a LangChain
    OutputParserException wraps one)."""
    seen = 0
    while isinstance(error, BaseException) and seen < 5:
        if isinstance(error, ValidationError):
            return error
        error = error.__cause__ or error.__context__
        seen += 1
    return None


def schema_problems(error: object, schema: type[BaseModel] | None = None) -> tuple[str, ...]:
    """What was wrong with an answer, safe to say back to the model in a repair note: for a
    pydantic ValidationError, each error's location and message, without its input value. A
    location part that is not a field of `schema` (a key the model made up) is replaced, so
    nothing the model wrote comes back as an instruction. Anything else gives no problems,
    and the note says only that the answer was not valid for the schema."""
    found = _validation_error(error)
    if found is None:
        return ()
    names = _schema_names(schema)
    problems: list[str] = []
    for err in found.errors(include_url=False, include_input=False, include_context=False):
        parts = []
        for part in err.get("loc", ()):
            if isinstance(part, int):
                parts.append(str(part))
            elif isinstance(part, str) and part in names and _IDENTIFIER.fullmatch(part):
                parts.append(part)
            else:
                parts.append("<unexpected key>")
        where = ".".join(parts) or "(the whole answer)"
        message = str(err.get("msg", "invalid"))[:_PROBLEM_MSG_CAP]
        problems.append(f"{where}: {message}")
        if len(problems) == _PROBLEMS_CAP:
            break
    return tuple(problems)


def _escaped_output_error(
    e: BaseException, schema: type[BaseModel], model_name: str, ms: int
) -> ModelOutputError | None:
    """A parse failure raised from inside the client call instead of being reported as
    `parsing_error`, as a ModelOutputError (or None when `e` is not one).

    With `openai_compatible` and the default `json_schema` method the openai SDK parses the
    answer itself: a schema mismatch escapes as a pydantic ValidationError, a cut-off answer as
    `LengthFinishReasonError`, a filtered one as `ContentFilterFinishReasonError`. A LangChain
    `OutputParserException` raised inside the model step is one too. The openai module is looked
    up, not imported: if it was never loaded (an anthropic-only install), the error can't be one
    of its own."""
    openai = sys.modules.get("openai")
    finish_errors: tuple[type[BaseException], ...] = ()
    if openai is not None:
        finish_errors = tuple(
            cls
            for cls in (
                getattr(openai, "LengthFinishReasonError", None),
                getattr(openai, "ContentFilterFinishReasonError", None),
            )
            if isinstance(cls, type)
        )
    refusal = getattr(sys.modules.get("langchain_core.exceptions"), "ModelRefusalError", None)
    if finish_errors and isinstance(e, finish_errors):
        completion = getattr(e, "completion", None)
        choices = getattr(completion, "choices", None) or []
        choice = choices[0] if choices else None
        message = getattr(choice, "message", None)
        usage = getattr(completion, "usage", None)
        text = getattr(message, "content", None) or getattr(message, "refusal", None) or ""
        reason = getattr(choice, "finish_reason", None) or (
            "length" if type(e).__name__ == "LengthFinishReasonError" else "content_filter"
        )
        return ModelOutputError(
            f"Model output did not match {schema.__name__}",
            detail=str(e),
            model=model_name,
            raw_text=str(text),
            stop_reason=str(reason),
            input_tokens=_tokens(usage, "prompt_tokens"),
            output_tokens=_tokens(usage, "completion_tokens"),
            ms=ms,
        )
    if isinstance(refusal, type) and isinstance(e, refusal):
        raw = getattr(e, "raw_message", None)
        usage = getattr(raw, "usage_metadata", None)
        # An OpenAI refusal ends with finish_reason `stop`; only a filtered answer keeps its own.
        reason = stop_reason(raw)
        return ModelOutputError(
            f"Model output did not match {schema.__name__}",
            detail=str(e),
            model=model_name,
            raw_text=raw_text(raw),
            stop_reason=reason if reason in DECLINED else "refusal",
            input_tokens=_tokens(usage, "input_tokens"),
            output_tokens=_tokens(usage, "output_tokens"),
            ms=ms,
        )
    parser_error = getattr(
        sys.modules.get("langchain_core.exceptions"), "OutputParserException", None
    )
    if isinstance(parser_error, type) and isinstance(e, parser_error):
        # Raised inside the model step rather than reported as `parsing_error`, out of reach of
        # the include_raw fallback (the app builds Anthropic's function_calling runnable itself,
        # `anthropic_tool_runnable`, so langchain-anthropic's own raising check is not used). It
        # keeps the answer in `llm_output` when it has one; usage and stop reason are lost with
        # the message, so the token counts stay unknown.
        return ModelOutputError(
            f"Model output did not match {schema.__name__}",
            detail=str(e),
            model=model_name,
            raw_text=str(getattr(e, "llm_output", None) or ""),
            ms=ms,
            problems=schema_problems(e, schema),
        )
    if isinstance(e, ValidationError | json.JSONDecodeError):
        # The SDK keeps no completion on these; an unparseable answer is the error's input.
        text = ""
        if isinstance(e, ValidationError):
            for first in e.errors(include_url=False)[:1]:
                if first["type"] == "json_invalid" and isinstance(first["input"], str):
                    text = first["input"]
        else:
            text = e.doc
        return ModelOutputError(
            f"Model output did not match {schema.__name__}",
            detail=str(e),
            model=model_name,
            raw_text=text,
            ms=ms,
            problems=schema_problems(e, schema),
        )
    return None


def anthropic_tool_runnable(model: Any, schema: type[BaseModel]) -> Any:
    """`function_calling` for a ChatAnthropic model, built here instead of by
    `with_structured_output`: the same tool and parser, the same include_raw fallback, but the
    answer message is always kept.

    langchain-anthropic cannot force a tool call on current Claude models (the default
    LLM_MODEL among them) or with thinking on. There it pipes the model through a check that
    raises a bare OutputParserException when no tool was called, inside the model step, which
    loses the message: its stop reason (so a cut-off answer looked repairable), its usage and its
    text. Here an answer with no tool call parses to nothing and is an ordinary
    `ModelOutputError` with all three. The tool is still forced where the model allows it, and
    parallel tool use is turned off (`disable_parallel_tool_use`), so the model sends one call."""
    from langchain_anthropic import chat_models
    from langchain_core.output_parsers.openai_tools import PydanticToolsParser
    from langchain_core.runnables import RunnableMap, RunnablePassthrough

    tool = chat_models.convert_to_anthropic_tool(schema)
    # Private in langchain-anthropic; if it moves, never force (every model accepts that).
    supports_forced = getattr(chat_models, "_supports_forced_tool_choice", lambda _model: False)
    thinking = getattr(model, "thinking", None) or {}
    forced = supports_forced(str(model.model)) and thinking.get("type") not in (
        "enabled",
        "adaptive",
    )
    options: dict[str, Any] = {"tool_choice": tool["name"]} if forced else {}
    # One tool call only: the parser reads the first, so a second call would be an answer no one
    # checks (the eval harness reads every call in the raw answer all the same).
    llm = model.bind_tools(
        [schema],
        ls_structured_output_format={"kwargs": {"method": "function_calling"}, "schema": tool},
        parallel_tool_calls=False,
        **options,
    )
    parser = PydanticToolsParser(tools=[schema], first_tool_only=True)
    parse = RunnablePassthrough.assign(
        parsed=(lambda x: x["raw"]) | parser, parsing_error=lambda _: None
    )
    none = RunnablePassthrough.assign(parsed=lambda _: None)
    return RunnableMap(raw=llm) | parse.with_fallbacks([none], exception_key="parsing_error")


def json_mode_system(system: str, schema: type[BaseModel]) -> str:
    """`system` plus the instruction to answer with one JSON object fitting `schema`. With
    `json_mode` the server is asked only for some JSON object (OpenAI's API refuses that unless
    a message says "JSON"), and the task prompts don't list the output fields, so without this
    the model would have to guess every key."""
    schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False, sort_keys=True)
    return (
        f"{system}\n\nAnswer with a single JSON object, with no other text and no code fences, "
        f"that matches this JSON Schema:\n{schema_json}"
    )


class ChatModelProvider:
    """A LangChain chat model asked for structured output.

    `structured_method` is passed to `with_structured_output(method=...)` when set (None keeps
    LangChain's default). With `json_mode` the server is only asked for a JSON object, so the
    system prompt gets the schema (`json_mode_system`). When `params` lists `max_tokens`, each
    call runs on a copy of the model with that call's `max_tokens`, so one task can be given more
    room than another. `legacy_max_tokens` (openai_compatible, `LLM_MAX_TOKENS_FIELD=max_tokens`)
    sends that limit as the request's `max_tokens` field (in `extra_body`) instead of the
    `max_completion_tokens` LangChain renames it to."""

    def __init__(
        self,
        name: str,
        model: Any,
        model_name: str,
        params: dict[str, Any] | None = None,
        structured_method: str | None = None,
        legacy_max_tokens: bool = False,
    ) -> None:
        self.name = name
        self._model = model
        self._model_name = model_name
        self.params = params or {}
        self.structured_method = structured_method
        self.legacy_max_tokens = legacy_max_tokens

    def model_for(self, max_tokens: int | None) -> Any:
        """The chat model for one call: a copy with `max_tokens` when it differs (no network;
        LangChain chat models are Pydantic models, and both clients read the field per request)."""
        if max_tokens is None or "max_tokens" not in self.params:
            return self._model
        if self.legacy_max_tokens:
            extra = dict(getattr(self._model, "extra_body", None) or {})
            if extra.get("max_tokens") == max_tokens:
                return self._model
            extra["max_tokens"] = max_tokens
            return self._model.model_copy(update={"extra_body": extra, "max_tokens": None})
        if getattr(self._model, "max_tokens", None) == max_tokens:
            return self._model
        return self._model.model_copy(update={"max_tokens": max_tokens})

    def runnable(self, schema: type[BaseModel], max_tokens: int | None = None) -> Any:
        """The structured-output runnable for one call, without invoking it."""
        model = self.model_for(max_tokens)
        if self.name == "anthropic" and self.structured_method == "function_calling":
            return anthropic_tool_runnable(model, schema)
        options: dict[str, Any] = {"include_raw": True}
        if self.structured_method is not None:
            options["method"] = self.structured_method
        return model.with_structured_output(schema, **options)

    @property
    def constrains_schema(self) -> bool:
        """Whether the method enforces the schema while the answer is generated, so the raw
        answer can never hold a key the schema lacks: Anthropic's `json_schema` (structured
        outputs; the SDK sends the schema with `additionalProperties: false`). False wherever
        that is not known: `function_calling`, `json_mode`, and an `openai_compatible` server,
        which may or may not honour a strict schema. The eval harness leaves
        `schema_fields_only` out where this is True, since it can't fail there."""
        return self.name == "anthropic" and self.structured_method == "json_schema"

    def system_for(self, system: str, schema: type[BaseModel]) -> str:
        """The system prompt as sent: with `json_mode`, followed by the schema to answer in."""
        if self.structured_method != "json_mode":
            return system
        return json_mode_system(system, schema)

    async def structured(
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        context: dict[str, Any],
        max_tokens: int | None = None,
        attempt: int = 1,  # the request is the same on every attempt
    ) -> LLMResult:
        start = time.perf_counter()
        runnable = self.runnable(schema, max_tokens)
        messages = [("system", self.system_for(system, schema)), ("human", prompt)]
        try:
            result = cast(dict[str, Any], await runnable.ainvoke(messages))
        except Exception as e:
            ms = int((time.perf_counter() - start) * 1000)
            escaped = _escaped_output_error(e, schema, self._model_name, ms)
            if escaped is None:
                raise  # a provider error (network, auth, rate limit): never repaired
            raise escaped from e
        raw = result.get("raw")
        usage = getattr(raw, "usage_metadata", None)
        ms = int((time.perf_counter() - start) * 1000)
        error = result.get("parsing_error")
        if error or result.get("parsed") is None:
            reason = stop_reason(raw)
            if reason not in DECLINED and refused(raw, error):
                reason = "refusal"  # fails at once (`DECLINED`), never repaired as bad JSON
            if error:
                detail = str(error)
            elif getattr(raw, "invalid_tool_calls", None):
                detail = "The model's tool call arguments were not valid JSON"
            else:
                detail = "The model returned no structured output"
            raise ModelOutputError(
                f"Model output did not match {schema.__name__}",
                detail=detail,
                model=self._model_name,
                raw_text=raw_text(raw),
                stop_reason=reason,
                input_tokens=_tokens(usage, "input_tokens"),
                output_tokens=_tokens(usage, "output_tokens"),
                ms=ms,
                problems=schema_problems(error, schema) if error else (),
            )
        return LLMResult(
            output=result["parsed"],
            model=self._model_name,
            input_tokens=_tokens(usage, "input_tokens"),
            output_tokens=_tokens(usage, "output_tokens"),
            ms=ms,
            raw_text=raw_text(raw),
            stop_reason=stop_reason(raw),
        )


class LLMConfigError(RuntimeError):
    """The configured LLM provider can't be built: a missing setting or package."""


def _import_chat_model(provider: str, module: str, cls: str, package: str) -> Any:
    """Import a LangChain chat model class, or say which package to install."""
    try:
        return getattr(importlib.import_module(module), cls)
    except ImportError as e:
        raise LLMConfigError(
            f"LLM_PROVIDER={provider} needs the {package} package: install it "
            "(`uv sync` from backend/), or use LLM_PROVIDER=mock"
        ) from e


def build_provider(s: Settings) -> LLMProvider:
    """The provider `LLM_PROVIDER` names, wrapped to record cassettes when
    `LLM_RECORD_CASSETTES` is set. Raises `LLMConfigError` naming what to fix when a setting,
    package or folder is missing (`Settings` checks the settings too, but a copied or edited
    Settings object skips its validators)."""
    problem = llm_config_problem(s)
    if problem:
        raise LLMConfigError(problem)
    if s.llm_provider == "mock":
        return MockProvider(latency_ms=s.mock_llm_latency_ms)
    from app.agents import cassettes  # imports this module, so not at the top

    if s.llm_provider == "replay":
        assert s.llm_cassette_dir is not None  # llm_config_problem checked it
        directory = Path(s.llm_cassette_dir)
        if not directory.is_dir():
            raise LLMConfigError(
                f"LLM_CASSETTE_DIR={s.llm_cassette_dir} is not a folder: point it at the "
                "folder of recorded cassettes"
            )
        return cassettes.ReplayProvider(directory)
    provider = _build_chat_provider(s)
    if not s.llm_record_cassettes:
        return provider
    directory = Path(s.llm_record_cassettes)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise LLMConfigError(
            f"LLM_RECORD_CASSETTES={s.llm_record_cassettes} can't be used as a folder: {e}"
        ) from e
    return cassettes.RecordingProvider(provider, directory)


# Seconds the openai_compatible client waits for a connection, as the OpenAI SDK's own default
# does (`DEFAULT_TIMEOUT`): LLM_TIMEOUT_SECONDS covers the answer being written, and a host that
# drops packets should still fail in seconds, not after the whole timeout on every retry.
# ChatAnthropic takes only a float (its public `timeout` field), so the Anthropic client uses
# LLM_TIMEOUT_SECONDS for connecting too.
CONNECT_TIMEOUT_SECONDS = 5.0


def _openai_timeout(seconds: float) -> Any:
    """`seconds` for reading, writing and the pool, but at most `CONNECT_TIMEOUT_SECONDS` to
    connect, as the OpenAI SDK's own Timeout class (ChatOpenAI's public `timeout` field takes
    one; a bare float would set the connect timeout to the whole of it too)."""
    timeout_cls = importlib.import_module("openai").Timeout
    return timeout_cls(seconds, connect=min(CONNECT_TIMEOUT_SECONDS, seconds))


def _build_chat_provider(s: Settings) -> ChatModelProvider:
    """The real LangChain client for `anthropic` or `openai_compatible` (no network call)."""
    # Traced on every call (max_tokens replaced by the task's own limit, see `Prompt`).
    params: dict[str, Any] = {"temperature": 0, "max_tokens": s.llm_max_tokens}
    # Client behaviour, not traced: give up on a request after this long, and let the client
    # retry a failed request this many times before the error reaches the run.
    # openai_compatible keeps the SDK's 5-second connect timeout (`_openai_timeout`).
    client: dict[str, Any] = {"max_retries": s.llm_max_retries}
    if s.llm_provider == "anthropic":
        chat_anthropic = _import_chat_model(
            "anthropic", "langchain_anthropic", "ChatAnthropic", "langchain-anthropic"
        )
        # No temperature: current Claude models (the default LLM_MODEL among them) refuse any
        # but their own, and langchain-anthropic rejects such a request before sending it.
        params = {"max_tokens": s.llm_max_tokens}
        # The timeout as a float, through ChatAnthropic's public field. Not the SDK's Timeout
        # object: LLM_TIMEOUT_SECONDS=600 would then equal the SDK's DEFAULT_TIMEOUT, and the
        # SDK refuses any non-streamed request with max_tokens above about 21,333 when the
        # client's timeout is its default ("Streaming is required ..."), before sending it.
        anthropic = chat_anthropic(
            model=s.llm_model,
            api_key=s.anthropic_api_key,
            timeout=float(s.llm_timeout_seconds),
            **params,
            **client,
        )
        # json_schema by default: Claude's structured outputs (`output_config.format`).
        # LangChain's own default, function_calling, can't force a tool call on current Claude
        # models (the default LLM_MODEL among them), so an answer could come back as prose.
        method = s.llm_structured_method or "json_schema"
        return ChatModelProvider("anthropic", anthropic, s.llm_model, params, method)
    chat_openai = _import_chat_model(
        "openai_compatible", "langchain_openai", "ChatOpenAI", "langchain-openai"
    )
    legacy = s.llm_max_tokens_field == "max_tokens"
    limit: dict[str, Any] = (
        {"extra_body": {"max_tokens": s.llm_max_tokens}}
        if legacy
        else {"max_tokens": s.llm_max_tokens}
    )
    openai = chat_openai(
        model=s.llm_model,
        base_url=s.llm_base_url,
        api_key=s.openai_api_key or "not-needed",
        temperature=params["temperature"],
        timeout=_openai_timeout(s.llm_timeout_seconds),
        **limit,
        **client,
    )
    return ChatModelProvider(
        "openai_compatible",
        openai,
        s.llm_model,
        params,
        s.llm_structured_method,
        legacy_max_tokens=legacy,
    )


@lru_cache
def get_llm() -> LLMProvider:
    return build_provider(get_settings())


def checked_provider(
    settings: Settings, build: Callable[[Settings], LLMProvider] = build_provider
) -> LLMProvider:
    """`build(settings)`, with whatever a client constructor raises turned into an
    LLMConfigError whose message never holds a setting's value: a pydantic error gives only its
    messages, with the original error (whose text quotes its input, the API key among it) left
    unchained; anything else gives its message. Used by the app's boot check and the eval CLI."""
    try:
        return build(settings)
    except LLMConfigError:
        raise
    except ValidationError as e:  # a constructor rejecting a setting: messages only
        problems = "; ".join(
            str(err.get("msg", "invalid"))
            for err in e.errors(include_url=False, include_input=False, include_context=False)
        )
        failure = f"Could not set up LLM_PROVIDER={settings.llm_provider}: {problems}"
    except Exception as e:  # anything else a constructor raises
        raise LLMConfigError(f"Could not set up LLM_PROVIDER={settings.llm_provider}: {e}") from e
    raise LLMConfigError(failure)


def check_llm_at_boot() -> LLMProvider:
    """Build the provider once when the app starts (the FastAPI lifespan), so a missing setting,
    package or cassette folder stops the app with a clear message instead of failing the first
    agent run. Makes no network call: building a LangChain chat model only stores its settings.

    The message never holds a setting's value: invalid settings give only `get_settings`'s
    names and messages, and a client constructor's error is handled by `checked_provider`."""
    try:
        settings = get_settings()
    except SettingsError as e:
        raise LLMConfigError(str(e)) from None
    return checked_provider(settings, lambda _s: get_llm())
