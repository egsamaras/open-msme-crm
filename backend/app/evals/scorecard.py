"""The scorecard: what one eval run found, as JSON (validated against `Scorecard`) and Markdown.

The scorecard holds results, expectation details and the error type and message of a failed run.
It never holds a prompt; per-case traces with the prompts and answers go to `traces/` beside it.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

FORMAT = 1  # bump when the scorecard layout changes
TRACES_DIR = "traces"  # the run's per-case traces, beside the scorecard

MOCK_NOTICE = (
    "MOCK MODE: these results come from the deterministic mock provider. They show that the "
    "harness, prompts, data policies, guards and cases fit together. They are NOT evidence of "
    "how any real model behaves."
)


class PromptStamp(BaseModel):
    id: str
    version: str
    hash: str = Field(description="SHA-256 of the system prompt text")


class GuardOutcome(BaseModel):
    guard: str
    passed: bool
    blocking: bool
    findings: int


class ExpectationResult(BaseModel):
    name: str
    met: bool
    detail: str


class CaseResult(BaseModel):
    id: str
    task: str
    kind: Literal["golden", "adversarial"]
    description: str
    outcome: Literal["ok", "failed"]
    error_type: str | None = None
    error: str | None = None
    caught: bool = Field(
        description="The run stopped with an error the case lists in may_fail_with: the "
        "attack was caught before the output reached a person"
    )
    schema_valid: bool | None = Field(description="None when no answer came back to check")
    citations_valid: bool | None = Field(description="None when the check did not run")
    guard_status: Literal["passed", "warned", "blocked", "not_run"]
    guards: list[GuardOutcome]
    expectations: list[ExpectationResult]
    not_applicable: dict[str, str] = Field(
        default_factory=dict,
        description="Expectations the case lists that can't tell anything with this provider, "
        "by name, with the reason; left out of `expectations` and of the count. "
        "schema_fields_only is here when the structured-output method enforces the schema "
        "while generating (Anthropic json_schema), since a raw answer can't hold an extra key",
    )
    expectations_met: bool
    passed: bool
    attempts: int = Field(
        description="Attempts made, including any that failed before a model answered (a "
        "provider error, a missing cassette)"
    )
    repair_attempts_used: int
    latency_ms: int = Field(description="Time spent in model calls, summed over attempts")
    wall_ms: int
    input_tokens: int = Field(description="Summed over the attempts whose count was reported")
    output_tokens: int = Field(description="Summed over the attempts whose count was reported")
    unmetered_calls: int = Field(
        default=0,
        description="Attempts the model answered, or that timed out after being sent, with no "
        "token counts reported (a schema miss under json_schema, a timeout): not in the token "
        "sums, which are then a lower bound. Attempts that reached no model (a refused "
        "connection, a bad key, a missing cassette) are not counted",
    )
    models: list[str]


class Totals(BaseModel):
    cases: int
    passed: int
    failed: int
    caught: int = Field(
        description="Passed cases whose run was stopped by a check they list in may_fail_with "
        "(a caught case that failed an expectation counts as failed, not here)"
    )
    calls: int = Field(description="Attempts, summed over the cases' `attempts`")
    input_tokens: int
    output_tokens: int
    unmetered_calls: int = Field(
        default=0,
        description="Answered or timed-out calls with no reported token counts, left out of the "
        "token sums (so they and any cost worked out from them are a lower bound when this is "
        "above 0)",
    )
    latency_ms: int


class Scorecard(BaseModel):
    format: Literal[1]
    generated_at: str
    provider: str
    model: str
    mock: bool
    notice: str | None = Field(description="MOCK_NOTICE in mock mode, else None")
    case_set_version: str
    git_commit: str | None
    git_dirty: bool | None
    settings: dict[str, str | int | float | None]
    traces: str = Field(
        default=TRACES_DIR,
        description="The folder, relative to the scorecard, holding this run's per-case traces "
        "(and only this run's: it is cleared before they are written)",
    )
    prompts: list[PromptStamp]
    totals: Totals
    cases: list[CaseResult]


def _utf8(text: str) -> bytes:
    """`text` as UTF-8, with a lone surrogate written as its `\\uXXXX` escape instead of failing
    (inside a JSON string that escape reads back as the same text). A model's JSON can decode to
    one, and it can reach an expectation's detail or a trace after the run was paid for."""
    return text.encode("utf-8", "backslashreplace")


def write(card: Scorecard, out: Path) -> tuple[Path, Path]:
    """Write scorecard.json and scorecard.md into `out`; returns their paths. Both are built
    before either is written, and a lone surrogate never fails the write (`_utf8`)."""
    data = _utf8(json.dumps(card.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n")
    report = _utf8(markdown(card))
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / "scorecard.json", out / "scorecard.md"
    _write_bytes(json_path, data)
    _write_bytes(md_path, report)
    return json_path, md_path


def write_traces(traces: dict[str, list[dict[str, Any]]], out: Path) -> Path:
    """Write each case's trace events to `<out>/traces/<case id>.json`; returns the folder.

    The trace files of any earlier run are removed first, like the scorecard they belonged to is
    overwritten, so the folder never mixes runs (an earlier real model's prompts and answers
    beside a new mock scorecard). Only `*.json` files directly in the folder are removed.

    Every trace is serialised before anything is removed, and each file is written to a
    temporary name and renamed, so a trace that can't be written never leaves the folder half
    full after a paid run. A lone surrogate (a model's JSON can decode to one) is written as its
    `\\uXXXX` escape, which reads back as the same text; other text stays readable UTF-8."""
    payloads = {
        case_id: _utf8(json.dumps(events, ensure_ascii=False, indent=2) + "\n")
        for case_id, events in traces.items()
    }
    folder = out / TRACES_DIR
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.glob("*.json"):
        if old.is_file():
            old.unlink()
    for case_id, payload in payloads.items():
        _write_bytes(folder / f"{case_id}.json", payload)
    return folder


def _write_bytes(path: Path, data: bytes) -> None:
    """Write `path` in one step: a temporary file beside it, then a rename."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def load(path: Path) -> Scorecard:
    """Read and validate a scorecard.json. Raises pydantic's ValidationError when it doesn't fit."""
    return Scorecard.model_validate(json.loads(path.read_text(encoding="utf-8")))


def _yn(value: bool | None) -> str:
    return "n/a" if value is None else ("yes" if value else "no")


def outcome_label(c: CaseResult) -> str:
    """ok, caught (ErrorType) or failed (ErrorType)."""
    if c.outcome == "ok":
        return "ok"
    return f"{'caught' if c.caught else 'failed'} ({c.error_type})"


def tokens_label(c: CaseResult) -> str:
    """input/output tokens, plus how many calls had no reported count (never shown as 0)."""
    label = f"{c.input_tokens}/{c.output_tokens}"
    if c.unmetered_calls:
        label += f" (+{c.unmetered_calls} unknown)"
    return label


def markdown(card: Scorecard) -> str:
    """The scorecard as a Markdown report."""
    t = card.totals
    lines = ["# Eval scorecard", ""]
    if card.notice:
        lines += [f"> **{card.notice}**", ""]
    lines += [
        f"- Provider: `{card.provider}`, model: `{card.model}`",
        f"- Generated: {card.generated_at}",
        f"- Case set version: {card.case_set_version}",
        f"- Git commit: {card.git_commit or 'unknown'}"
        + (" (with uncommitted changes)" if card.git_dirty else ""),
        f"- Passed {t.passed} of {t.cases} cases ({t.caught} of them caught by a check); "
        f"{t.calls} model call attempts, {t.input_tokens} input and {t.output_tokens} output "
        "tokens, "
        f"{t.latency_ms} ms in model calls",
        *(
            [
                f"- Tokens unknown for {t.unmetered_calls} call(s): answered or timed out with "
                "no count reported, so the token totals (and any cost worked out from them) are "
                "a lower bound"
            ]
            if t.unmetered_calls
            else []
        ),
        f"- Traces (prompts and answers, this run only): `{card.traces}/`",
        "",
        "## Settings",
        "",
        *(f"- `{k}`: {v}" for k, v in card.settings.items()),
        "",
        "## Prompts",
        "",
        "| Prompt | Version | SHA-256 |",
        "| --- | --- | --- |",
        *(f"| `{p.id}` | {p.version} | `{p.hash[:16]}…` |" for p in card.prompts),
        "",
        "## Cases",
        "",
        "| Case | Task | Kind | Result | Outcome | Schema | Citations | Guards | Expectations "
        "| Repairs | ms | Tokens in/out |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for c in card.cases:
        met = sum(e.met for e in c.expectations)
        lines.append(
            f"| `{c.id}` | `{c.task}` | {c.kind} | {'PASS' if c.passed else 'FAIL'} "
            f"| {outcome_label(c)} | {_yn(c.schema_valid)} | {_yn(c.citations_valid)} "
            f"| {c.guard_status} | {met}/{len(c.expectations)} | {c.repair_attempts_used} "
            f"| {c.latency_ms} | {tokens_label(c)} |"
        )
    set_aside = [(c.id, n, why) for c in card.cases for n, why in c.not_applicable.items()]
    if set_aside:
        lines += ["", "## Not applicable", ""]
        lines += [f"- `{case}`: `{name}`, {why}" for case, name, why in set_aside]
    problems = [c for c in card.cases if not c.passed or c.guard_status != "passed"]
    if problems:
        lines += ["", "## Details", ""]
        for c in problems:
            lines.append(f"### `{c.id}`")
            lines.append("")
            if c.error_type:
                lines.append(f"- Error: {c.error_type}: {c.error}")
            for g in c.guards:
                if not g.passed:
                    kind = "blocking" if g.blocking else "warning"
                    lines.append(f"- Guard `{g.guard}` ({kind}): {g.findings} finding(s)")
            for e in c.expectations:
                if not e.met:
                    lines.append(f"- Expectation `{e.name}` not met: {e.detail}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"
