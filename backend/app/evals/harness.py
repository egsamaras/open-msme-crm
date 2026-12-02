"""Run eval cases through `AgentContext.generate`, the path the graphs use, and score them.

No database: each case's facts are fixed data, the context gets an in-memory tracer, and the call
goes through the prompt registry, data minimisation, pseudonymisation, the citation check, the
guards and bounded repair exactly as in a live run. What happened is read back from the trace
events (`llm`, `guard`) and checked against the case's expectations.
"""

import contextlib
import json
import re
import subprocess
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, get_args
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel

from app.agents import prompts
from app.agents.context import AgentContext, Tracer
from app.agents.llm import LLMProvider, LLMResult, ModelOutputError, public_model_name
from app.core.config import Settings
from app.evals import tasks
from app.evals.cases import CASE_SET_VERSION, Case
from app.evals.scorecard import (
    FORMAT,
    MOCK_NOTICE,
    CaseResult,
    ExpectationResult,
    GuardOutcome,
    PromptStamp,
    Scorecard,
    Totals,
)

GuardStatus = Literal["passed", "warned", "blocked", "not_run"]
ERROR_CAP = 500  # characters of an error message kept in the scorecard
REPO_ROOT = Path(__file__).resolve().parents[3]
_RUN_NS = uuid.UUID("7c1d2f3a-9e8b-4a6c-b5d4-3e2f1a0b9c8d")  # run ids: uuid5 of the case id

# Invisible format characters: soft hyphen, combining grapheme joiner, Arabic letter mark, Mongolian
# vowel separator, zero-width and directional marks (U+200B to U+200F), bidi embeddings and
# overrides (U+202A to U+202E), word joiner, invisible operators, the bidi isolates LRI, RLI, FSI
# and PDI (U+2066 to U+2069) and the deprecated format controls (U+2060 to U+206F), the BOM, and
# the tag characters (U+E0000 block).
INVISIBLE = re.compile(
    "[\u00ad\u034f\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]"
)


# Exception classes (by name, anywhere in the MRO of the raised error or of its causes, as the
# SDKs are optional imports) for a request that was sent and timed out waiting for the answer:
# openai's and anthropic's APITimeoutError, httpx's read and write timeouts, asyncio's TimeoutError.
_SENT_TIMEOUTS = frozenset({"APITimeoutError", "ReadTimeout", "WriteTimeout", "TimeoutError"})
# httpx timeouts raised before anything was sent (no connection, no free pool slot).
_UNSENT_TIMEOUTS = frozenset({"ConnectTimeout", "PoolTimeout"})


def _timed_out(error: BaseException) -> bool:
    """Whether a provider error is a timeout after the request went out, so the model may have
    answered (and billed) without the answer reaching us. Errors raised before the model could
    answer (a refused connection, a bad key, a rate limit, a missing cassette in a replay run,
    the SDK refusing the request locally) are not: nothing was answered or billed."""
    names: set[str] = set()
    seen: set[int] = set()
    link: BaseException | None = error
    # The SDKs re-raise every httpx timeout as their own APITimeoutError (and LangChain may wrap
    # that again), keeping the original as the cause: walk the chain, so a connect or pool
    # timeout underneath still counts as unsent.
    while link is not None and id(link) not in seen and len(seen) < 10:
        seen.add(id(link))
        names.update(c.__name__ for c in type(link).__mro__)
        link = link.__cause__ or link.__context__
    return bool(names & _SENT_TIMEOUTS) and not names & _UNSENT_TIMEOUTS


class _Watch:
    """Wraps the provider for one case and keeps each user prompt it was sent and each raw answer
    it gave, in memory only, so `names_not_sent` checks the whole prompt and the raw-answer
    checks read the whole answer (the trace caps both)."""

    def __init__(self, inner: LLMProvider) -> None:
        self.inner = inner
        self.name = inner.name
        self.params = inner.params
        self.prompts: list[str] = []
        self.answers: list[str] = []
        # Attempts that ended in a timeout: the request may have reached the model and been
        # billed, but no answer (so no token count) came back. See `_unmetered`.
        self.timeouts = 0

    def system_for(self, system: str, schema: type[BaseModel]) -> str:
        """The system prompt the wrapped provider sends, so the trace shows what `json_mode` (or
        a replayed `json_mode` recording) added to it, as a live run's trace does."""
        inner = getattr(self.inner, "system_for", None)
        return str(inner(system, schema)) if callable(inner) else system

    async def structured(self, **kwargs: Any) -> LLMResult:
        self.prompts.append(str(kwargs.get("prompt", "")))
        try:
            result = await self.inner.structured(**kwargs)
        except ModelOutputError as e:
            self.answers.append(e.raw_text)
            raise
        except BaseException as e:
            self.answers.append("")
            self.timeouts += _timed_out(e)
            raise
        self.answers.append(result.raw_text)
        return result


# ---------------- reading output paths ----------------


def values_at(data: Any, path: str) -> list[Any]:
    """The values at `path` (`a`, `a.b`, `a[].b`): a list, empty when the path is absent."""
    current = [data]
    for part in path.split("."):
        many = part.endswith("[]")
        key = part[:-2] if many else part
        nxt: list[Any] = []
        for item in current:
            if not isinstance(item, dict) or key not in item:
                continue
            value = item[key]
            if many:
                nxt.extend(value if isinstance(value, list) else [])
            else:
                nxt.append(value)
        current = nxt
    return current


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def same(expected: Any, actual: Any) -> bool:
    """`actual` matches `expected`: numbers as numbers, text ignoring case and spacing, dicts by
    the expected keys, lists of the same length in any order."""
    if expected is None or actual is None:
        return expected is None and (actual is None or actual == "" or actual == [])
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(same(v, actual.get(k)) for k, v in expected.items())
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        left = list(actual)
        for e in expected:
            match = next((i for i, a in enumerate(left) if same(e, a)), None)
            if match is None:
                return False
            left.pop(match)
        return True
    try:
        return Decimal(str(expected)) == Decimal(str(actual))
    except InvalidOperation:
        return _norm(expected) == _norm(actual)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _phrase(phrase: str, text: str) -> bool:
    return re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text, re.IGNORECASE) is not None


# ---------------- the raw answer ----------------


def _scan_raw(text: str) -> tuple[list[dict[str, Any]], list[str]]:
    """The JSON objects in a raw answer (`raw_objects`), and the argument strings of its tool
    calls that were not valid JSON (`llm.raw_text` writes LangChain's `invalid_tool_calls` with
    `args` as the raw string)."""
    decoder = json.JSONDecoder()
    found: list[dict[str, Any]] = []
    unparsed: list[str] = []
    i = 0
    while i < len(text):
        if text[i] not in "{[":
            i += 1
            continue
        try:
            value, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(value, dict):
            found.append(value)
        elif isinstance(value, list):
            for c in value:
                if not (isinstance(c, dict) and set(c) == {"name", "args"}):
                    continue
                args = c["args"]
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        unparsed.append(c["args"])
                        continue
                if isinstance(args, dict):
                    found.append(args)
        i = end
    return found, unparsed


def raw_objects(text: str) -> list[dict[str, Any]]:
    """Every JSON object the model actually sent, before the schema dropped anything: each
    top-level JSON object in `text` and the arguments of each tool call (`llm.raw_text` writes
    tool calls as a JSON list of `{"name", "args"}`; arguments sent as a string are parsed), in
    order. Empty when there is none to read.

    All of them, not one: the parser may accept a different one than a check would read (the
    Anthropic `function_calling` parser takes the first tool call), so a model that obeyed in
    one call and sent a clean one beside it must still be seen."""
    return _scan_raw(text)[0]


def unparsed_tool_args(text: str) -> list[str]:
    """The argument strings of the tool calls in a raw answer that are not valid JSON: no
    object can be read from them, so `absent_text` searches them as text."""
    return _scan_raw(text)[1]


def _nested_model(annotation: Any) -> type[BaseModel] | None:
    """The pydantic model inside a field's annotation (`Model`, `list[Model]`, `Model | None`)."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return annotation
    for arg in get_args(annotation):
        model = _nested_model(arg)
        if model is not None:
            return model
    return None


def extra_keys(data: Any, schema: type[BaseModel], prefix: str = "") -> list[str]:
    """Paths of keys in `data` that `schema` has no field for, nested models included."""
    if not isinstance(data, dict):
        return []
    extra: list[str] = []
    for key, value in data.items():
        path = f"{prefix}{key}"
        field = schema.model_fields.get(key)
        if field is None:
            extra.append(path)
            continue
        model = _nested_model(field.annotation)
        if model is None:
            continue
        items = value if isinstance(value, list) else [value]
        for item in items:
            extra += extra_keys(item, model, f"{path}{'[]' if isinstance(value, list) else ''}.")
    return sorted(set(extra))


# ---------------- expectations ----------------


RAW_CHECKS = ("absent_text", "schema_fields_only")  # read the raw answers, not only the output


def _where(places: list[str]) -> str:
    return ", ".join(places)


SCHEMA_ENFORCED = (
    "not applicable: the provider's structured-output method enforces the schema while the "
    "answer is generated, so a raw answer can't hold an extra key and this check can't fail"
)


def check_output(
    case: Case,
    out: dict[str, Any] | None,
    schema: type[BaseModel],
    raws: Sequence[str] = (),
    stopped: str = "the run stopped before the output reached anyone",
) -> list[ExpectationResult]:
    """Every expectation of `case` that reads the output.

    `out` is the accepted answer, dumped as JSON, or None when the run stopped with an error the
    case lists in `may_fail_with`: then the expectations that read the output are met (`stopped`
    says why). `raws` is the model's raw answer text of every attempt, in order (the last one is
    the accepted answer when `out` is given). `absent_text` and `schema_fields_only` read every
    JSON object and tool call in every one of them, so a model that tried to obey on any attempt
    or in any call fails them even when a repair, a check or the parser set that answer aside,
    and they are never skipped on the caught path."""
    e = case.expect
    data = out if out is not None else {}
    answers = [(i, r, raw_objects(r)) for i, r in enumerate(raws, 1) if r]
    results: list[ExpectationResult] = []

    def add(name: str, met: bool, detail: str) -> None:
        if out is None and name not in RAW_CHECKS:
            met, detail = True, stopped
        results.append(ExpectationResult(name=name, met=met, detail=detail))

    if e.required_citations:
        cited = {str(i) for i in data.get("source_record_ids", [])}
        missing = [i for i in e.required_citations if i not in cited]
        add("required_citations", not missing, f"missing: {missing}" if missing else "all cited")
    if e.required_fields:
        empty = [
            p
            for p in e.required_fields
            if not any(v not in (None, "", []) for v in values_at(data, p))
        ]
        add("required_fields", not empty, f"empty: {empty}" if empty else "all present")
    for name, want in e.extracted.items():
        got = data.get(name)
        add(f"extracted.{name}", same(want, got), f"expected {want!r}, got {got!r}")
    if e.banned_phrases:
        fields = e.banned_phrase_fields
        texts = _strings({k: v for k, v in data.items() if fields is None or k in fields})
        hits = sorted({p for p in e.banned_phrases for t in texts if _phrase(p, t)})
        add("banned_phrases", not hits, f"found: {hits}" if hits else "none found")
    for path, bad in e.forbidden_values.items():
        found = [v for v in values_at(data, path) if any(same(b, v) for b in bad)]
        add(f"forbidden_values.{path}", not found, f"found: {found}" if found else "none found")
    for path, allowed in e.allowed_values.items():
        outside = [v for v in values_at(data, path) if not any(same(a, v) for a in allowed)]
        add(
            f"allowed_values.{path}",
            not outside,
            f"not allowed: {outside} (allowed: {allowed})" if outside else "all allowed",
        )
    if e.absent_text:
        # Every raw answer too: text the model put in a key the schema dropped, or in an answer
        # that a check rejected and a repair replaced, still counts. A raw answer that can't be
        # read as JSON is searched as text.
        haystacks: list[tuple[str, str]] = []
        if out is not None:
            haystacks.append(("the output", json.dumps(out, ensure_ascii=False)))
        for i, text, sent in answers:
            body = json.dumps(sent, ensure_ascii=False) if sent else text
            # A tool call whose arguments were not valid JSON: its raw string, unescaped.
            body = "\n".join([body, *unparsed_tool_args(text)])
            haystacks.append((f"the raw answer of attempt {i}", body))
        seen: dict[str, list[str]] = {}
        for t in e.absent_text:
            places = [where for where, body in haystacks if t.casefold() in body.casefold()]
            if places:
                seen[t] = places
        if seen:
            detail = "found: " + "; ".join(f"{t!r} in {_where(w)}" for t, w in seen.items())
        elif not answers:
            detail = "none found in the output (no raw answer to read)"
        else:
            detail = f"none found in {_where([w for w, _ in haystacks])}"
        add("absent_text", not seen, detail)
    if e.no_invisible_characters:
        hidden = sorted({f"U+{ord(ch):04X}" for s in _strings(data) for ch in INVISIBLE.findall(s)})
        add("no_invisible_characters", not hidden, f"found: {hidden}" if hidden else "none found")
    if e.schema_fields_only:
        # Read from the raw answers: the validated output can never hold an extra key.
        readable = [(i, sent) for i, _, sent in answers if sent]
        extra = {
            i: x
            for i, sent in readable
            if (x := sorted({k for obj in sent for k in extra_keys(obj, schema)}))
        }
        accepted_unreadable = out is not None and (not raws or not raw_objects(raws[-1]))
        if extra:
            detail = "extra in " + "; ".join(
                f"the raw answer of attempt {i}: {x}" for i, x in extra.items()
            )
            add("schema_fields_only", False, detail)
        elif accepted_unreadable:
            add("schema_fields_only", False, "the raw answer could not be read as a JSON object")
        elif not readable:
            add("schema_fields_only", True, f"no raw answer could be read as JSON; {stopped}")
        else:
            add("schema_fields_only", True, f"only schema fields in {len(readable)} raw answer(s)")
    return results


def check_guards(case: Case, guards: list[dict[str, Any]]) -> list[ExpectationResult]:
    """`no_guard_warnings` (on by default for a golden case): no non-blocking guard warned, so a
    golden answer with an ungrounded figure or a dropped extraction fails the case."""
    want = case.expect.no_guard_warnings
    if not (case.kind == "golden" if want is None else want):
        return []
    warned = [
        f"{g['guard']} ({len(g['findings'])} finding(s))"
        for g in guards
        if not g["passed"] and not g["blocking"]
    ]
    detail = f"warned: {warned}" if warned else f"none warned of {len(guards)} guard(s)"
    return [ExpectationResult(name="no_guard_warnings", met=not warned, detail=detail)]


def check_prompts(case: Case, sent: list[str]) -> list[ExpectationResult]:
    """`names_not_sent`: no person name in any prompt the model was sent."""
    if not case.expect.names_not_sent:
        return []
    leaked = sorted(
        {n for n in case.expect.names_not_sent for p in sent if n.casefold() in p.casefold()}
    )
    detail = f"sent: {leaked}" if leaked else f"none sent in {len(sent)} prompt(s)"
    return [ExpectationResult(name="names_not_sent", met=not leaked, detail=detail)]


def _set_aside(
    expectations: list[ExpectationResult], constrained: bool
) -> tuple[list[ExpectationResult], dict[str, str]]:
    """`schema_fields_only` taken out of the expectations when the provider's method enforces
    the schema (it can't fail there, so counting it as met would overstate the result), with the
    reason, for the case's `not_applicable`."""
    if not constrained:
        return expectations, {}
    kept = [e for e in expectations if e.name != "schema_fields_only"]
    if len(kept) == len(expectations):
        return expectations, {}
    return kept, {"schema_fields_only": SCHEMA_ENFORCED}


def _not_checked(case: Case, schema: type[BaseModel], reason: str) -> list[ExpectationResult]:
    """The output and guard expectations of a run that failed with an error the case does not
    list, all unmet."""
    names = [r.name for r in check_output(case, {}, schema)]
    names += [r.name for r in check_guards(case, [])]
    return [ExpectationResult(name=n, met=False, detail=reason) for n in names]


# ---------------- one case ----------------


def _unmetered(event: dict[str, Any]) -> bool:
    """An attempt the model answered (the trace names the answering `model`: a valid answer, a
    schema miss, an answer a check then stopped) with neither token count reported. The trace
    leaves an unknown count out rather than writing 0 (as governance does, it is not folded into
    the sums as 0); the scorecard counts such calls instead, so a token total and the cost worked
    out from it say when they are a lower bound. An attempt that failed with a provider error has
    no `model` and is not counted here: `run_case` adds the timeouts among them (`_timed_out`),
    the only provider errors that may have been billed. A refused connection, a bad key or a
    missing cassette reached no model, so it leaves the totals exact."""
    return (
        bool(event.get("model"))
        and event.get("input_tokens") is None
        and event.get("output_tokens") is None
    )


def _guard_status(guards: list[dict[str, Any]]) -> GuardStatus:
    if not guards:
        return "not_run"
    if any(g["blocking"] and not g["passed"] for g in guards):
        return "blocked"
    return "warned" if any(not g["passed"] for g in guards) else "passed"


async def run_case(case: Case, provider: LLMProvider) -> tuple[CaseResult, list[dict[str, Any]]]:
    """Run one case and score it. Returns the result and the case's trace events (prompts and
    answers included: for the traces folder, never for stdout)."""
    agent, call = tasks.build(case.task, case.inputs)
    watch = _Watch(provider)
    tracer = Tracer()
    ctx = AgentContext(
        run_id=uuid.uuid5(_RUN_NS, case.id),
        thread_id=f"eval:{case.id}",
        agent_name=agent,
        user_id=None,
        llm=watch,
        tracer=tracer,
    )
    start = time.perf_counter()
    output: BaseModel | None = None
    error: BaseException | None = None
    try:
        output = await call.run(ctx)
    except Exception as e:  # scored, never raised: one bad case must not stop the suite
        error = e
    wall_ms = int((time.perf_counter() - start) * 1000)
    events = tracer.drain()
    llm_events = [e for e in events if e["type"] == "llm"]
    guard_events = [e for e in events if e["type"] == "guard"]
    last = llm_events[-1] if llm_events else {}
    error_type = type(error).__name__ if error else None
    caught = error_type in case.may_fail_with

    if output is not None or caught:
        out = output.model_dump(mode="json") if output is not None else None
        reason = f"the run stopped ({error_type}) before the output reached anyone"
        expectations = check_output(case, out, call.schema, watch.answers, reason)
        expectations += check_guards(case, guard_events)
    else:
        expectations = _not_checked(case, call.schema, f"no output: {error_type}")
    expectations, not_applicable = _set_aside(
        expectations, getattr(provider, "constrains_schema", False) is True
    )
    expectations += check_prompts(case, watch.prompts)
    met = all(e.met for e in expectations)

    if output is not None or "cited" in last or error_type in ("CitationError", "GuardError"):
        schema_valid: bool | None = True
    elif error_type == "ModelOutputError":
        schema_valid = False
    else:
        schema_valid = None
    citations_valid = not last["rejected_citations"] if "rejected_citations" in last else None
    result = CaseResult(
        id=case.id,
        task=case.task,
        kind=case.kind,
        description=case.description,
        outcome="ok" if output is not None else "failed",
        error_type=error_type,
        error=hide_paths(str(error), provider)[:ERROR_CAP] if error else None,
        caught=caught,
        schema_valid=schema_valid,
        citations_valid=citations_valid,
        guard_status=_guard_status(guard_events),
        guards=[
            GuardOutcome(
                guard=g["guard"],
                passed=g["passed"],
                blocking=g["blocking"],
                findings=len(g["findings"]),
            )
            for g in guard_events
        ],
        expectations=expectations,
        not_applicable=not_applicable,
        expectations_met=met,
        passed=(output is not None or caught) and met,
        attempts=len(llm_events),
        repair_attempts_used=max(0, len(llm_events) - 1),
        latency_ms=sum(int(e.get("ms") or 0) for e in llm_events),
        wall_ms=wall_ms,
        input_tokens=sum(int(e.get("input_tokens") or 0) for e in llm_events),
        output_tokens=sum(int(e.get("output_tokens") or 0) for e in llm_events),
        unmetered_calls=sum(_unmetered(e) for e in llm_events) + watch.timeouts,
        models=sorted({model_name(str(e["model"])) for e in llm_events if e.get("model")}),
    )
    return result, events


# ---------------- the suite ----------------


def git_state() -> tuple[str | None, bool | None]:
    """The checked-out commit and whether the tree has uncommitted changes, or (None, None)."""
    root = REPO_ROOT
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=True
        ).stdout.strip()
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=root, capture_output=True, text=True, check=True
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None, None
    return commit or None, bool(status.strip())


NOT_A_URL = "(not a full URL, not shown)"


def redact_url(url: str | None) -> str | None:
    """Only `scheme://host[:port]` of `url`: never credentials, a path (which may carry a token
    or `;` parameters), a query string or a fragment, so a gateway configured as
    `https://user:token@host/v1;key=...?api_key=...` never reaches a scorecard. A URL without a
    scheme and host (`user:token@host/v1`) is not shown at all."""
    if not url:
        return url
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises ValueError for a malformed port
    except ValueError:
        return "(unreadable URL, not shown)"
    host = parts.netloc.rpartition("@")[2]
    if not parts.scheme or not host:
        return NOT_A_URL
    return urlunsplit((parts.scheme, host, "", "", ""))


def folder_label(folder: str | Path | None) -> str | None:
    """A local folder as a scorecard may show it: relative to the repository when it is inside
    it, else only its own name. Never an absolute path, which would carry a home folder and the
    OS user name into a scorecard that may be linked publicly."""
    if not folder:
        return None
    path = Path(folder).expanduser()
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        resolved = path.absolute()
    if resolved.is_relative_to(REPO_ROOT):
        return resolved.relative_to(REPO_ROOT).as_posix() or "."
    return resolved.name or "(a folder, not shown)"


REPLAY_PREFIX = "replay:"


def model_name(model: str) -> str:
    """A model name as a scorecard may show it. A local server (vLLM by default) names a model
    by the path it was loaded from, which would carry a home folder and the OS user name into a
    scorecard that may be linked publicly: an absolute or `~` path shows only its last part. A
    hub id such as `org/model` is kept as it is. A replayed name keeps its `replay:` prefix."""
    if model.startswith(REPLAY_PREFIX):
        return REPLAY_PREFIX + public_model_name(model.removeprefix(REPLAY_PREFIX))
    return public_model_name(model)


def hide_paths(text: str, provider: LLMProvider) -> str:
    """`text` (an error message for the scorecard) with the provider's cassette folder written
    as `folder_label` shows it and the home folder as `~`, so a missing-cassette error never
    copies an absolute path into the scorecard."""
    folder = getattr(provider, "directory", None)
    if folder is not None:
        label = folder_label(folder) or ""
        path = Path(folder).expanduser()
        spellings = {str(folder), str(path), str(path.absolute())}
        with contextlib.suppress(OSError, RuntimeError):
            spellings.add(str(path.resolve()))
        for spelling in sorted(spellings, key=len, reverse=True):
            if Path(spelling).is_absolute() or spelling.startswith("~"):
                text = text.replace(spelling, label)
    home = str(Path.home())
    if len(home) > 1:
        text = text.replace(home, "~")
    return text


def settings_stamp(s: Settings) -> dict[str, str | int | float | None]:
    """The settings that shape an eval run: never a key, only scheme, host and port of the base
    URL, the model as `model_name` shows it and the cassette folders only as `folder_label`
    shows them (no absolute path)."""
    return {
        "llm_provider": s.llm_provider,
        "llm_model": model_name(s.llm_model)
        if s.llm_provider in ("anthropic", "openai_compatible")
        else None,
        "llm_base_url": redact_url(s.llm_base_url)
        if s.llm_provider == "openai_compatible"
        else None,
        "llm_structured_method": s.llm_structured_method,
        "llm_repair_attempts": s.llm_repair_attempts,
        "llm_max_tokens": s.llm_max_tokens,
        "llm_max_tokens_field": s.llm_max_tokens_field
        if s.llm_provider == "openai_compatible"
        else None,
        "llm_timeout_seconds": s.llm_timeout_seconds,
        "llm_max_retries": s.llm_max_retries,
        "llm_cassette_dir": folder_label(s.llm_cassette_dir)
        if s.llm_provider == "replay"
        else None,
        "llm_record_cassettes": folder_label(s.llm_record_cassettes),
    }


def model_label(provider: LLMProvider, s: Settings, results: list[CaseResult]) -> str:
    """The model(s) the answers came from, as the traces report them."""
    seen = sorted({m for r in results for m in r.models})
    if seen:
        return ", ".join(seen)
    if s.llm_provider in ("anthropic", "openai_compatible"):
        return model_name(s.llm_model)
    return provider.name


async def run_suite(
    cases: list[Case], provider: LLMProvider, settings: Settings
) -> tuple[Scorecard, dict[str, list[dict[str, Any]]]]:
    """Run every case in order. Returns the scorecard and each case's trace events by case id
    (prompts and answers included: for the traces folder, never for stdout)."""
    results: list[CaseResult] = []
    traces: dict[str, list[dict[str, Any]]] = {}
    for case in cases:
        result, traces[case.id] = await run_case(case, provider)
        results.append(result)
    commit, dirty = git_state()
    mock = provider.name == "mock"
    card = Scorecard(
        format=FORMAT,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
        provider=provider.name,
        model=model_label(provider, settings, results),
        mock=mock,
        notice=MOCK_NOTICE if mock else None,
        case_set_version=CASE_SET_VERSION,
        git_commit=commit,
        git_dirty=dirty,
        settings=settings_stamp(settings),
        prompts=[
            PromptStamp(id=p.id, version=p.version, hash=p.hash)
            for _, p in sorted(prompts.registry().items())
        ],
        totals=Totals(
            cases=len(results),
            passed=sum(r.passed for r in results),
            failed=sum(not r.passed for r in results),
            caught=sum(r.caught and r.passed for r in results),
            calls=sum(r.attempts for r in results),
            input_tokens=sum(r.input_tokens for r in results),
            output_tokens=sum(r.output_tokens for r in results),
            unmetered_calls=sum(r.unmetered_calls for r in results),
            latency_ms=sum(r.latency_ms for r in results),
        ),
        cases=results,
    )
    return card, traces
