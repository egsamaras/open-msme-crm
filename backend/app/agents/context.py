"""Per-run context and tracing.

The runner sets an `AgentContext` in a context variable around each graph execution, so nodes can
reach the run's ids, the LLM and the tracer without putting them in graph state (state is
checkpointed and must stay plain JSON).
"""

import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel

from app.agents import cards, guards, minimise, prompts
from app.agents.llm import CONTEXT_FULL, DECLINED, TRUNCATED, LLMProvider, ModelOutputError, T
from app.core.config import get_settings
from app.models.base import utcnow
from app.services.audit import canonical_json
from app.services.wording import count


class CitationError(ValueError):
    """An LLM output cited a record the agent never gave it (SPEC 4.1, rule 4)."""

    def __init__(self, message: str, rejected: list[str] | None = None) -> None:
        super().__init__(message)
        self.rejected = rejected or []  # the ids it was not given, sorted


TRACE_TEXT_CAP = 8000  # characters of each prompt and answer kept in the trace
# Rejected citation ids listed in a repair note and kept in the trace (the counts are kept in
# full): a model, or a document that talks it into it, can cite hundreds of made-up ids.
REJECTED_CAP = 20


REPAIRABLE = (ModelOutputError, CitationError)  # what a repair call may fix; nothing else


def repair_note(error: BaseException) -> str:
    """The note appended to the user prompt for a repair call: what was wrong with the last
    answer, and to answer again from the records given.

    The note sits outside the `<document>` fence, where the model reads it as the
    application speaking, so it never quotes the model's answer (which may echo an
    instruction hidden in an uploaded document): only the rejected ids (canonical UUIDs) or
    the schema check's field locations and messages (`ModelOutputError.problems`, built by
    `llm.schema_problems` without input values). `generate` masks the note again anyway."""
    if isinstance(error, CitationError):
        shown = error.rejected[:REJECTED_CAP]
        more = len(error.rejected) - len(shown)
        problem = "it cited ids that are not among the records given: " + ", ".join(shown)
        if more:
            problem += f", and {more} more"
    else:
        problems = error.problems if isinstance(error, ModelOutputError) else ()
        if problems:
            problem = "it did not match the required format. The schema check reported:\n" + (
                "\n".join(f"- {p}" for p in problems)
            )
        else:
            problem = "it was not valid JSON for the required format."
    return (
        f"Your previous answer could not be used because {problem}\n"
        "Answer again in full, in the same format, using only the records given above and "
        "citing only their ids."
    )


def _put_tokens(event: dict[str, Any], input_tokens: int | None, output_tokens: int | None) -> None:
    """Only counts the provider reported go into the `llm` event: an unknown count is left out,
    never written as 0, so governance treats the call as unmetered (on success and failure)."""
    if input_tokens is not None:
        event["input_tokens"] = input_tokens
    if output_tokens is not None:
        event["output_tokens"] = output_tokens


def _final(error: ModelOutputError, message: str) -> ModelOutputError:
    """`error` with a new message, for an answer that fails the run at once."""
    return ModelOutputError(
        message,
        detail=message,
        model=error.model,
        raw_text=error.raw_text,
        stop_reason=error.stop_reason,
        input_tokens=error.input_tokens,
        output_tokens=error.output_tokens,
        ms=error.ms,
        problems=error.problems,
    )


def _cut_off(
    error: ModelOutputError, max_tokens: int, prompt_id: str, from_prompt: bool
) -> ModelOutputError:
    """The error for an answer that was cut off: a repair with the same limit and a longer
    prompt would be cut off again, so the run fails at once, naming the one limit that applied:
    the model's context window (`llm.CONTEXT_FULL`), or the token limit (`from_prompt`: the
    prompt's front matter set it, and LLM_MAX_TOKENS has no say)."""
    if error.stop_reason in CONTEXT_FULL:
        return _final(
            error,
            f"The model's answer was cut off because the prompt and the answer filled the "
            f"model's context window (stop reason {error.stop_reason}) before it was complete. "
            f"Raising the token limit will not help: give prompt {prompt_id} fewer records, or "
            "use a model with a larger context window, and run it again.",
        )
    if from_prompt:
        fix = (
            f"Raise max_tokens in the front matter of prompt {prompt_id} (it sets this task's "
            "limit; LLM_MAX_TOKENS does not apply to it)"
        )
    else:
        fix = "Raise LLM_MAX_TOKENS"
    return _final(
        error,
        f"The model's answer was cut off at the {max_tokens}-token limit (stop reason "
        f"{error.stop_reason}) before it was complete. {fix}, and run it again.",
    )


def _declined(error: ModelOutputError) -> ModelOutputError:
    """The error for an answer the model refused or the provider filtered: the same prompts
    would most likely be refused or filtered again, so the run fails at once, saying which."""
    if error.stop_reason == "refusal":
        what = "The model declined to answer (stop reason refusal)"
    else:
        what = f"The provider withheld the model's answer (stop reason {error.stop_reason})"
    return _final(
        error,
        f"{what}, so there was no answer to check. It was not asked again: the same prompts "
        "would most likely get the same result. Look at the records in the prompt (an uploaded "
        "document's text among them) before running it again.",
    )


def _capped(name: str, text: str) -> dict[str, Any]:
    """`name` (at most TRACE_TEXT_CAP characters) and `name_chars`, the full length."""
    return {name: text[:TRACE_TEXT_CAP], f"{name}_chars": len(text)}


def _jsonable(value: Any) -> Any:
    import json

    return json.loads(canonical_json(value))


@dataclass
class Tracer:
    events: list[dict[str, Any]] = field(default_factory=list)

    def add(self, event: str, **data: Any) -> None:
        self.events.append({"type": event, "at": utcnow().isoformat(), **_jsonable(data)})

    def drain(self) -> list[dict[str, Any]]:
        out, self.events = self.events, []
        return out


@dataclass
class AgentContext:
    run_id: uuid.UUID
    thread_id: str
    agent_name: str
    user_id: uuid.UUID | None
    llm: LLMProvider
    tracer: Tracer
    started_at: datetime = field(default_factory=utcnow)
    # The guards run on the latest `generate` call (KYB reads which fields they dropped).
    last_guards: list[guards.GuardResult] = field(default_factory=list)

    def tool(self, name: str, inputs: dict[str, Any], output: Any) -> None:
        """Record a deterministic tool call (data fetch, calculation) in the trace."""
        self.tracer.add("tool", name=name, input=inputs, output=output)

    async def generate(
        self,
        *,
        task: str,
        render: Callable[[dict[str, Any]], str],
        schema: type[T],
        facts: dict[str, Any],
        allowed_sources: set[uuid.UUID],
        shown_fields: tuple[str, ...] | None = None,
    ) -> T:
        """Structured LLM call with citation checking. Never use the LLM for arithmetic.

        The task must be on the running agent's card (`app.agents.cards`). The system prompt is
        the task's entry in `app.agents.prompts`. `facts` first go through
        the task's data policy (`app.agents.minimise`): cut to its allowlist, then, for a
        pseudonymised task, person names replaced by tokens. `render` turns what is left into the
        user prompt, so the model (and the trace) see only that. The `llm` trace event records
        the manifest (field paths sent, how many withheld; never values).

        Every call is traced whether it succeeds or fails: prompt fingerprint, model parameters
        (with the task's effective `max_tokens`), the prompts and the answer (each capped at
        TRACE_TEXT_CAP characters) and, on failure, the error. The prompt and answer are kept as
        the model saw and wrote them (tokens).

        Tokens in the parsed answer are restored to the real names before anything else sees it;
        one that can't be restored is a blocking `pseudonymisation` guard. Then the citation check
        and `app.agents.guards` run on the restored output against the real (minimised) facts;
        each guard is traced as a `guard` event after the `llm` one. A blocking guard raises
        GuardError, so the run fails before a person sees the output; warnings stay in the trace
        for the reviewer (`ApprovalOut.guard_warnings`). Pass `shown_fields` (top-level output
        names) when this run will put only some of the output in front of a person: the guards
        then check only those fields (`guards.run`).

        Repair: an answer that fails the schema (`ModelOutputError`) or cites records it was not
        given (`CitationError`) is asked for again, up to `LLM_REPAIR_ATTEMPTS` more times, with
        the same system prompt and the same masked user prompt plus `repair_note`. Nothing else
        is repaired (a blocking guard, a provider error, an answer cut off at its token limit or
        by the context window: that one fails at once, saying which limit applied; an answer the
        model refused or the provider filtered fails at once too, saying so). Each attempt is its
        own `llm` event (`attempt`, `attempts_allowed`, `outcome`: `ok`, `repaired` when a retry
        follows, or `failed`); guard events are written only for the attempt whose answer
        counted. A bad last attempt fails the run with its own error: rejected citations are
        never dropped.
        """
        if task not in cards.card(self.agent_name).llm_tasks:
            raise LookupError(f"Agent {self.agent_name!r} has no LLM task {task!r} on its card")
        spec = prompts.get(task)
        policy = minimise.policy(task)
        settings = get_settings()
        allowed = 1 + settings.llm_repair_attempts
        max_tokens = spec.max_tokens or settings.llm_max_tokens
        params = dict(self.llm.params)
        if "max_tokens" in params:  # the provider applies the per-call limit
            params["max_tokens"] = max_tokens
        self.last_guards = []
        base: dict[str, Any] = {
            "task": task,
            "provider": self.llm.name,
            "prompt_id": spec.id,
            "prompt_version": spec.version,
            "prompt_hash": spec.hash,
            "schema_hash": prompts.schema_hash(schema),
            "params": params,
            "attempts_allowed": allowed,
            **_capped("system", spec.system),
        }
        # The system prompt is traced as the prompt file has it (it matches `prompt_hash`). A
        # provider that adds to it (`json_mode` appends the schema) says what it sent, and the
        # addition is traced beside it, so the trace still shows what the model received.
        system_for = getattr(self.llm, "system_for", None)
        if callable(system_for):
            sent = str(system_for(spec.system, schema))
            if sent.startswith(spec.system) and sent != spec.system:
                base.update(_capped("system_suffix", sent.removeprefix(spec.system)))
            elif sent != spec.system:  # rewritten, not added to: trace all of it
                base.update(_capped("system_sent", sent))
        prepared: _Prepared | None = None
        note = ""
        for attempt in range(1, allowed + 1):
            event: dict[str, Any] = {**base, "attempt": attempt}
            checked: list[guards.GuardResult] = []
            retry = False
            try:
                if prepared is None:
                    # Inside the try, so a failure while masking or rendering is traced too.
                    prepared = _prepare(policy, facts, render, event)
                event["manifest"] = prepared.manifest
                prompt = f"{prepared.prompt}\n\n{note}" if note else prepared.prompt
                event.update(_capped("prompt", prompt))
                result = await self.llm.structured(
                    task=task,
                    system=spec.system,
                    prompt=prompt,
                    schema=schema,
                    context=prepared.shown,
                    max_tokens=max_tokens,
                    attempt=attempt,
                )
                event.update(
                    model=result.model,
                    ms=result.ms,
                    stop_reason=result.stop_reason,
                    **_capped("response", result.raw_text),
                )
                _put_tokens(event, result.input_tokens, result.output_tokens)
                output = self._check(
                    task, result.output, prepared, allowed_sources, shown_fields, event, checked
                )
                event["outcome"] = "ok"
                return output  # type: ignore[return-value]
            except BaseException as e:
                if isinstance(e, ModelOutputError):
                    event.update(
                        model=e.model,
                        ms=e.ms,
                        stop_reason=e.stop_reason,
                        **_capped("response", e.raw_text),
                    )
                    _put_tokens(event, e.input_tokens, e.output_tokens)
                cut = None  # an answer that fails at once, with no repair
                if isinstance(e, ModelOutputError) and e.stop_reason in TRUNCATED:
                    cut = _cut_off(e, max_tokens, spec.id, spec.max_tokens is not None)
                elif isinstance(e, ModelOutputError) and e.stop_reason in DECLINED:
                    cut = _declined(e)
                failure: BaseException = cut or e
                detail = failure.detail if isinstance(failure, ModelOutputError) else str(failure)
                event["error"] = {
                    "type": type(failure).__name__,
                    "message": detail[:TRACE_TEXT_CAP],
                }
                retry = (
                    cut is None
                    and prepared is not None
                    and attempt < allowed
                    and isinstance(e, REPAIRABLE)
                )
                event["outcome"] = "repaired" if retry else "failed"
                if cut is not None:
                    raise cut from e
                if not retry:
                    raise
                assert prepared is not None
                note = repair_note(e)
                if prepared.names is not None:  # never a real name in the prompt, even here
                    note = prepared.names.mask(note)
            finally:
                self.tracer.add("llm", **event)
                if not retry:  # only the attempt whose answer counted has guard events
                    for g in checked:
                        self.tracer.add("guard", **g.event(task))
                    self.last_guards = checked
        raise AssertionError("unreachable: the last attempt returns or raises")  # pragma: no cover

    @staticmethod
    def _check(
        task: str,
        answer: BaseModel,
        prepared: "_Prepared",
        allowed_sources: set[uuid.UUID],
        shown_fields: tuple[str, ...] | None,
        event: dict[str, Any],
        checked: list[guards.GuardResult],
    ) -> BaseModel:
        """Restore names, check citations and run the guards on one answer; raises on a finding
        that blocks. Fills `event` (citations) and `checked` (guard results) as it goes."""
        output = answer
        names = prepared.names
        if names is not None:
            restored, pseudo = names.restore(output.model_dump(mode="json"))
            checked.append(pseudo)
            # Real names can be longer than their tokens: a field the model kept within its
            # limit may now break it, which is a finding, not a bare ValidationError.
            valid = names.validate(type(output), restored, pseudo) if pseudo.passed else None
            if valid is None:
                raise guards.GuardError(minimise.blocking_message(pseudo))
            output = valid
        cited = {uuid.UUID(str(i)) for i in getattr(output, "source_record_ids", [])}
        unknown = sorted(str(u) for u in cited - allowed_sources)
        # `cited` keeps only the ids it was given (so no more than the facts held); the made-up
        # ones are capped at REJECTED_CAP, with full counts beside them.
        event.update(
            cited=sorted(str(c) for c in cited & allowed_sources),
            cited_count=len(cited),
            rejected_citations=unknown[:REJECTED_CAP],
            rejected_citations_count=len(unknown),
        )
        if unknown:
            raise CitationError(
                f"Output cited {count(len(unknown), 'record')} it was not given", rejected=unknown
            )
        output, ran = guards.run(task, output, prepared.sent, shown=shown_fields)
        checked.extend(ran)
        blocked = guards.blocking_message(ran)
        if blocked:
            raise guards.GuardError(blocked)
        return output


@dataclass(frozen=True)
class _Prepared:
    """One task's facts made ready for the model, once for all its attempts."""

    sent: dict[str, Any]  # minimised, with real names (what the guards check against)
    shown: dict[str, Any]  # minimised and masked (what the model and the mock see)
    prompt: str  # rendered from `shown`
    manifest: dict[str, Any]
    names: minimise.Pseudonyms | None


def _prepare(
    policy: minimise.DataPolicy,
    facts: dict[str, Any],
    render: Callable[[dict[str, Any]], str],
    event: dict[str, Any],
) -> _Prepared:
    """Minimise, mask and render once. The manifest goes into `event` as soon as it is known,
    so a failure while masking or rendering still shows how far it got."""
    sent, manifest = policy.minimise(facts)
    names = policy.pseudonyms(facts) if policy.pseudonymised else None
    manifest["pseudonymised"] = policy.pseudonymised
    manifest["people"] = len(names.names) if names else 0
    event["manifest"] = manifest
    shown = names.mask(sent) if names else sent
    return _Prepared(sent=sent, shown=shown, prompt=render(shown), manifest=manifest, names=names)


@dataclass(frozen=True)
class LLMCall[S: BaseModel]:
    """The arguments of one `AgentContext.generate` call, built by a graph module so the graph
    node and the eval harness (`app.evals`) make exactly the same call: same task, render
    function, schema, facts, allowed sources and shown fields."""

    task: str
    render: Callable[[dict[str, Any]], str]
    schema: type[S]
    facts: dict[str, Any]
    allowed_sources: set[uuid.UUID]
    shown_fields: tuple[str, ...] | None = None

    async def run(self, ctx: AgentContext) -> S:
        """Make the call through `ctx.generate`."""
        return await ctx.generate(
            task=self.task,
            render=self.render,
            schema=self.schema,
            facts=self.facts,
            allowed_sources=self.allowed_sources,
            shown_fields=self.shown_fields,
        )


_CTX: ContextVar[AgentContext] = ContextVar("agent_context")


def current() -> AgentContext:
    try:
        return _CTX.get()
    except LookupError as e:
        raise RuntimeError("Agent nodes must run inside app.agents.runtime") from e


def set_context(ctx: AgentContext) -> object:
    return _CTX.set(ctx)


def reset_context(token: object) -> None:
    _CTX.reset(token)  # type: ignore[arg-type]
