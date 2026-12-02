"""The agent register (SPEC 4.1, rule 11): every graph has a model card, every card matches the
code that enforces it, and docs/AGENT_REGISTER.md is generated from the same data."""

import uuid
from pathlib import Path
from typing import Any, ClassVar

import pytest
from httpx import AsyncClient
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import cards, guards, llm, minimise, prompts, register, register_doc, runtime
from app.agents.cards import AgentCard
from app.agents.context import AgentContext, Tracer
from app.agents.graphs import briefing, kyb
from app.agents.hitl import Proposal, add_approval_step, approval_actions
from app.models import Company
from app.models.enums import FOUR_EYES_ROLES, ActionType, Role
from tests.conftest import login

GRAPHS = runtime.registry()
CARDS = cards.registry()
CARD_TASKS = {t for c in CARDS.values() for t in c.llm_tasks}


# ---------- drift: cards against the code ----------


def test_every_registered_graph_has_a_card() -> None:
    assert set(GRAPHS) == set(CARDS)
    assert {"briefing", "cam_draft", "kyb_intake", "ews_scan", "ews_review"} <= set(GRAPHS)


@pytest.mark.parametrize("task", sorted(CARD_TASKS))
def test_every_llm_task_on_a_card_has_a_prompt_a_policy_and_a_mock_answer(task: str) -> None:
    assert prompts.get(task).id == task
    assert minimise.policy(task).task == task
    assert llm.has_mock_handler(task)


def test_every_prompt_policy_and_mock_answer_belongs_to_a_card() -> None:
    # A task a graph calls but its card leaves out would be refused at run time; this catches it
    # before then. Test-only handlers and policies (no graph of that name) are ignored.
    def of_graphs(tasks: set[str]) -> set[str]:
        return {t for t in tasks if t.split(".")[0] in GRAPHS}

    assert set(prompts.registry()) == CARD_TASKS
    assert of_graphs(set(minimise.registry())) == CARD_TASKS
    assert of_graphs(set(llm._MOCK_HANDLERS)) == CARD_TASKS


@pytest.mark.parametrize("name", sorted(CARDS))
def test_a_cards_tasks_are_named_after_its_graph(name: str) -> None:
    assert all(t.split(".")[0] == name for t in CARDS[name].llm_tasks)


@pytest.mark.parametrize("name", sorted(GRAPHS))
def test_a_cards_proposed_actions_are_what_its_approval_steps_propose(name: str) -> None:
    builder = GRAPHS[name]()
    assert approval_actions(builder) == set(CARDS[name].proposes)
    runtime.check_card(name, builder)  # what compiled_graph runs before compiling


def test_expected_actions_per_agent() -> None:
    assert CARDS["briefing"].proposes == ()
    assert CARDS["ews_scan"].proposes == ()
    assert set(CARDS["cam_draft"].proposes) == {ActionType.SUBMIT_CAM}
    assert set(CARDS["kyb_intake"].proposes) == {ActionType.UPDATE_KYB_RECORD, ActionType.FLAG_KYB}
    assert set(CARDS["ews_review"].proposes) == {
        ActionType.ESCALATE_EWS,
        ActionType.SEND_EMAIL,
        ActionType.CREATE_TASK,
    }


class _S(BaseModel):
    pass


def _graph_proposing(action: ActionType) -> StateGraph[Any]:
    g: StateGraph[Any] = StateGraph(dict)

    def propose(state: dict[str, Any]) -> Proposal:
        return {"target_id": "x", "payload": {}}

    first = add_approval_step(g, name="step", action=action, propose=propose)
    g.add_edge(START, first)
    return g


def test_check_card_refuses_a_graph_that_proposes_what_its_card_does_not_declare() -> None:
    name = f"drift_test_{uuid.uuid4().hex[:6]}"
    card = AgentCard(
        title="Drift test",
        purpose="Declares a task, builds an escalation.",
        owner_role=Role.RM,
        proposes=(ActionType.CREATE_TASK,),
        limitations=("test only",),
    )
    cards.register(name, card)
    try:
        builder = _graph_proposing(ActionType.ESCALATE_EWS)
        assert approval_actions(builder) == {ActionType.ESCALATE_EWS}
        with pytest.raises(ValueError, match="its card declares"):
            runtime.check_card(name, builder)
        runtime.check_card(name, _graph_proposing(ActionType.CREATE_TASK))
    finally:
        cards._CARDS.pop(name)


def test_a_graph_with_no_approval_steps_proposes_nothing() -> None:
    g: StateGraph[Any] = StateGraph(dict)
    g.add_node("only", lambda s: {})
    g.add_edge(START, "only")
    g.add_edge("only", END)
    assert approval_actions(g) == set()


class _NeverCalled:
    name = "never"
    params: ClassVar[dict[str, Any]] = {}

    async def structured(self, **_: Any) -> Any:
        raise AssertionError("the provider must not be called")


async def test_generate_refuses_a_task_that_is_not_on_the_agents_card() -> None:
    ctx = AgentContext(
        run_id=uuid.uuid4(),
        thread_id="t",
        agent_name=briefing.AGENT,
        user_id=None,
        llm=_NeverCalled(),
        tracer=Tracer(),
    )
    with pytest.raises(LookupError, match=r"no LLM task 'kyb_intake\.extract' on its card"):
        await ctx.generate(
            task=kyb.TASK, render=str, schema=_S, facts={"id": "x"}, allowed_sources=set()
        )
    ctx.agent_name = "no_such_agent"
    with pytest.raises(LookupError, match="No agent card registered"):
        await ctx.generate(
            task=briefing.TASK, render=str, schema=_S, facts={}, allowed_sources=set()
        )
    assert ctx.tracer.events == []  # refused before anything was sent or traced


def test_card_validation() -> None:
    base: dict[str, Any] = {
        "title": "T",
        "purpose": "P",
        "owner_role": Role.RM,
        "limitations": ("l",),
    }
    AgentCard(**base)
    with pytest.raises(ValueError, match="title and a purpose"):
        AgentCard(**{**base, "purpose": " "})
    with pytest.raises(ValueError, match="known limitation"):
        AgentCard(**{**base, "limitations": ()})
    with pytest.raises(ValueError, match="duplicates"):
        AgentCard(**{**base, "proposes": (ActionType.SEND_EMAIL, ActionType.SEND_EMAIL)})
    with pytest.raises(LookupError):
        cards.card("no_such_agent")


# ---------- the published register: derived, not restated ----------


def _by_name() -> dict[str, Any]:
    return {c.name: c for c in register.build().agents}


def test_approval_roles_and_four_eyes_come_from_the_approval_rules() -> None:
    for card in register.build().agents:
        for p in card.proposes:
            assert p.four_eyes == (p.action in FOUR_EYES_ROLES)
            if p.action in FOUR_EYES_ROLES:
                assert set(p.approval_roles) == FOUR_EYES_ROLES[p.action]
            else:
                assert set(p.approval_roles) == {Role.RM, Role.ADMIN}
            assert p.approval_roles[-1] == Role.ADMIN  # the specific role reads first
    cam = _by_name()["cam_draft"].proposes[0]
    assert (cam.action, cam.approval_roles, cam.four_eyes) == (
        ActionType.SUBMIT_CAM,
        [Role.CREDIT_OFFICER, Role.ADMIN],
        True,
    )


def test_llm_tasks_carry_the_prompt_registry_fingerprint_and_the_data_policy() -> None:
    cards_out = _by_name()
    for card in cards_out.values():
        for t in card.llm_tasks:
            spec, policy = prompts.get(t.task), minimise.policy(t.task)
            assert (t.prompt_id, t.prompt_version, t.prompt_hash) == (
                spec.id,
                spec.version,
                spec.hash,
            )
            assert t.purpose == spec.purpose
            assert t.pseudonymised == policy.pseudonymised
            assert t.people_masked == list(policy.people)
            assert t.not_pseudonymised_reason == policy.not_pseudonymised
            assert t.mock_handler
    kyb_task = cards_out["kyb_intake"].llm_tasks[0]
    assert not kyb_task.pseudonymised and kyb_task.not_pseudonymised_reason
    assert [c.name for c in kyb_task.data_categories] == ["id", "doc_type", "text"]
    assert cards_out["kyb_intake"].pseudonymised is False
    assert cards_out["ews_review"].pseudonymised is True
    assert cards_out["ews_scan"].pseudonymised is None
    assert cards_out["ews_scan"].llm_tasks == [] and cards_out["ews_scan"].providers == []


def test_guards_per_task_follow_the_guard_registry() -> None:
    cards_out = _by_name()
    for card in cards_out.values():
        for t in card.llm_tasks:
            names = [g.name for g in t.guards]
            pseudo = [minimise.PSEUDONYMISATION] if t.pseudonymised else []
            assert names == [*pseudo, register.CITATION_CHECK, *guards.applicable(t.task)]
            for g in t.guards:
                assert (g.blocking, g.description) == register.GUARDS[g.name]
    draft = next(t for t in cards_out["ews_review"].llm_tasks if t.task == "ews_review.draft")
    assert {g.name: g.blocking for g in draft.guards} == {
        "pseudonymisation": True,
        "citation_check": True,
        "number_grounding": False,
        "client_language": True,
    }
    assert cards_out["kyb_intake"].guards == ["citation_check", "extraction_grounding"]


def test_every_guard_name_has_a_description() -> None:
    every = {guards.NUMBER_GROUNDING, guards.CLIENT_LANGUAGE, guards.EXTRACTION_GROUNDING}
    every |= {minimise.PSEUDONYMISATION, register.CITATION_CHECK}
    assert set(register.GUARDS) == every


def test_providers_are_the_settings_choices() -> None:
    assert register.providers() == ["mock", "anthropic", "openai_compatible", "replay"]
    assert _by_name()["briefing"].providers == register.providers()


def test_demo_followup_is_marked_development_only_and_listed_last() -> None:
    agents = register.build().agents
    assert agents[-1].name == "demo_followup"
    assert agents[-1].development_only and agents[-1].development_only_reason
    assert not any(a.development_only for a in agents[:-1])


def test_data_categories_group_paths_by_their_top_level_key() -> None:
    got = register.data_categories(("company", "company.id", "items[].a", "items[].b", "today"))
    assert [(c.name, c.fields) for c in got] == [
        ("company", []),
        ("items", ["a", "b"]),
        ("today", []),
    ]


# ---------- docs/AGENT_REGISTER.md ----------


def test_the_committed_register_doc_is_up_to_date() -> None:
    assert register_doc.DOC.read_text(encoding="utf-8") == register_doc.render(register.build()), (
        "docs/AGENT_REGISTER.md is out of date: run `uv run python -m app.agents.register_doc`"
    )
    assert register_doc.main(["--check"]) == 0


def test_register_doc_check_fails_on_a_stale_file_and_write_fixes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = tmp_path / "docs" / "AGENT_REGISTER.md"
    monkeypatch.setattr(register_doc, "DOC", doc)
    assert register_doc.main(["--check"]) == 1  # missing
    doc.parent.mkdir()
    doc.write_text("# stale\n")
    assert register_doc.main(["--check"]) == 1
    assert register_doc.main([]) == 0
    assert register_doc.main(["--check"]) == 0


def test_register_doc_lists_every_card_with_its_actions_and_hashes() -> None:
    text = register_doc.render(register.build())
    for card in register.build().agents:
        assert f"## {card.title} (`{card.name}`)" in text
        assert f"(#{register_doc._anchor(card)})" in text
        for t in card.llm_tasks:
            assert t.prompt_hash in text
    assert "| `SUBMIT_CAM` | credit officer or admin | yes |" in text
    assert "| `SEND_EMAIL` | relationship manager or admin | no |" in text
    assert "> **Development only.**" in text
    assert register_doc._anchor(_by_name()["demo_followup"]) == (
        "follow-up-suggester-demo-demo_followup"
    )


def test_the_real_model_guide_points_to_the_writes_made_without_approval() -> None:
    """docs/real-models.md once said every state change goes through a person and the model never
    acts on its own, while cards declare writes without approval (KYB verifies a document from
    the model's extraction when the rules find no discrepancy). The guide must say otherwise."""
    guide = (register_doc.DOC.parent / "real-models.md").read_text(encoding="utf-8")
    trust = " ".join(guide.split("## 4. Before you trust it", 1)[1].split())
    assert "never acts on its own" not in guide
    assert any(c.writes_without_approval for c in CARDS.values())
    assert '"Writes without approval" in `docs/AGENT_REGISTER.md`' in trust
    if any("VERIFIED" in w for w in CARDS["kyb_intake"].writes_without_approval):
        assert "marked VERIFIED automatically" in trust
    if CARDS["ews_review"].writes_without_approval:
        assert "root-cause summary on the signals before any approval" in trust


# ---------- GET /api/agents/register ----------


async def test_register_needs_sign_in(client: AsyncClient) -> None:
    assert (await client.get("/api/agents/register")).status_code == 401


@pytest.mark.parametrize(
    "email", ["rm@demo.local", "credit@demo.local", "compliance@demo.local", "admin@demo.local"]
)
async def test_every_role_reads_the_same_register(client: AsyncClient, email: str) -> None:
    await login(client, email)
    r = await client.get("/api/agents/register")
    assert r.status_code == 200
    assert r.json() == register.build().model_dump(mode="json")


async def test_register_holds_no_customer_data(client: AsyncClient, session: AsyncSession) -> None:
    await login(client, "rm@demo.local")
    text = (await client.get("/api/agents/register")).text
    names = (await session.scalars(select(Company.trading_name))).all()
    assert names
    assert not [n for n in names if n and n in text]
