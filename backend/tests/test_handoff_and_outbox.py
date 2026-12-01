"""Demo polish: who could review instead, what a decision did, and the simulated outbox."""

import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.actions import ACTIONS
from app.core.config import get_settings
from app.db.seed import sid
from app.db.session import get_engine
from app.models import AgentRun, ApprovalItem, OutboxMessage
from app.models.base import utcnow
from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus, OutboxStatus
from app.services import audit
from app.services.outcomes import describe
from tests.conftest import login

FALCON = sid("company", "falcon-steel")  # Layla's
TIDE = sid("company", "tide-print")  # Yusuf's
LAYLA, YUSUF = sid("user", "rm"), sid("user", "rm2")
OMAR, NOURA, ADMIN = sid("user", "credit"), sid("user", "compliance"), sid("user", "admin")

MakeItem = Callable[..., Any]


@pytest.fixture
async def make_item(session: AsyncSession) -> AsyncIterator[MakeItem]:
    """Insert a run and its approval item directly; removed again after the test."""
    runs: list[uuid.UUID] = []

    async def make(
        action: ActionType,
        *,
        initiator: uuid.UUID | None,
        company: uuid.UUID | None = FALCON,
        status: ApprovalStatus = ApprovalStatus.PENDING,
        reviewer: uuid.UUID | None = None,
        payload: dict[str, Any] | None = None,
    ) -> ApprovalItem:
        run = AgentRun(
            id=uuid.uuid4(),
            thread_id=f"handoff:{uuid.uuid4()}",
            agent_name="handoff_test",
            triggered_by_id=initiator,
            company_id=company,
            status=AgentRunStatus.AWAITING_APPROVAL,
            trace=[],
        )
        item = ApprovalItem(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            thread_id=run.thread_id,
            idempotency_key=f"{run.thread_id}:{action.value}:x",
            action_type=action,
            proposed_payload=payload or {"company_id": str(company)},
            status=status,
            initiator_id=initiator,
            reviewer_id=reviewer,
            resolved_at=None if status == ApprovalStatus.PENDING else utcnow(),
        )
        session.add(run)
        await session.flush()
        session.add(item)
        await session.commit()
        runs.append(run.id)
        return item

    yield make
    await session.execute(delete(AgentRun).where(AgentRun.id.in_(runs)))
    await session.commit()


async def _card(client: AsyncClient, item: ApprovalItem) -> dict[str, Any]:
    r = await client.get(f"/api/approvals/{item.id}")
    assert r.status_code == 200, r.text
    return dict(r.json())


# ---------- (a) four-eyes hand-off ----------


async def test_an_rm_started_memo_suggests_the_credit_officer(
    client: AsyncClient, make_item: MakeItem
) -> None:
    item = await make_item(ActionType.SUBMIT_CAM, initiator=LAYLA)
    await login(client, "rm@demo.local")
    card = await _card(client, item)
    assert card["can_review"] is False and card["reviewer_role"] == "CREDIT_OFFICER"
    assert card["suggested_reviewer"] == {
        "id": str(OMAR),
        "full_name": "Omar Faris",
        "role": "CREDIT_OFFICER",
    }
    # The credit officer can review it, so needs no hint.
    await login(client, "credit@demo.local")
    card = await _card(client, item)
    assert card["can_review"] is True and card["suggested_reviewer"] is None
    assert card["reviewer_role"] == "CREDIT_OFFICER"


@pytest.mark.parametrize("action", [ActionType.UPDATE_KYB_RECORD, ActionType.FLAG_KYB])
async def test_a_kyb_change_suggests_compliance(
    client: AsyncClient, make_item: MakeItem, action: ActionType
) -> None:
    item = await make_item(action, initiator=LAYLA)
    await login(client, "credit@demo.local")
    card = await _card(client, item)
    assert card["reviewer_role"] == "COMPLIANCE"
    assert card["suggested_reviewer"]["id"] == str(NOURA)


async def test_a_self_started_run_suggests_someone_else_with_the_role(
    client: AsyncClient, make_item: MakeItem
) -> None:
    item = await make_item(ActionType.ESCALATE_EWS, initiator=OMAR)
    await login(client, "credit@demo.local")
    card = await _card(client, item)
    assert "Four-eyes" in card["review_blocker"]
    assert card["suggested_reviewer"]["id"] == str(ADMIN)  # the only other who may
    await login(client, "rm@demo.local")  # Omar started it, so he isn't suggested to Layla either
    assert (await _card(client, item))["suggested_reviewer"]["id"] == str(ADMIN)


async def test_a_routine_item_suggests_the_rm_who_can_see_the_account(
    client: AsyncClient, make_item: MakeItem
) -> None:
    item = await make_item(ActionType.CREATE_TASK, initiator=None, company=TIDE)
    await login(client, "credit@demo.local")
    card = await _card(client, item)
    assert card["reviewer_role"] == "RM"
    assert card["suggested_reviewer"]["id"] == str(YUSUF)  # not Layla: Tide isn't hers


async def test_a_routine_item_started_by_the_account_rm_suggests_that_rm(
    client: AsyncClient, make_item: MakeItem
) -> None:
    # Four-eyes doesn't apply to routine items, so the RM who started it is the natural reviewer.
    item = await make_item(ActionType.CREATE_TASK, initiator=LAYLA)
    await login(client, "credit@demo.local")
    assert (await _card(client, item))["suggested_reviewer"]["id"] == str(LAYLA)


async def test_nothing_is_suggested_outside_development(
    client: AsyncClient, make_item: MakeItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = await make_item(ActionType.SUBMIT_CAM, initiator=LAYLA)
    await login(client, "rm@demo.local")
    monkeypatch.setattr(get_settings(), "environment", "production")
    card = await _card(client, item)
    assert card["can_review"] is False and card["suggested_reviewer"] is None
    assert card["reviewer_role"] == "CREDIT_OFFICER"
    listed = (await client.get("/api/approvals")).json()
    assert all(i["suggested_reviewer"] is None for i in listed)


async def test_the_approvals_list_costs_the_same_queries_for_more_items(
    client: AsyncClient, make_item: MakeItem
) -> None:
    await login(client, "rm@demo.local")
    statements: list[str] = []

    def count(*args: Any) -> None:
        statements.append(args[2])

    async def queries() -> int:
        statements.clear()
        event.listen(get_engine().sync_engine, "before_cursor_execute", count)
        try:
            r = await client.get("/api/approvals", params={"state": "all"})
            assert r.status_code == 200
        finally:
            event.remove(get_engine().sync_engine, "before_cursor_execute", count)
        return len(statements)

    await make_item(ActionType.SUBMIT_CAM, initiator=LAYLA)
    await make_item(ActionType.FLAG_KYB, initiator=LAYLA)
    before = await queries()
    for action in (ActionType.SUBMIT_CAM, ActionType.UPDATE_KYB_RECORD, ActionType.ESCALATE_EWS):
        await make_item(action, initiator=LAYLA)
    assert await queries() == before


# ---------- (b) what a decision did ----------


def _say(
    action: ActionType,
    result: dict[str, Any] | None,
    status: ApprovalStatus = ApprovalStatus.APPROVED,
    holders: dict[uuid.UUID, str | None] | None = None,
) -> str | None:
    return describe(action, status, result, reviewer_name="Omar Faris", holders=holders or {})


def test_each_action_type_words_its_outcome() -> None:
    task, other = uuid.uuid4(), uuid.uuid4()
    holders: dict[uuid.UUID, str | None] = {task: "Layla Rahman", other: None}
    created = {"task_id": str(task), "assignee_id": str(LAYLA)}
    assert _say(ActionType.CREATE_TASK, created, holders=holders) == "Task created for Layla Rahman"
    unassigned = {"task_id": str(other), "assignee_id": None}
    assert _say(ActionType.CREATE_TASK, unassigned, holders=holders) == "Task created, unassigned"

    sent = {"outbox_message_id": str(uuid.uuid4()), "status": "SIMULATED"}
    assert _say(ActionType.SEND_EMAIL, sent) == "Simulated email saved to the outbox"

    escalated = {
        "signals_investigating": [str(uuid.uuid4())],
        "credit_review_task_id": str(other),
        "rm_task_id": str(task),
    }
    assert (
        _say(ActionType.ESCALATE_EWS, escalated, holders=holders)
        == "1 alert moved to Investigating; call task created for Layla Rahman"
    )
    two = {**escalated, "signals_investigating": [str(uuid.uuid4()), str(uuid.uuid4())]}
    assert _say(ActionType.ESCALATE_EWS, two, holders=holders).startswith("2 alerts moved")
    # Only the alerts this approval moved count; one already investigating doesn't.
    one_moved = {**two, "signals_moved": two["signals_investigating"][:1]}
    assert _say(ActionType.ESCALATE_EWS, one_moved, holders=holders).startswith("1 alert moved")
    none_moved = {**two, "signals_moved": []}
    assert _say(ActionType.ESCALATE_EWS, none_moved, holders=holders).startswith(
        "No open alerts to move"
    )

    submitted = {"deal_stage": "APPROVAL", "credit_decision_task_id": str(other)}
    assert (
        _say(ActionType.SUBMIT_CAM, submitted)
        == "Deal moved to Approval; Omar Faris is the credit officer"
    )
    skipped = {"skipped": "deal is now in DISBURSED"}
    assert _say(ActionType.SUBMIT_CAM, skipped).startswith("Nothing changed")

    flagged = {"kyb_status": "FLAGGED", "document": "REJECTED", "task_id": str(task)}
    assert (
        _say(ActionType.FLAG_KYB, flagged, holders=holders)
        == "KYB flagged and the document rejected; follow-up task for Layla Rahman"
    )

    updated = {"changes": ["added A at 10%", "removed B"], "document": "VERIFIED"}
    assert (
        _say(ActionType.UPDATE_KYB_RECORD, updated)
        == "KYB record updated (2 changes); document verified"
    )
    one = {"changes": ["removed B"], "document": "VERIFIED"}
    assert "(1 change)" in str(_say(ActionType.UPDATE_KYB_RECORD, one))
    none = {"changes": [], "document": "VERIFIED"}
    assert "no changes" in str(_say(ActionType.UPDATE_KYB_RECORD, none))


@pytest.mark.parametrize("action", list(ACTIONS))
def test_rejected_pending_and_unapplied_items(action: ActionType) -> None:
    assert _say(action, None, ApprovalStatus.REJECTED) == "Rejected: nothing was changed"
    assert _say(action, {"anything": 1}, ApprovalStatus.PENDING) is None
    assert _say(action, None, ApprovalStatus.APPROVED) is None  # the run failed before applying


async def test_resolving_returns_what_happened(client: AsyncClient) -> None:
    await login(client, "rm@demo.local")
    outcomes = []
    for decision, note in (("APPROVE", None), ("REJECT", "Not needed")):
        r = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
        assert r.status_code == 202, r.text
        items = (await client.get("/api/approvals")).json()
        item = next(i for i in items if i["run"]["id"] == r.json()["id"])
        assert item["outcome"] is None
        r = await client.post(
            f"/api/approvals/{item['id']}/resolve", json={"decision": decision, "note": note}
        )
        assert r.status_code == 200, r.text
        outcomes.append(r.json()["outcome"])
        # The decided card in the list says the same.
        resolved = (await client.get("/api/approvals", params={"state": "resolved"})).json()
        assert next(i for i in resolved if i["id"] == item["id"])["outcome"] == outcomes[-1]
    assert outcomes == ["Task created for Layla Rahman", "Rejected: nothing was changed"]


# ---------- (c) outbox ----------


@pytest.fixture
async def emails(session: AsyncSession, make_item: MakeItem) -> AsyncIterator[dict[str, Any]]:
    """An approved email on each RM's account, with its applied result in the audit trail."""
    made: dict[str, Any] = {}
    for key, company, rm in (("falcon", FALCON, LAYLA), ("tide", TIDE, YUSUF)):
        item = await make_item(
            ActionType.SEND_EMAIL,
            initiator=rm,
            company=company,
            status=ApprovalStatus.APPROVED,
            reviewer=rm,
        )
        msg = OutboxMessage(
            id=uuid.uuid4(),
            approval_item_id=item.id,
            company_id=company,
            to_address=f"finance@{key}.example",
            subject=f"Hello {key}",
            body="A simulated message body.",
            status=OutboxStatus.SIMULATED,
        )
        session.add(msg)
        await audit.record(
            session,
            action="approval.applied",
            entity_type="approval_item",
            entity_id=item.id,
            payload={
                "action_type": "SEND_EMAIL",
                "result": {"outbox_message_id": str(msg.id), "status": "SIMULATED"},
            },
            actor_agent="handoff_test",
        )
        await session.commit()
        made[key] = {"item": item, "msg": msg}
    yield made
    ids = [m["msg"].id for m in made.values()]
    await session.execute(delete(OutboxMessage).where(OutboxMessage.id.in_(ids)))
    await session.commit()


async def _outbox(client: AsyncClient, email: str, **params: str) -> list[dict[str, Any]]:
    await login(client, email)
    r = await client.get("/api/outbox", params=params)
    assert r.status_code == 200, r.text
    return list(r.json())


async def test_the_outbox_lists_only_messages_you_can_see(
    client: AsyncClient, emails: dict[str, Any]
) -> None:
    falcon, tide = str(emails["falcon"]["msg"].id), str(emails["tide"]["msg"].id)
    layla = {m["id"]: m for m in await _outbox(client, "rm@demo.local")}
    assert falcon in layla and tide not in layla
    assert layla[falcon] | {"created_at": None} == {
        "id": falcon,
        "company_id": str(FALCON),
        "company_name": "Falcon Steel",
        "recipient": "finance@falcon.example",
        "subject": "Hello falcon",
        "body": "A simulated message body.",
        "status": "SIMULATED",
        "created_at": None,
        "approval_item_id": str(emails["falcon"]["item"].id),
    }
    yusuf = {m["id"] for m in await _outbox(client, "rm2@demo.local")}
    assert tide in yusuf and falcon not in yusuf
    everyone = {m["id"] for m in await _outbox(client, "credit@demo.local")}
    assert {falcon, tide} <= everyone

    only_tide = await _outbox(client, "credit@demo.local", company_id=str(TIDE))
    assert {m["company_id"] for m in only_tide} == {str(TIDE)} and tide in {
        m["id"] for m in only_tide
    }
    # Another RM's account filters to nothing rather than leaking.
    assert await _outbox(client, "rm@demo.local", company_id=str(TIDE)) == []


async def test_an_approved_email_card_links_its_outbox_message(
    client: AsyncClient, emails: dict[str, Any]
) -> None:
    await login(client, "rm@demo.local")
    card = await _card(client, emails["falcon"]["item"])
    assert card["outbox_message_id"] == str(emails["falcon"]["msg"].id)
    assert card["outcome"] == "Simulated email saved to the outbox"
    await login(client, "rm2@demo.local")
    assert (await client.get(f"/api/approvals/{emails['falcon']['item'].id}")).status_code == 404
