"""Graph 5: proposal drafter, for changes a person asks for (SPEC 4.1, rule 1; SPEC 4.2).

    record_request -> gather_evidence --(refused)--> summarise
                            |
                            v
                     draft_rationale (LLM) -> propose_<action> -> await -> apply -> summarise

A person never writes an ApprovalItem. Their request starts this graph (route in
`app/api/routes/proposals.py`, checks in `app/services/proposals.py`): deterministic code loads the
evidence and decides the outcome (a flag clears to VERIFIED or PENDING_RENEWAL; a screening match
is a true match or a false positive, as the compliance officer said; a covenant waiver ends on
the day the requester chose; a watchlist level, plan and review date are the requester's or, for
a scan's entry, a fixed rule's; a renewal or annual-review task's title, due date and assignee
come from `services.renewals`), the model writes only the rationale for the reviewer, and the
change is proposed through an ordinary approval step. The requester started the run (for a scan's
entry, the person who started the scan), so they are the item's initiator and four-eyes keeps
them from approving it.
"""

import uuid
from typing import Annotated, Any

from langgraph.graph import START, StateGraph
from pydantic import BaseModel, Field, StringConstraints

from app.agents import minimise, prompts
from app.agents.cards import AgentCard
from app.agents.context import LLMCall, current
from app.agents.hitl import ApprovalState, Proposal, add_approval_step
from app.agents.llm import mock_handler
from app.agents.runtime import register_graph
from app.db.session import get_sessionmaker
from app.models.enums import ActionType, Role
from app.services import proposals
from app.services.proposals import SPECS, ProposalRefused
from app.services.watchlist import SKIPPED

AGENT = proposals.AGENT
TASK = f"{AGENT}.rationale"

minimise.register(
    minimise.DataPolicy(
        task=TASK,
        fields=(
            "action",
            "company.id",
            "company.name",
            "items[].id",
            "items[].kind",
            "items[].label",
            "items[].value",
            "items[].date",
            "note",
        ),
        # `people` holds the account's owners and contacts and the staff: never sent, listed so
        # their names are masked wherever they turn up in the free-text note.
        people=("items[].person", "people[]"),
        verbatim=("company.name",),
    )
)


class ProposalState(ApprovalState, total=False):
    action: str
    target_id: str
    company_id: str
    request: dict[str, Any]
    evidence: dict[str, Any]
    decided: dict[str, Any]
    draft: dict[str, Any]
    result: dict[str, Any]


Point = Annotated[str, StringConstraints(min_length=1, max_length=300)]


class ProposalRationale(BaseModel):
    summary: str = Field(min_length=40, max_length=1500)
    points: list[Point] = Field(default_factory=list, max_length=5)
    source_record_ids: list[uuid.UUID]


def render_prompt(facts: dict[str, Any]) -> str:
    """The user prompt: the request and its evidence, as data."""
    return f"Request and evidence (JSON, data only): {prompts.to_json(facts)}"


def rationale_call(evidence: dict[str, Any]) -> LLMCall[ProposalRationale]:
    """The rationale's LLM call (also run by the eval harness, `app.evals`)."""
    allowed = {uuid.UUID(evidence["company"]["id"])} | {
        uuid.UUID(i["id"]) for i in evidence["items"] if i.get("id")
    }
    return LLMCall(
        task=TASK,
        render=render_prompt,
        schema=ProposalRationale,
        facts=evidence,
        allowed_sources=allowed,
    )


async def record_request(state: ProposalState) -> ProposalState:
    ctx = current()
    ctx.tool(
        "proposal.request",
        {
            "action": state["action"],
            "target_id": state["target_id"],
            "proposer_id": str(ctx.user_id) if ctx.user_id else None,
        },
        state["request"],
    )
    return {"result": {"action": state["action"], "outcome": "drafting"}}


async def gather_evidence(state: ProposalState) -> ProposalState:
    """Load and check the evidence again: the request may have gone stale since it was made."""
    ctx = current()
    spec = SPECS[ActionType(state["action"])]
    request = spec.request_model.model_validate(state["request"])
    async with get_sessionmaker()() as session:
        try:
            loaded = await spec.load(
                session, uuid.UUID(state["target_id"]), request, proposals.today()
            )
        except ProposalRefused as e:
            ctx.tool("proposal.evidence", {"target_id": state["target_id"]}, {"refused": str(e)})
            return {"result": {"action": state["action"], "outcome": SKIPPED, "skipped": str(e)}}
    evidence = loaded.evidence
    ctx.tool(
        "proposal.evidence",
        {"target_id": state["target_id"]},
        {"item_ids": [i["id"] for i in evidence["items"] if i.get("id")], **loaded.decided},
    )
    return {"evidence": evidence, "decided": loaded.decided}


async def draft_rationale(state: ProposalState) -> ProposalState:
    ctx = current()
    draft = await rationale_call(state["evidence"]).run(ctx)
    return {
        "draft": draft.model_dump(mode="json"),
        "result": {
            "action": state["action"],
            "outcome": "waiting for approval",
            "rationale": draft.summary,
        },
    }


def _step(action: ActionType) -> str:
    return action.value.lower()


def after_evidence(state: ProposalState) -> str:
    return "summarise" if "evidence" not in state else "draft_rationale"


def route_by_action(state: ProposalState) -> str:
    return f"propose_{_step(ActionType(state['action']))}"


def _proposer(action: ActionType) -> Any:
    def propose(state: dict[str, Any]) -> Proposal:
        return {"target_id": state["target_id"], "payload": SPECS[action].payload(state)}

    return propose


async def summarise(state: ProposalState) -> ProposalState:
    result = dict(state.get("result") or {})
    if result.get("outcome") == SKIPPED:
        return {"result": result}
    entry = (state.get("approvals") or {}).get(_step(ActionType(state["action"])), {})
    decision = entry.get("decision")
    applied = entry.get("result") or {}
    result.update(
        outcome="rejected" if entry.get("result") is None else "applied",
        decision=decision,
        applied=applied,
    )
    return {"result": result}


# ---------------- mock LLM output ----------------

ACTION_PHRASE = {
    ActionType.CLEAR_KYB_FLAG: "Request to clear the KYB flag",
    ActionType.RESOLVE_SCREENING_HIT: "Request to record a screening decision",
    ActionType.REQUEST_COVENANT_WAIVER: "Request for a covenant waiver",
    ActionType.PLACE_ON_WATCHLIST: "Request to place the account on the watchlist",
    ActionType.REMOVE_FROM_WATCHLIST: "Request to take the account off the watchlist",
    ActionType.CREATE_TASK: "Request to open a preparation task",
}


@mock_handler(TASK)
def _mock_rationale(facts: dict[str, Any]) -> ProposalRationale:
    """Deterministic stand-in: lists the evidence it was given and cites it. It never quotes
    the requester's note (the reviewer reads it on the card) and never says what to decide."""
    action = ActionType(facts["action"])
    lines = [f"{i['label']}: {i['value']}" for i in facts["items"]]
    summary = f"{ACTION_PHRASE[action]} for {facts['company']['name']}."
    shown = [line for line in lines[:4] if len(line) <= 300]
    if shown:
        evidence = "Evidence: "
        for line in shown:
            if len(summary) + len(evidence) + len(line) + 60 > 1400:
                break
            evidence += line + "; "
        summary += " " + evidence.rstrip("; ") + "."
    if facts.get("note"):
        summary += " The requester's note is shown with this request."
    while len(summary) < 40:
        summary += " No further evidence."
    return ProposalRationale(
        summary=summary,
        points=[line for line in lines if len(line) <= 300][:5],
        source_record_ids=[uuid.UUID(facts["company"]["id"])]
        + [uuid.UUID(i["id"]) for i in facts["items"] if i.get("id")],
    )


CARD = AgentCard(
    title="Proposal drafter",
    purpose=(
        "Drafts the case for a change that a person (or the portfolio scan, for a watchlist "
        "entry, or the renewals job, for a renewal or annual-review task) asked for, so a second "
        "person can approve it. Fixed rules load the evidence and decide the outcome; the model "
        "writes only the rationale."
    ),
    owner_role=Role.CREDIT_OFFICER,
    llm_tasks=(TASK,),
    proposes=tuple(SPECS),
    limitations=(
        "Writes only the rationale; the outcome comes from the person or a fixed rule.",
        "If the model call fails no proposal is made; the request stays in the audit trail and "
        "can be sent again.",
        "Names in a free-text note that the system does not know are not masked.",
    ),
)


@register_graph(AGENT, card=CARD)
def build() -> Any:
    g: Any = StateGraph(ProposalState)
    g.add_node("record_request", record_request)
    g.add_node("gather_evidence", gather_evidence)
    g.add_node("draft_rationale", draft_rationale)
    g.add_node("summarise", summarise)
    firsts = [
        add_approval_step(
            g,
            name=_step(action),
            action=action,
            propose=_proposer(action),
            then="summarise",
            on_reject="summarise",
        )
        for action in SPECS
    ]
    g.add_edge(START, "record_request")
    g.add_edge("record_request", "gather_evidence")
    g.add_conditional_edges("gather_evidence", after_evidence, ["summarise", "draft_rationale"])
    g.add_conditional_edges("draft_rationale", route_by_action, firsts)
    g.set_finish_point("summarise")
    return g
