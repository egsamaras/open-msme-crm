"""Model cards: what each registered agent graph is for and what it may do (SPEC 4.1, rule 11).

A graph registers with `@register_graph(name, card=AgentCard(...))` (`app/agents/runtime.py`).
The card declares only what code can't work out for itself: the title, purpose, owner, the LLM
tasks the graph calls, the actions its approval steps propose, the writes it makes without a
person, and its known limitations. Everything else on the published card (prompt version and
hash, the data each task may send, pseudonymisation, guards, who approves and whether four-eyes
applies, providers) is derived from the code that enforces it, in `app/agents/register.py`.

The declarations are enforced, not just documented: `ctx.generate` refuses a task that is not on
the running agent's card, and `runtime.compiled_graph` refuses a graph whose approval steps
propose different actions from its card.
"""

from dataclasses import dataclass

from app.models.enums import ActionType, Role


@dataclass(frozen=True)
class AgentCard:
    title: str
    purpose: str
    owner_role: Role
    llm_tasks: tuple[str, ...] = ()
    proposes: tuple[ActionType, ...] = ()
    # Changes the graph makes without a person approving them, in plain words. Empty means none.
    writes_without_approval: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    # Why the graph exists only for development, or None for a production agent.
    development_only: str | None = None

    def __post_init__(self) -> None:
        if not self.title.strip() or not self.purpose.strip():
            raise ValueError("An agent card needs a title and a purpose")
        if not self.limitations:
            raise ValueError(f"{self.title}: an agent card lists at least one known limitation")
        for name, values in (("llm_tasks", self.llm_tasks), ("proposes", self.proposes)):
            if len(set(values)) != len(values):
                raise ValueError(f"{self.title}: {name} has duplicates")


_CARDS: dict[str, AgentCard] = {}


def register(name: str, card: AgentCard) -> None:
    _CARDS[name] = card


def card(name: str) -> AgentCard:
    try:
        return _CARDS[name]
    except KeyError:
        raise LookupError(f"No agent card registered for {name!r}") from None


def registry() -> dict[str, AgentCard]:
    return dict(_CARDS)
