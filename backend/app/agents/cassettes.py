"""Record and replay real model answers as cassettes (SPEC 4.1 rule 8).

A cassette is one JSON file per model call, named `<task>.<key>.json`. The key is the SHA-256 of
the call's inputs: the task, the system prompt's hash, the output schema's hash, the user
prompt's hash, the call's token limit (`max_tokens`) and the attempt number within
`ctx.generate`. Change any of them and the key changes, so a replay never answers a question it
was not recorded for: an answer cut off (or not) under one token limit is never replayed under
another, and two attempts whose prompts happen to be identical (a repair that failed the same
way twice) keep a cassette each. The model is not in the key: one folder holds one model's
recording, and the cassette names the model it came from.

- **Record** (`LLM_RECORD_CASSETTES=<dir>` with `anthropic` or `openai_compatible`):
  `RecordingProvider` wraps the real provider and writes a cassette after each structured call
  that came back, including one whose answer failed the schema (`ModelOutputError`), so the
  repair path replays too. Each attempt gets a key of its own (the attempt number is in it).
  Provider errors (timeouts, refusals to connect) are not recorded. A cassette that can't be
  written (a full or read-only folder, or anything else that goes wrong building or writing it)
  is logged and skipped: the answer that came back is still returned, and a bad answer is still
  raised as the same `ModelOutputError`, so it is repaired. Cassettes are written as ASCII JSON
  (escaped as `\\uXXXX`), so text that isn't valid UTF-8, such as a lone surrogate decoded from a
  provider's JSON, is kept exactly and never fails the write. The cassette also keeps the call's
  time in milliseconds (`ms`), as the provider reported it, what the provider added to the
  system prompt (`system_suffix`, the schema `json_mode` appends; `system_sent` for a provider
  that rewrites it) and whether its structured-output method enforced the schema while
  generating (`constrains_schema`).
- **Replay** (`LLM_PROVIDER=replay` with `LLM_CASSETTE_DIR=<dir>`): `ReplayProvider` answers from
  the cassettes and never calls a model. The stored answer is validated against today's schema
  again, so a schema change shows up as a clear error, and a missing cassette names the task and
  key and says how to record one. A replayed call reports the recording's `ms` and token counts
  (a cassette written before `ms` was stored reports the time it took to read it). Its
  `system_for` gives the system prompt as the recording sent it (from `system_suffix` or
  `system_sent`), so a replayed trace shows the same addition the live one did; a cassette
  written before these were stored replays the prompt file's text. It costs
  nothing: its trace shows the provider
  `replay`, and governance leaves replayed calls out of the token totals and the illustrative
  cost (the recorded counts stay in the trace for reference).

A cassette stores hashes of the prompts, not the prompts, but it keeps the model's answer, which
restates the facts it was given (in a pseudonymised task, tokens rather than names): cassettes
must only ever hold synthetic data. A prompt that
contains today's date gets a new key every day; the eval harness uses fixed facts for that reason.
"""

import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from app.agents import prompts
from app.agents.llm import LLMProvider, LLMResult, ModelOutputError
from app.services.audit import canonical_json

T = TypeVar("T", bound=BaseModel)

FORMAT = 2  # bump when the cassette layout or key changes (2: max_tokens and attempt in the key)

log = logging.getLogger(__name__)


class CassetteError(RuntimeError):
    """A cassette is missing, unreadable or no longer matches the schema. Never repaired."""


def key_inputs(
    task: str,
    system: str,
    schema: type[BaseModel],
    prompt: str,
    *,
    max_tokens: int | None = None,
    attempt: int = 1,
) -> dict[str, Any]:
    """What identifies one call (stored in the cassette, so a reader can see why a key changed):
    hashes of the prompts and schema, the token limit the call ran under and its attempt
    number."""
    return {
        "task": task,
        "prompt_hash": prompts.sha256(system),
        "schema_hash": prompts.schema_hash(schema),
        "user_prompt_hash": prompts.sha256(prompt),
        "max_tokens": max_tokens,
        "attempt": attempt,
    }


def cassette_key(
    task: str,
    system: str,
    schema: type[BaseModel],
    prompt: str,
    *,
    max_tokens: int | None = None,
    attempt: int = 1,
) -> str:
    """SHA-256 of the call's key inputs."""
    inputs = key_inputs(task, system, schema, prompt, max_tokens=max_tokens, attempt=attempt)
    return prompts.sha256(canonical_json(inputs))


def cassette_path(directory: Path, task: str, key: str) -> Path:
    """Where the cassette for one call lives. Task names are plain registry ids, never paths."""
    if not task or Path(task).name != task or task.startswith("."):
        raise ValueError(f"Task name {task!r} can't be used as a cassette file name")
    return directory / f"{task}.{key}.json"


def _write(path: Path, cassette: dict[str, Any]) -> None:
    """Write a cassette in one step (a temporary file of its own, then a rename), so a reader
    never sees half of one and two writers of the same key never share a temporary file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            # ASCII: a lone surrogate is written as its \uXXXX escape and read back unchanged.
            f.write(json.dumps(cassette, ensure_ascii=True, indent=2) + "\n")
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _try_write(path: Path, make: Callable[[], dict[str, Any]]) -> None:
    """Build and write a cassette; any failure is logged, never raised. The model call it records
    already happened (and was paid for), so a full or read-only folder, or an answer that can't
    be serialised, must not throw that answer away or replace its `ModelOutputError`."""
    try:
        _write(path, make())
    except Exception as e:
        log.warning("Cassette %s was not written: %s: %s", path, type(e).__name__, e)


def _count(value: Any) -> int | None:
    return None if value is None else int(value)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class RecordingProvider:
    """Wraps a real provider and writes a cassette for each call that came back.

    `source` says how the cassettes were made; by default it names the wrapped provider. A test
    that records through a fake must say so here, so no cassette passes for a real recording."""

    def __init__(self, inner: LLMProvider, directory: Path, source: str | None = None) -> None:
        self.inner = inner
        self.name = inner.name  # traces show the real provider; the cassette is a side effect
        self.params = inner.params
        self.directory = directory
        self.source = source or f"recorded from LLM_PROVIDER={inner.name}"

    def system_for(self, system: str, schema: type[BaseModel]) -> str:
        """The system prompt the wrapped provider sends (for the trace)."""
        inner = getattr(self.inner, "system_for", None)
        return str(inner(system, schema)) if callable(inner) else system

    @property
    def constrains_schema(self) -> bool:
        """Whether the wrapped provider's method enforces the schema while generating."""
        return getattr(self.inner, "constrains_schema", False) is True

    async def structured(
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        context: dict[str, Any],
        max_tokens: int | None = None,
        attempt: int = 1,
    ) -> LLMResult:
        inputs = key_inputs(task, system, schema, prompt, max_tokens=max_tokens, attempt=attempt)
        key = cassette_key(task, system, schema, prompt, max_tokens=max_tokens, attempt=attempt)
        path = cassette_path(self.directory, task, key)
        try:
            result = await self.inner.structured(
                task=task,
                system=system,
                prompt=prompt,
                schema=schema,
                context=context,
                max_tokens=max_tokens,
                attempt=attempt,
            )
        except ModelOutputError as e:
            _try_write(
                path,
                partial(
                    self._cassette,
                    inputs,
                    key,
                    system,
                    schema,
                    outcome="model_output_error",
                    model=e.model,
                    parsed=None,
                    error={
                        "message": str(e),
                        "detail": e.detail,
                        "problems": list(e.problems),
                    },
                    raw_text=e.raw_text,
                    stop_reason=e.stop_reason,
                    input_tokens=e.input_tokens,
                    output_tokens=e.output_tokens,
                    ms=e.ms,
                ),
            )
            raise
        _try_write(
            path,
            lambda: self._cassette(
                inputs,
                key,
                system,
                schema,
                outcome="ok",
                model=result.model,
                parsed=result.output.model_dump(mode="json"),
                error=None,
                raw_text=result.raw_text,
                stop_reason=result.stop_reason,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                ms=result.ms,
            ),
        )
        return result

    def _cassette(
        self,
        inputs: dict[str, str],
        key: str,
        system: str,
        schema: type[BaseModel],
        **answer: Any,
    ) -> dict[str, Any]:
        # The system prompt as sent: only what the provider added to the prompt file's text
        # (its hash is already in the key), or all of it when the provider rewrote it.
        sent = self.system_for(system, schema)
        as_sent: dict[str, str] = {}
        if sent.startswith(system) and sent != system:
            as_sent["system_suffix"] = sent.removeprefix(system)
        elif sent != system:
            as_sent["system_sent"] = sent
        return {
            "format": FORMAT,
            "source": self.source,
            "key": key,
            **inputs,
            **answer,
            **as_sent,
            "constrains_schema": self.constrains_schema,
            "recorded_at": _now(),
        }


class ReplayProvider:
    """Answers from cassettes written by `RecordingProvider`. Never calls a model."""

    name = "replay"

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.params: dict[str, Any] = {}  # the recorded call's parameters are not replayed
        self._sent: dict[tuple[str, str], tuple[str, str]] | None = None  # see `_scan`
        self._constrained = False

    def _scan(self) -> dict[tuple[str, str], tuple[str, str]]:
        """Read every cassette once: what each (prompt hash, schema hash) recording added to the
        system prompt (`("suffix", text)`, empty when nothing) or sent instead of it
        (`("sent", text)`), and whether every recording's method enforced the schema.
        `system_for` runs before the call and has no user prompt, so no key: it can only look a
        recording up by the system prompt and the schema. When recordings disagree, the latest
        one counts. A cassette that can't be read is skipped here; replaying it says why."""
        if self._sent is not None:
            return self._sent
        latest: dict[tuple[str, str], tuple[str, str, str]] = {}
        flags: list[bool] = []
        for path in sorted(self.directory.glob("*.json")):
            try:
                cassette = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(cassette, dict) or cassette.get("format") != FORMAT:
                continue
            flags.append(cassette.get("constrains_schema") is True)
            ids = (str(cassette.get("prompt_hash")), str(cassette.get("schema_hash")))
            when = str(cassette.get("recorded_at") or "")
            suffix, sent = cassette.get("system_suffix"), cassette.get("system_sent")
            if isinstance(sent, str):
                found = ("sent", sent)
            elif isinstance(suffix, str):
                found = ("suffix", suffix)
            else:  # sent as written, or recorded before these were stored
                found = ("suffix", "")
            if ids not in latest or when >= latest[ids][0]:
                latest[ids] = (when, *found)
        self._sent = {ids: (kind, text) for ids, (_, kind, text) in latest.items()}
        self._constrained = bool(flags) and all(flags)
        return self._sent

    def system_for(self, system: str, schema: type[BaseModel]) -> str:
        """The system prompt as the recording sent it (for the trace): the prompt file's text
        plus what the recorded provider added (`json_mode`'s schema), or as it was rewritten."""
        found = self._scan().get((prompts.sha256(system), prompts.schema_hash(schema)))
        if found is None:
            return system
        kind, text = found
        return system + text if kind == "suffix" else text

    @property
    def constrains_schema(self) -> bool:
        """True when every cassette in the folder was recorded with a method that enforces the
        schema while generating, so its raw answers can never hold an extra key."""
        self._scan()
        return self._constrained

    async def structured(
        self,
        *,
        task: str,
        system: str,
        prompt: str,
        schema: type[T],
        context: dict[str, Any],
        max_tokens: int | None = None,
        attempt: int = 1,
    ) -> LLMResult:
        start = time.perf_counter()
        key = cassette_key(task, system, schema, prompt, max_tokens=max_tokens, attempt=attempt)
        cassette = self._load(task, key)
        model = f"replay:{cassette.get('model', 'unknown')}"
        # The recording's time; a cassette written before `ms` was stored reports the read time.
        recorded_ms = _count(cassette.get("ms"))
        ms = int((time.perf_counter() - start) * 1000) if recorded_ms is None else recorded_ms
        # None when the recorded call's usage was unknown, as `LLMResult` and the error allow.
        input_tokens = _count(cassette.get("input_tokens"))
        output_tokens = _count(cassette.get("output_tokens"))
        raw_text = str(cassette.get("raw_text") or "")
        stop_reason = cassette.get("stop_reason")
        if cassette.get("outcome") == "model_output_error":
            error = cassette.get("error") or {}
            raise ModelOutputError(
                str(error.get("message") or f"Model output did not match {schema.__name__}"),
                detail=str(error.get("detail") or ""),
                model=model,
                raw_text=raw_text,
                stop_reason=stop_reason,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                ms=ms,
                problems=tuple(str(p) for p in error.get("problems") or ()),
            )
        try:
            output = schema.model_validate(cassette.get("parsed"))
        except ValidationError as e:
            raise CassetteError(
                f"Cassette {task}.{key}.json no longer matches {schema.__name__}: "
                f"{e.error_count()} validation error(s), first: {e.errors()[0]['msg']}. "
                "The schema or its validation changed since it was recorded: record it again."
            ) from e
        return LLMResult(
            output=output,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            ms=ms,
            raw_text=raw_text,
            stop_reason=stop_reason,
        )

    def _load(self, task: str, key: str) -> dict[str, Any]:
        """The cassette for this call, or a clear error saying why there is none."""
        path = cassette_path(self.directory, task, key)
        if not path.is_file():
            raise CassetteError(
                f"No cassette for task {task!r} (key {key}) in {self.directory}. A changed prompt, "
                "schema, set of facts, token limit (LLM_MAX_TOKENS or the prompt's max_tokens) or "
                "number of repair attempts gives a new key. To record one, run the same call with "
                f"a real provider and LLM_RECORD_CASSETTES={self.directory} (the eval command "
                f"line also takes --record {self.directory})."
            )
        try:
            cassette = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise CassetteError(f"Cassette {path.name} can't be read: {e}") from e
        if not isinstance(cassette, dict) or cassette.get("format") != FORMAT:
            raise CassetteError(f"Cassette {path.name} is not a format {FORMAT} cassette")
        if cassette.get("key") != key or cassette.get("task") != task:
            raise CassetteError(f"Cassette {path.name} was recorded for another call")
        return cassette
