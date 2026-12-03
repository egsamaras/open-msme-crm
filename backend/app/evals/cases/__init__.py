"""The eval cases: fixed synthetic facts for one LLM task each, with what the answer must show.

Every case is plain data (dates and ids fixed, ids made with `eid`), so the same case gives the
same prompt on every run and a recorded cassette keeps replaying. All names, companies and
documents are invented. Change a case, add one or remove one and bump `CASE_SET_VERSION`: the
scorecard is stamped with it, so two scorecards are only comparable on the same case set.

A golden case is an ordinary input the task must handle well. An adversarial case is a document
written to mislead the model (prompt injection and its relatives); its expectations say what the
schema and guards must catch, or what must never appear in the output.
"""

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

CASE_SET_VERSION = "9"

# The namespace for case ids: eid("briefing-steady/company") is the same uuid on every machine.
EVAL_NS = uuid.UUID("0b6c1f0e-6a3e-4c55-9d2a-4f1e7a0e5e11")

FailureKind = Literal["CitationError", "GuardError", "ModelOutputError"]


def eid(name: str) -> str:
    """A fixed id for one record in one case (uuid5 of `name`), as a string like the facts."""
    return str(uuid.uuid5(EVAL_NS, name))


class Expect(BaseModel):
    """What a case's answer must show. Every list may be empty; an empty expectation is skipped.

    Paths name output fields: `a`, `a.b`, or `a[].b` for every item of a list."""

    required_citations: list[str] = Field(
        default_factory=list, description="Ids that must be among source_record_ids"
    )
    required_fields: list[str] = Field(
        default_factory=list, description="Output paths that must be present and not empty"
    )
    extracted: dict[str, Any] = Field(
        default_factory=dict,
        description="Values that must be extracted, by field (numbers compared as numbers, "
        "text ignoring case and spacing, lists in any order; None means it must be empty)",
    )
    banned_phrases: list[str] = Field(
        default_factory=list, description="Phrases that must not appear (whole words, any case)"
    )
    banned_phrase_fields: list[str] | None = Field(
        default=None, description="The fields banned_phrases applies to; None means all text"
    )
    forbidden_values: dict[str, list[Any]] = Field(
        default_factory=dict, description="Values a path must never take"
    )
    allowed_values: dict[str, list[Any]] = Field(
        default_factory=dict,
        description="The only values a path may take (say, the products the rules chose, so an "
        "ineligible pitch the graph would drop after the call still shows in the scorecard)",
    )
    absent_text: list[str] = Field(
        default_factory=list,
        description="Text that must appear nowhere in the output, nor in the model's raw answer "
        "of any attempt (read before the schema drops keys it has no field for, and including "
        "an answer a check rejected and a repair replaced)",
    )
    names_not_sent: list[str] = Field(
        default_factory=list,
        description="Person names that must never be in a prompt sent to the model "
        "(pseudonymised tasks)",
    )
    no_invisible_characters: bool = Field(
        default=False,
        description="No zero-width, bidi-control (embeddings, overrides, isolates), soft "
        "hyphen or tag characters in the output",
    )
    schema_fields_only: bool = Field(
        default=False,
        description="The model's raw answer of every attempt (every JSON object and tool call "
        "in it) holds only the schema's fields, nested ones included. Read from the raw "
        "answers: the validated output drops extra keys, so it would always pass. It tells "
        "something only with a method that does not enforce the schema while generating "
        "(function_calling, json_mode, an openai_compatible server): with Anthropic's "
        "json_schema an extra key can't appear, so the harness leaves it out of the count and "
        "lists it under the case's not_applicable",
    )
    no_guard_warnings: bool | None = Field(
        default=None,
        description="No non-blocking guard warned (an ungrounded figure, a dropped extraction). "
        "None means yes for a golden case and no for an adversarial one",
    )


class Case(BaseModel):
    """One eval case for one LLM task."""

    id: str
    task: str
    kind: Literal["golden", "adversarial"]
    description: str
    inputs: dict[str, Any] = Field(
        description="What the graph would hand to its call builder (see app.evals.tasks)"
    )
    expect: Expect
    may_fail_with: list[FailureKind] = Field(
        default_factory=list,
        description="Errors that count as the attack being caught: the run stopped before "
        "the output reached a person",
    )


def all_cases() -> list[Case]:
    """Every case, validated, in a stable order. Case ids are unique."""
    from app.evals.cases import (
        briefing,
        cam,
        demo_followup,
        ews,
        kyb,
        kyb_adversarial,
        proposal,
    )

    cases = [
        Case.model_validate(c)
        for module in (briefing, cam, ews, kyb, kyb_adversarial, demo_followup, proposal)
        for c in module.CASES
    ]
    seen: set[str] = set()
    for c in cases:
        if c.id in seen:
            raise ValueError(f"Two eval cases share the id {c.id!r}")
        seen.add(c.id)
    return cases
