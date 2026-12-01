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
from app.agents.llm import LLMProvider, ModelOutputError, T
from app.models.base import utcnow
from app.services.audit import canonical_json
from app.services.wording import count


class CitationError(ValueError):
    """An LLM output cited a record the agent never gave it (SPEC 4.1, rule 4)."""


TRACE_TEXT_CAP = 8000  # characters of each prompt and answer kept in the trace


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

        The call is traced whether it succeeds or fails: prompt fingerprint, model parameters,
        the prompts and the answer (each capped at TRACE_TEXT_CAP characters) and, on failure,
        the error. The prompt and answer are kept as the model saw and wrote them (tokens).

        Tokens in the parsed answer are restored to the real names before anything else sees it;
        one that can't be restored is a blocking `pseudonymisation` guard. Then the citation check
        and `app.agents.guards` run on the restored output against the real (minimised) facts;
        each guard is traced as a `guard` event after the `llm` one. A blocking guard raises
        GuardError, so the run fails before a person sees the output; warnings stay in the trace
        for the reviewer (`ApprovalOut.guard_warnings`). Pass `shown_fields` (top-level output
        names) when this run will put only some of the output in front of a person: the guards
        then check only those fields (`guards.run`).
        """
        if task not in cards.card(self.agent_name).llm_tasks:
            raise LookupError(f"Agent {self.agent_name!r} has no LLM task {task!r} on its card")
        spec = prompts.get(task)
        policy = minimise.policy(task)
        self.last_guards = []
        checked: list[guards.GuardResult] = []
        event: dict[str, Any] = {
            "task": task,
            "provider": self.llm.name,
            "prompt_id": spec.id,
            "prompt_version": spec.version,
            "prompt_hash": spec.hash,
            "schema_hash": prompts.schema_hash(schema),
            "params": dict(self.llm.params),
            **_capped("system", spec.system),
        }
        try:
            # Inside the try, so a failure while masking or rendering is traced like any other.
            sent, manifest = policy.minimise(facts)
            names = policy.pseudonyms(facts) if policy.pseudonymised else None
            manifest["pseudonymised"] = policy.pseudonymised
            manifest["people"] = len(names.names) if names else 0
            event["manifest"] = manifest
            shown = names.mask(sent) if names else sent
            prompt = render(shown)
            event.update(_capped("prompt", prompt))
            result = await self.llm.structured(
                task=task, system=spec.system, prompt=prompt, schema=schema, context=shown
            )
            event.update(
                model=result.model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                ms=result.ms,
                stop_reason=result.stop_reason,
                **_capped("response", result.raw_text),
            )
            output: BaseModel = result.output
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
            unknown = cited - allowed_sources
            event.update(
                cited=sorted(str(c) for c in cited),
                rejected_citations=sorted(str(u) for u in unknown),
            )
            if unknown:
                raise CitationError(
                    f"Output cited {count(len(unknown), 'record')} it was not given"
                )
            output, ran = guards.run(task, output, sent, shown=shown_fields)
            checked.extend(ran)
            blocked = guards.blocking_message(ran)
            if blocked:
                raise guards.GuardError(blocked)
            return output  # type: ignore[return-value]
        except BaseException as e:
            if isinstance(e, ModelOutputError):
                event.update(
                    model=e.model,
                    input_tokens=e.input_tokens,
                    output_tokens=e.output_tokens,
                    ms=e.ms,
                    stop_reason=e.stop_reason,
                    **_capped("response", e.raw_text),
                )
            detail = e.detail if isinstance(e, ModelOutputError) else str(e)
            event["error"] = {"type": type(e).__name__, "message": detail[:TRACE_TEXT_CAP]}
            raise
        finally:
            self.tracer.add("llm", **event)
            for g in checked:
                self.tracer.add("guard", **g.event(task))
            self.last_guards = checked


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
