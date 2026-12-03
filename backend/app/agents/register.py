"""The agent register: one published model card per registered graph (SPEC 4.1, rule 11).

`build()` joins each graph's declared `AgentCard` (`app/agents/cards.py`) with what the code that
enforces it says: the prompt registry (id, version, SHA-256), the task's data policy (what may
reach the model, pseudonymisation), the output guards, the approval rules
(`app/services/approvals.py`: who approves, four-eyes) and the configured providers. The API
(`GET /api/agents/register`), the Agent register page and `docs/AGENT_REGISTER.md`
(`app/agents/register_doc.py`) all read this, so none of them restates a rule.

It holds no customer data, and its output does not depend on the environment or the database.
"""

from typing import get_args

from app.agents import (
    cards,
    graphs,  # noqa: F401  (importing registers every graph and its card)
    guards,
    minimise,
    prompts,
)
from app.agents.llm import has_mock_handler
from app.core.config import Settings
from app.models.enums import Role
from app.schemas.agents import (
    AgentCardOut,
    AgentRegisterOut,
    DataCategoryOut,
    GuardOut,
    LlmTaskOut,
    ProposedActionOut,
)
from app.services.approvals import four_eyes_for, proposer_roles_for, roles_for

CITATION_CHECK = "citation_check"

# What each guard does, for the published card. Every name `guards.applicable` can return, and
# the two checks `ctx.generate` always or conditionally runs, must be here (a test checks).
GUARDS: dict[str, tuple[bool, str]] = {
    CITATION_CHECK: (
        True,
        "Every record id the model cites must be one it was given; an unknown id fails the run.",
    ),
    minimise.PSEUDONYMISATION: (
        True,
        "Person names go to the model as tokens and are restored in its answer; a token that "
        "can't be restored fails the run.",
    ),
    guards.NUMBER_GROUNDING: (
        False,
        "Every figure in the prose must be one the model was given; a miss is a warning, which "
        "a reviewer must acknowledge before approving.",
    ),
    guards.CLIENT_LANGUAGE: (
        True,
        "Client-facing text must not use internal risk wording (CLIENT_BANNED_TERMS) when the "
        "run will propose it to a client; a hit fails the run.",
    ),
    guards.EXTRACTION_GROUNDING: (
        False,
        "Each extracted value must appear in the document text; one that doesn't is dropped to "
        "unreadable, which sends the document to a person.",
    ),
}


def providers() -> list[str]:
    """The values LLM_PROVIDER accepts, from the settings type itself."""
    return list(get_args(Settings.model_fields["llm_provider"].annotation))


def task_guards(task: str, policy: minimise.DataPolicy) -> list[str]:
    """In the order `ctx.generate` runs them."""
    names = [minimise.PSEUDONYMISATION] if policy.pseudonymised else []
    return [*names, CITATION_CHECK, *guards.applicable(task)]


def data_categories(fields: tuple[str, ...]) -> list[DataCategoryOut]:
    """Allowlist paths grouped by their top-level key; a bare key means the whole category."""
    grouped: dict[str, list[str]] = {}
    whole: set[str] = set()
    for path in fields:
        head, _, rest = path.partition(".")
        name = head.removesuffix("[]")
        grouped.setdefault(name, [])
        if rest:
            grouped[name].append(rest)
        else:
            whole.add(name)
    return [DataCategoryOut(name=n, fields=[] if n in whole else f) for n, f in grouped.items()]


def llm_task(task: str) -> LlmTaskOut:
    spec = prompts.get(task)
    policy = minimise.policy(task)
    names = task_guards(task, policy)
    return LlmTaskOut(
        task=task,
        purpose=spec.purpose,
        prompt_id=spec.id,
        prompt_version=spec.version,
        prompt_hash=spec.hash,
        data_categories=data_categories(policy.fields),
        pseudonymised=policy.pseudonymised,
        people_masked=list(policy.people),
        not_pseudonymised_reason=policy.not_pseudonymised,
        guards=[GuardOut(name=n, blocking=GUARDS[n][0], description=GUARDS[n][1]) for n in names],
        mock_handler=has_mock_handler(task),
    )


PROPOSAL_AGENT = "proposal"  # `services.proposals.AGENT`


def agent_card(name: str, card: cards.AgentCard) -> AgentCardOut:
    tasks = [llm_task(t) for t in card.llm_tasks]
    categories = list(dict.fromkeys(c.name for t in tasks for c in t.data_categories))
    used_guards = list(dict.fromkeys(g.name for t in tasks for g in t.guards))
    return AgentCardOut(
        name=name,
        title=card.title,
        purpose=card.purpose,
        owner_role=card.owner_role,
        development_only=card.development_only is not None,
        development_only_reason=card.development_only,
        llm_tasks=tasks,
        data_categories=categories,
        pseudonymised=all(t.pseudonymised for t in tasks) if tasks else None,
        proposes=[
            ProposedActionOut(
                action=a,
                approval_roles=sorted(roles_for(a), key=lambda r: (r == Role.ADMIN, r)),
                four_eyes=four_eyes_for(a),
                # Only the proposal drafter acts on a person's request; other graphs propose
                # some of the same actions (CREATE_TASK) on their own.
                proposer_roles=(
                    sorted(proposer_roles_for(a), key=lambda r: (r == Role.ADMIN, r))
                    if name == PROPOSAL_AGENT
                    else []
                ),
            )
            for a in card.proposes
        ],
        writes_without_approval=list(card.writes_without_approval),
        guards=used_guards,
        limitations=list(card.limitations),
        providers=providers() if tasks else [],
    )


def build() -> AgentRegisterOut:
    """Every card, production agents first, then by name, so the order is stable."""
    entries = sorted(
        cards.registry().items(), key=lambda kv: (kv[1].development_only is not None, kv[0])
    )
    return AgentRegisterOut(agents=[agent_card(n, c) for n, c in entries])
