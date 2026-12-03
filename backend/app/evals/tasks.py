"""From a case's inputs to the exact LLM call its graph makes.

Each builder takes what the graph node would have in state and returns the graph module's own
`LLMCall` (render function, schema, facts, allowed sources, shown fields), so an eval runs the
same call a live run does. The deterministic steps a node runs first (the briefing's metrics, the
memo's ratios and benchmark) come from the graph's own pure functions too.
"""

from collections.abc import Callable
from typing import Any

from pydantic import BaseModel

import app.agents.graphs  # noqa: F401  (registers every agent card)
from app.agents.context import LLMCall
from app.agents.graphs import briefing, cam, demo_followup, ews, kyb, proposal

CallBuilder = Callable[[dict[str, Any]], LLMCall[Any]]


def _briefing(inputs: dict[str, Any]) -> LLMCall[briefing.Briefing]:
    facts = inputs["facts"]
    return briefing.synthesis_call(facts, briefing.compute_metrics(facts))


def _cam(inputs: dict[str, Any]) -> LLMCall[cam.CamDraft]:
    facts = inputs["facts"]
    benchmark = cam.benchmark_facts(facts["company"]["industry"])
    return cam.sections_call(facts, cam.compute_ratios(facts), benchmark)


def _root_cause(inputs: dict[str, Any]) -> LLMCall[ews.RootCause]:
    return ews.root_cause_call(inputs["context"])


def _draft(inputs: dict[str, Any]) -> LLMCall[ews.OutreachDraft]:
    return ews.draft_call(inputs["context"], inputs["analysis"])


def _kyb(inputs: dict[str, Any]) -> LLMCall[kyb.Extraction]:
    return kyb.extraction_call(inputs["document"])


def _demo(inputs: dict[str, Any]) -> LLMCall[demo_followup.FollowUpDraft]:
    return demo_followup.draft_call(inputs["facts"])


def _proposal(inputs: dict[str, Any]) -> LLMCall[proposal.ProposalRationale]:
    return proposal.rationale_call(inputs["evidence"])


# Every LLM task the agents run, with its builder and the agent whose card lists it.
BUILDERS: dict[str, tuple[str, CallBuilder]] = {
    briefing.TASK: (briefing.AGENT, _briefing),
    cam.TASK: (cam.AGENT, _cam),
    f"{ews.REVIEW}.root_cause": (ews.REVIEW, _root_cause),
    f"{ews.REVIEW}.draft": (ews.REVIEW, _draft),
    kyb.TASK: (kyb.AGENT, _kyb),
    demo_followup.TASK: (demo_followup.AGENT, _demo),
    proposal.TASK: (proposal.AGENT, _proposal),
}


def build(task: str, inputs: dict[str, Any]) -> tuple[str, LLMCall[BaseModel]]:
    """The agent name and the LLM call for one case."""
    try:
        agent, builder = BUILDERS[task]
    except KeyError:
        raise LookupError(f"The eval harness has no builder for task {task!r}") from None
    return agent, builder(inputs)
