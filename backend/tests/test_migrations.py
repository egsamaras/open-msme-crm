import importlib.util
from pathlib import Path
from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.schema_filter import include_name
from app.models import Base


def _diff(connection: Connection) -> list[object]:
    ctx = MigrationContext.configure(
        connection,
        opts={"include_schemas": True, "include_name": include_name, "compare_type": True},
    )
    return list(compare_metadata(ctx, Base.metadata))


async def test_migrations_match_models(session: AsyncSession) -> None:
    """The migrated test database has exactly the schema the models describe."""
    conn = await session.connection()
    assert await conn.run_sync(_diff) == []


def test_alembic_ignores_the_langgraph_schema() -> None:
    assert include_name("langgraph", "schema", {}) is False
    assert include_name("public", "schema", {}) is True
    assert include_name(None, "schema", {}) is True


async def test_every_action_type_passes_the_hand_written_check(session: AsyncSession) -> None:
    """Enum CHECKs are written by hand in migrations (autogenerate can't see new values), so
    insert every ActionType to prove the migrated constraint matches the model."""
    import uuid

    from app.models import AgentRun, ApprovalItem
    from app.models.enums import ActionType, AgentRunStatus

    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"check:{uuid.uuid4()}",
        agent_name="proposal",
        status=AgentRunStatus.COMPLETED,
        trace=[],
    )
    session.add(run)
    for action in ActionType:
        session.add(
            ApprovalItem(
                agent_run_id=run.id,
                thread_id=run.thread_id,
                idempotency_key=f"{run.thread_id}:{action.value}",
                action_type=action,
                proposed_payload={},
            )
        )
    try:
        await session.flush()
    finally:
        await session.rollback()


async def test_every_screening_value_passes_the_migrated_checks(session: AsyncSession) -> None:
    """The screening_results CHECKs came from the migration: insert every list and status."""
    import uuid
    from datetime import UTC, datetime
    from decimal import Decimal

    from app.db.seed import sid
    from app.models import ScreeningResult
    from app.models.enums import ScreeningList, ScreeningResultStatus

    owner = sid("owner", "tide-print", 0)
    for kind in ScreeningList:
        for status in ScreeningResultStatus:
            session.add(
                ScreeningResult(
                    company_id=sid("company", "tide-print"),
                    owner_id=owner,
                    list_type=kind,
                    entry_id=f"CHECK-{uuid.uuid4().hex[:8]}",
                    entry_name="Check Entry",
                    score=Decimal("90"),
                    matched_fields={},
                    status=status,
                    screened_at=datetime.now(UTC),
                )
            )
    try:
        await session.flush()
    finally:
        await session.rollback()


async def test_every_credit_value_passes_the_migrated_checks(session: AsyncSession) -> None:
    """The credit_decisions and decision_conditions CHECKs came from the migration: insert every
    outcome and condition status, and prove the terms check refuses an approval without terms."""
    import uuid
    from datetime import UTC, datetime
    from decimal import Decimal

    import pytest
    from sqlalchemy.exc import IntegrityError

    from app.db.seed import sid
    from app.models import CreditDecision, Deal, DecisionCondition
    from app.models.enums import ConditionStatus, CreditOutcome, DealStage, Product

    def deal() -> Deal:
        return Deal(
            id=uuid.uuid4(),
            company_id=sid("company", "tide-print"),
            title="Check",
            product=Product.TERM_LOAN,
            stage=DealStage.APPROVAL,
            requested_amount=Decimal("1000"),
            probability_pct=80,
        )

    try:
        for outcome in CreditOutcome:
            d = deal()
            session.add(d)
            await session.flush()
            decision = CreditDecision(
                id=uuid.uuid4(),
                deal_id=d.id,
                outcome=outcome,
                approved_amount=Decimal("1000"),
                tenor_months=12,
                rate_pct=Decimal("6.5"),
                covenants=[],
                note="Check",
                decided_by_id=sid("user", "credit"),
                decided_at=datetime.now(UTC),
            )
            session.add(decision)
            await session.flush()
            for status in ConditionStatus:
                session.add(DecisionCondition(decision_id=decision.id, text="Check", status=status))
        await session.flush()
        d = deal()
        session.add(d)
        await session.flush()
        session.add(
            CreditDecision(
                deal_id=d.id,
                outcome=CreditOutcome.APPROVED,
                covenants=[],
                note="No terms",
                decided_by_id=sid("user", "credit"),
                decided_at=datetime.now(UTC),
            )
        )
        with pytest.raises(IntegrityError, match="ck_credit_decisions_terms"):
            await session.flush()
    finally:
        await session.rollback()


async def test_every_collateral_value_and_trigger_passes_the_migrated_checks(
    session: AsyncSession,
) -> None:
    """The collaterals CHECKs and the re-created ewstrigger CHECK came from the migration:
    insert every collateral type and status, and every early-warning trigger."""
    import uuid
    from datetime import UTC, datetime
    from decimal import Decimal

    from app.db.seed import sid
    from app.models import Collateral, EarlyWarningSignal
    from app.models.enums import (
        CollateralStatus,
        CollateralType,
        EwsStatus,
        EwsTrigger,
        Severity,
    )

    company = sid("company", "tide-print")
    try:
        for kind in CollateralType:
            for state in CollateralStatus:
                session.add(
                    Collateral(
                        id=uuid.uuid4(),
                        company_id=company,
                        collateral_type=kind,
                        description="Check",
                        market_value=Decimal("1"),
                        currency="BHD",
                        charge_registered=False,
                        status=state,
                    )
                )
        for trigger in EwsTrigger:
            session.add(
                EarlyWarningSignal(
                    id=uuid.uuid4(),
                    company_id=company,
                    trigger=trigger,
                    severity=Severity.LOW,
                    status=EwsStatus.OPEN,
                    metrics={},
                    detected_at=datetime.now(UTC),
                )
            )
        await session.flush()
    finally:
        await session.rollback()


async def test_every_covenant_test_status_passes_the_migrated_checks(
    session: AsyncSession,
) -> None:
    """The covenant_tests status CHECK and the waiver window CHECK came from the migration."""
    import uuid
    from datetime import UTC, date, datetime
    from decimal import Decimal

    import pytest
    from sqlalchemy.exc import IntegrityError

    from app.db.seed import sid
    from app.models import CovenantTest, CovenantWaiver
    from app.models.enums import CovenantTestStatus

    facility = sid("facility", "pearl-bay", "second")
    try:
        for n, state in enumerate(CovenantTestStatus):
            session.add(
                CovenantTest(
                    id=uuid.uuid4(),
                    facility_id=facility,
                    covenant_key="CHECK>=1",
                    test_date=date(2000, 1 + n, 28),
                    metric="DSCR",
                    operator=">=",
                    threshold=Decimal("1"),
                    value=None,
                    status=state,
                    tested_at=datetime.now(UTC),
                )
            )
        await session.flush()
        session.add(
            CovenantWaiver(
                facility_id=facility,
                covenant_key="CHECK>=1",
                valid_from=date(2000, 6, 30),
                valid_until=date(2000, 3, 31),
                note="Backwards",
            )
        )
        with pytest.raises(IntegrityError, match="ck_covenant_waivers_window"):
            await session.flush()
    finally:
        await session.rollback()


async def test_every_watch_status_passes_the_migrated_check(session: AsyncSession) -> None:
    """companies.watch_status's CHECK came from the migration: set every level."""
    from sqlalchemy import update

    from app.db.seed import sid
    from app.models import Company
    from app.models.enums import WatchStatus

    try:
        for level in WatchStatus:
            await session.execute(
                update(Company)
                .where(Company.id == sid("company", "tide-print"))
                .values(watch_status=level)
            )
            await session.flush()
    finally:
        await session.rollback()


BACKEND = Path(__file__).resolve().parents[1]


def _migration(name: str) -> Any:
    """A migration module by file name (its directory is not a package)."""
    path = BACKEND / "migrations" / "versions" / name
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_an_upgraded_borrower_gets_an_annual_review_date(session: AsyncSession) -> None:
    """The credit-decisions migration dates the next review of every account that has facilities
    (an upgraded database has no seed to do it), so it reaches Reviews due."""
    from sqlalchemy import func, select, text, update

    from app.models import Company, Facility
    from app.services import financial_math as fm

    module = _migration("20261202_f2b6d8a41c57_credit_decisions.py")
    today = await session.scalar(select(func.current_date()))
    company_id = await session.scalar(select(Facility.company_id).limit(1))
    assert company_id is not None
    first = await session.scalar(
        select(func.min(Facility.start_date)).where(Facility.company_id == company_id)
    )
    assert first is not None and today is not None
    try:
        await session.execute(
            update(Company).where(Company.id == company_id).values(next_credit_review=None)
        )
        other = await session.scalar(
            select(Company.id).where(
                Company.id != company_id, Company.next_credit_review.is_not(None)
            )
        )
        await session.execute(text(module.BACKFILL_REVIEW))
        got = await session.scalar(
            select(Company.next_credit_review).where(Company.id == company_id)
        )
        if first >= today:
            expected = fm.add_months(first, 12)
        else:
            years = today.year - first.year - ((today.month, today.day) < (first.month, first.day))
            expected = fm.add_months(first, 12 * years)
            if expected < today:
                expected = fm.add_months(first, 12 * (years + 1))
        assert got == expected and today <= got <= fm.add_months(today, 12)
        # A date already set is kept.
        if other is not None:
            before = await session.scalar(
                select(Company.next_credit_review).where(Company.id == other)
            )
            await session.execute(text(module.BACKFILL_REVIEW))
            assert (
                await session.scalar(select(Company.next_credit_review).where(Company.id == other))
            ) == before
    finally:
        await session.rollback()


async def test_old_form_covenant_breach_alerts_are_closed_as_superseded(
    session: AsyncSession,
) -> None:
    """An open breach alert citing [facility, snapshot] (the rule before covenant tests) is
    closed by the covenant-tests migration, so it can't duplicate a new alert or outlive a
    waiver; one under investigation, or OPEN with an escalation proposed (pending or rejected),
    keeps its status (tagged for the scan to adopt, so the breach isn't escalated twice); one
    citing a covenant test is left alone."""
    import uuid

    from sqlalchemy import select, text

    from app.models import AgentRun, ApprovalItem, CovenantTest, EarlyWarningSignal, Facility
    from app.models.base import utcnow
    from app.models.enums import ActionType, AgentRunStatus, EwsStatus, EwsTrigger, Severity

    module = _migration("20261202_b5d9e3f72a14_covenant_tests.py")
    test = await session.scalar(select(CovenantTest).limit(1))
    company_id = await session.scalar(select(Facility.company_id).limit(1))
    assert company_id is not None

    def alert(ids: list[uuid.UUID]) -> EarlyWarningSignal:
        return EarlyWarningSignal(
            id=uuid.uuid4(),
            company_id=company_id,
            trigger=EwsTrigger.COVENANT_BREACH,
            severity=Severity.HIGH,
            status=EwsStatus.OPEN,
            metrics={"source_record_ids": [str(i) for i in ids]},
            detected_at=utcnow(),
        )

    old = alert([uuid.uuid4(), uuid.uuid4()])
    old_facility = uuid.uuid4()
    escalated = alert([old_facility, uuid.uuid4()])
    escalated.status = EwsStatus.INVESTIGATING
    pending_facility = uuid.uuid4()
    pending = alert([pending_facility, uuid.uuid4()])  # OPEN, its escalation card waiting
    new = alert([test.facility_id, test.id]) if test is not None else None
    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"migration-check:{uuid.uuid4()}",
        agent_name="ews_review",
        status=AgentRunStatus.AWAITING_APPROVAL,
        trace=[],
    )
    card = ApprovalItem(
        agent_run_id=run.id,
        thread_id=run.thread_id,
        idempotency_key=f"{run.thread_id}:escalate",
        action_type=ActionType.ESCALATE_EWS,
        proposed_payload={"company_id": str(company_id), "signal_ids": [str(pending.id)]},
    )
    # Ids are read before expire_all: touching an expired attribute would lazy-load outside
    # the async greenlet.
    old_id, escalated_id, pending_id = old.id, escalated.id, pending.id
    new_id = new.id if new is not None else None
    try:
        session.add_all([a for a in (old, escalated, pending, new) if a is not None])
        session.add(run)
        await session.flush()
        session.add(card)
        await session.flush()
        await session.execute(text(module.TAG_INVESTIGATING_BREACHES))
        await session.execute(text(module.SUPERSEDE_OLD_BREACHES))
        session.expire_all()
        closed = await session.get(EarlyWarningSignal, old_id)
        assert closed is not None and closed.status == EwsStatus.RESOLVED
        assert closed.resolution_note == module.SUPERSEDED_NOTE and closed.resolved_at
        # Tagged so the first scan writes the audit event the migration can't.
        assert closed.metrics[module.LEGACY_SUPERSEDED] is True
        # One already escalated keeps its investigation, tagged with its facility for adoption.
        kept_open = await session.get(EarlyWarningSignal, escalated_id)
        assert kept_open is not None and kept_open.status == EwsStatus.INVESTIGATING
        assert kept_open.resolved_at is None
        assert kept_open.metrics[module.LEGACY_FACILITY] == str(old_facility)
        assert module.LEGACY_SUPERSEDED not in kept_open.metrics
        # An OPEN one an escalation names is kept too: the first scan adopts it, so its card
        # stays the only one (`_ever_escalated`) and its detection date is kept.
        waiting = await session.get(EarlyWarningSignal, pending_id)
        assert waiting is not None and waiting.status == EwsStatus.OPEN
        assert waiting.resolved_at is None
        assert waiting.metrics[module.LEGACY_FACILITY] == str(pending_facility)
        assert module.LEGACY_SUPERSEDED not in waiting.metrics
        if new_id is not None:
            kept = await session.get(EarlyWarningSignal, new_id)
            assert kept is not None and kept.status == EwsStatus.OPEN
    finally:
        await session.rollback()


def test_the_scan_and_the_covenant_migration_use_the_same_legacy_tags() -> None:
    from app.agents.graphs import ews

    module = _migration("20261202_b5d9e3f72a14_covenant_tests.py")
    assert module.LEGACY_SUPERSEDED == ews.LEGACY_SUPERSEDED
    assert module.LEGACY_FACILITY == ews.LEGACY_FACILITY


def test_the_migration_chain_has_one_head() -> None:
    """Every migration descends from the last: two heads would leave `alembic upgrade head`
    ambiguous, and a missing file would stop the chain early."""
    script = ScriptDirectory.from_config(Config(str(BACKEND / "alembic.ini")))
    assert len(script.get_heads()) == 1, script.get_heads()


DOWNGRADES_THAT_DELETE_ITEMS = (
    "20261202_c6e8a1f94b27_watchlist.py",
    "20261202_b5d9e3f72a14_covenant_tests.py",
    "20261202_e7a3c5d91b26_screening.py",
    "20261202_d4f2b8e1a903_proposals_kyb_clear.py",
)


async def test_a_downgrade_ends_the_runs_whose_items_it_deletes(session: AsyncSession) -> None:
    """A downgrade that deletes the items of the actions it removes first ends their runs FAILED:
    a proposal run left AWAITING_APPROVAL with no item would hold its subject for good. Runs
    waiting on other actions are left alone."""
    import uuid

    from sqlalchemy import select, text

    from app.models import AgentRun, ApprovalItem
    from app.models.enums import ActionType, AgentRunStatus

    def waiting(action: str) -> tuple[AgentRun, ApprovalItem]:
        run = AgentRun(
            id=uuid.uuid4(),
            thread_id=f"downgrade:{uuid.uuid4()}",
            agent_name="proposal",
            status=AgentRunStatus.AWAITING_APPROVAL,
            trace=[],
            subject_key=f"downgrade-test:{uuid.uuid4()}",
        )
        item = ApprovalItem(
            agent_run_id=run.id,
            thread_id=run.thread_id,
            idempotency_key=f"{run.thread_id}:{action}",
            action_type=ActionType(action),
            proposed_payload={},
        )
        return run, item

    for name in DOWNGRADES_THAT_DELETE_ITEMS:
        module = _migration(name)
        try:
            removed, removed_item = waiting(module.REMOVED_ACTIONS[0])
            kept, kept_item = waiting("SEND_EMAIL")
            for run, item in ((removed, removed_item), (kept, kept_item)):
                session.add(run)
                await session.flush()
                session.add(item)
            await session.flush()
            await session.execute(text(module.end_runs_sql(module.REMOVED_ACTIONS)))
            rows = dict(
                (
                    await session.execute(
                        select(AgentRun.id, AgentRun.status).where(
                            AgentRun.id.in_([removed.id, kept.id])
                        )
                    )
                ).all()
            )
            assert rows == {
                removed.id: AgentRunStatus.FAILED,
                kept.id: AgentRunStatus.AWAITING_APPROVAL,
            }, name
            trace = await session.scalar(select(AgentRun.trace).where(AgentRun.id == removed.id))
            assert trace[-1]["type"] == "error" and trace[-1]["error"] == "MigrationDowngrade"
            assert trace[-1]["at"]
        finally:
            await session.rollback()


async def test_the_first_downgrade_ends_proposal_runs_waiting_on_a_task(
    session: AsyncSession,
) -> None:
    """The `proposal` agent is new in the batch and also proposes CREATE_TASK, an action the older
    code knows, so no action removal ends those runs. Downgrading past d4f2b8e1a903 ends every
    live proposal run (the older code has no graph to resume) and deletes its waiting items; a
    decided item and another agent's waiting task stay."""
    import uuid

    from sqlalchemy import select, text

    from app.models import AgentRun, ApprovalItem
    from app.models.enums import ActionType, AgentRunStatus, ApprovalStatus

    module = _migration("20261202_d4f2b8e1a903_proposals_kyb_clear.py")

    def run_with_task(
        agent: str, run_status: AgentRunStatus, item_status: ApprovalStatus
    ) -> tuple[AgentRun, ApprovalItem]:
        run = AgentRun(
            id=uuid.uuid4(),
            thread_id=f"downgrade:{uuid.uuid4()}",
            agent_name=agent,
            status=run_status,
            trace=[],
        )
        item = ApprovalItem(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            thread_id=run.thread_id,
            idempotency_key=f"{run.thread_id}:CREATE_TASK",
            action_type=ActionType.CREATE_TASK,
            status=item_status,
            proposed_payload={},
        )
        return run, item

    waiting = run_with_task("proposal", AgentRunStatus.AWAITING_APPROVAL, ApprovalStatus.PENDING)
    done = run_with_task("proposal", AgentRunStatus.COMPLETED, ApprovalStatus.APPROVED)
    other = run_with_task("ews", AgentRunStatus.AWAITING_APPROVAL, ApprovalStatus.PENDING)
    runs = [r for r, _ in (waiting, done, other)]
    items = [i for _, i in (waiting, done, other)]
    try:
        for run, item in (waiting, done, other):
            session.add(run)
            await session.flush()
            session.add(item)
        await session.flush()
        await session.execute(text(module.END_PROPOSAL_RUNS_SQL))
        await session.execute(text(module.DELETE_PROPOSAL_ITEMS_SQL))
        statuses = dict(
            (
                await session.execute(
                    select(AgentRun.id, AgentRun.status).where(
                        AgentRun.id.in_([r.id for r in runs])
                    )
                )
            ).all()
        )
        assert statuses == {
            waiting[0].id: AgentRunStatus.FAILED,
            done[0].id: AgentRunStatus.COMPLETED,
            other[0].id: AgentRunStatus.AWAITING_APPROVAL,
        }
        trace = await session.scalar(select(AgentRun.trace).where(AgentRun.id == waiting[0].id))
        assert trace[-1]["type"] == "error" and trace[-1]["error"] == "MigrationDowngrade"
        left = set(
            await session.scalars(
                select(ApprovalItem.id).where(ApprovalItem.id.in_([i.id for i in items]))
            )
        )
        assert left == {done[1].id, other[1].id}
    finally:
        await session.rollback()


def test_the_first_downgrade_runs_the_proposal_cleanup() -> None:
    source = (
        BACKEND / "migrations" / "versions" / "20261202_d4f2b8e1a903_proposals_kyb_clear.py"
    ).read_text()
    downgrade = source[source.index("def downgrade()") :]
    assert "op.execute(END_PROPOSAL_RUNS_SQL)" in downgrade
    assert "op.execute(DELETE_PROPOSAL_ITEMS_SQL)" in downgrade


async def test_a_covenant_downgrade_hands_new_form_breach_alerts_to_the_old_rule(
    session: AsyncSession,
) -> None:
    """Downgrading past b5d9e3f72a14: the earlier rule cites [facility, latest monthly snapshot]
    and matches open alerts by those ids, so an unresolved alert citing a covenant test is
    rewritten to that form (the old scan adopts it instead of raising a duplicate HIGH breach and
    a second escalation). Where the company has no monthly snapshot an OPEN one is closed as
    superseded and an INVESTIGATING one is left; a resolved one is left alone."""
    import uuid
    from datetime import date
    from decimal import Decimal

    from sqlalchemy import select, text

    from app.models import (
        Company,
        CovenantTest,
        EarlyWarningSignal,
        Facility,
        FinancialSnapshot,
    )
    from app.models.base import utcnow
    from app.models.enums import (
        CovenantTestStatus,
        EwsStatus,
        EwsTrigger,
        KybStatus,
        MsmeTier,
        PeriodType,
        Product,
        Severity,
    )

    module = _migration("20261202_b5d9e3f72a14_covenant_tests.py")
    snapshot = await session.scalar(
        select(FinancialSnapshot)
        .where(FinancialSnapshot.period_type == PeriodType.MONTHLY)
        .order_by(FinancialSnapshot.period_end.desc())
        .limit(1)
    )
    assert snapshot is not None
    with_snaps = snapshot.company_id
    latest = await session.scalar(
        select(FinancialSnapshot.id)
        .where(
            FinancialSnapshot.company_id == with_snaps,
            FinancialSnapshot.period_type == PeriodType.MONTHLY,
        )
        .order_by(FinancialSnapshot.period_end.desc())
        .limit(1)
    )
    bare = Company(
        id=uuid.uuid4(),
        legal_name="Downgrade Test Trading",
        cr_number=f"DG-{uuid.uuid4().hex[:12]}",
        country="BH",
        industry="Trading",
        tier=MsmeTier.SMALL,
        annual_turnover=Decimal("1000000"),
        currency="BHD",
        risk_rating=3,
        kyb_status=KybStatus.VERIFIED,
    )

    def facility(company_id: uuid.UUID) -> Facility:
        return Facility(
            id=uuid.uuid4(),
            company_id=company_id,
            product=Product.WORKING_CAPITAL,
            sanctioned_limit=Decimal("100000"),
            utilized_amount=Decimal("0"),
            rate_pct=Decimal("6"),
            start_date=date(2026, 1, 1),
            covenants=[],
        )

    def test_of(f: Facility) -> CovenantTest:
        return CovenantTest(
            id=uuid.uuid4(),
            facility_id=f.id,
            covenant_key=f"DSCR>=1.25:{uuid.uuid4().hex[:6]}",
            test_date=date(2026, 9, 30),
            metric="DSCR",
            operator=">=",
            threshold=Decimal("1.25"),
            value=Decimal("1.1"),
            status=CovenantTestStatus.BREACHED,
            tested_at=utcnow(),
        )

    def alert(company_id: uuid.UUID, ids: list[uuid.UUID], status: EwsStatus) -> EarlyWarningSignal:
        return EarlyWarningSignal(
            id=uuid.uuid4(),
            company_id=company_id,
            trigger=EwsTrigger.COVENANT_BREACH,
            severity=Severity.HIGH,
            status=status,
            metrics={"source_record_ids": [str(i) for i in ids]},
            detected_at=utcnow(),
        )

    f_snaps, f_bare = facility(with_snaps), facility(bare.id)
    t_snaps, t_bare = test_of(f_snaps), test_of(f_bare)
    open_new = alert(with_snaps, [f_snaps.id, t_snaps.id], EwsStatus.OPEN)
    investigating = alert(with_snaps, [f_snaps.id, t_snaps.id], EwsStatus.INVESTIGATING)
    resolved = alert(with_snaps, [f_snaps.id, t_snaps.id], EwsStatus.RESOLVED)
    bare_open = alert(bare.id, [f_bare.id, t_bare.id], EwsStatus.OPEN)
    bare_investigating = alert(bare.id, [f_bare.id, t_bare.id], EwsStatus.INVESTIGATING)
    ids = {
        "open_new": open_new.id,
        "investigating": investigating.id,
        "resolved": resolved.id,
        "bare_open": bare_open.id,
        "bare_investigating": bare_investigating.id,
    }
    old_form = [str(f_snaps.id), str(latest)]
    new_bare = [str(f_bare.id), str(t_bare.id)]
    new_snaps = [str(f_snaps.id), str(t_snaps.id)]
    try:
        session.add(bare)
        await session.flush()
        session.add_all([f_snaps, f_bare])
        await session.flush()
        session.add_all([t_snaps, t_bare])
        await session.flush()
        session.add_all([open_new, investigating, resolved, bare_open, bare_investigating])
        await session.flush()
        await session.execute(text(module.REWRITE_NEW_BREACHES))
        await session.execute(text(module.SUPERSEDE_NEW_BREACHES))
        session.expire_all()
        rows = {name: await session.get(EarlyWarningSignal, sig_id) for name, sig_id in ids.items()}
        got = {
            name: (row.status, row.metrics["source_record_ids"])
            for name, row in rows.items()
            if row is not None
        }
        assert got == {
            "open_new": (EwsStatus.OPEN, old_form),
            "investigating": (EwsStatus.INVESTIGATING, old_form),
            "resolved": (EwsStatus.RESOLVED, new_snaps),
            "bare_open": (EwsStatus.RESOLVED, new_bare),
            "bare_investigating": (EwsStatus.INVESTIGATING, new_bare),
        }
        closed = rows["bare_open"]
        assert closed is not None and closed.resolution_note == module.DOWNGRADE_NOTE
        assert closed.resolved_at is not None
    finally:
        await session.rollback()


def test_the_covenant_downgrade_rewrites_breaches_before_dropping_the_tests() -> None:
    source = (
        BACKEND / "migrations" / "versions" / "20261202_b5d9e3f72a14_covenant_tests.py"
    ).read_text()
    downgrade = source[source.index("def downgrade()") :]
    rewrite = downgrade.index("op.execute(REWRITE_NEW_BREACHES)")
    supersede = downgrade.index("op.execute(SUPERSEDE_NEW_BREACHES)")
    assert rewrite < supersede < downgrade.index('op.drop_table("covenant_tests")')


async def test_the_collateral_downgrade_ends_escalations_of_stale_valuation_alerts(
    session: AsyncSession,
) -> None:
    """Downgrading past a8c4e2f61d39 deletes the VALUATION_STALE alerts. A pending escalation
    naming only such alerts is deleted and its live run ended FAILED (approved under the old
    code it would open a review for an alert that is gone); one naming others too keeps them
    and loses the stale ids; a decided one and one naming other alerts are left alone."""
    import uuid

    from sqlalchemy import select, text

    from app.models import AgentRun, ApprovalItem, EarlyWarningSignal, Facility
    from app.models.base import utcnow
    from app.models.enums import (
        ActionType,
        AgentRunStatus,
        ApprovalStatus,
        EwsStatus,
        EwsTrigger,
        Severity,
    )

    module = _migration("20261202_a8c4e2f61d39_collateral.py")
    company_id = await session.scalar(select(Facility.company_id).limit(1))
    assert company_id is not None

    def alert(trigger: EwsTrigger) -> EarlyWarningSignal:
        return EarlyWarningSignal(
            id=uuid.uuid4(),
            company_id=company_id,
            trigger=trigger,
            severity=Severity.HIGH,
            status=EwsStatus.OPEN,
            metrics={"source_record_ids": [str(uuid.uuid4())]},
            detected_at=utcnow(),
        )

    stale, other = alert(EwsTrigger.VALUATION_STALE), alert(EwsTrigger.BOUNCED_CHEQUES)

    def escalation(
        signals: list[EarlyWarningSignal], item_status: ApprovalStatus = ApprovalStatus.PENDING
    ) -> tuple[AgentRun, ApprovalItem]:
        run = AgentRun(
            id=uuid.uuid4(),
            thread_id=f"downgrade:{uuid.uuid4()}",
            agent_name="ews_review",
            status=AgentRunStatus.AWAITING_APPROVAL
            if item_status == ApprovalStatus.PENDING
            else AgentRunStatus.COMPLETED,
            trace=[],
        )
        item = ApprovalItem(
            id=uuid.uuid4(),
            agent_run_id=run.id,
            thread_id=run.thread_id,
            idempotency_key=f"{run.thread_id}:escalate",
            action_type=ActionType.ESCALATE_EWS,
            status=item_status,
            proposed_payload={
                "company_id": str(company_id),
                "signal_ids": [str(s.id) for s in signals],
            },
        )
        return run, item

    only_stale = escalation([stale])
    mixed = escalation([other, stale])
    unrelated = escalation([other])
    decided = escalation([stale], ApprovalStatus.APPROVED)
    pairs = (only_stale, mixed, unrelated, decided)
    try:
        session.add_all([stale, other])
        await session.flush()
        for run, item in pairs:
            session.add(run)
            await session.flush()
            session.add(item)
        await session.flush()
        await session.execute(text(module.END_STALE_ESCALATION_RUNS))
        await session.execute(text(module.DELETE_STALE_ESCALATIONS))
        await session.execute(text(module.STRIP_STALE_SIGNAL_IDS))
        await session.execute(
            text("DELETE FROM early_warning_signals WHERE id = :id"), {"id": stale.id}
        )
        statuses = dict(
            (
                await session.execute(
                    select(AgentRun.id, AgentRun.status).where(
                        AgentRun.id.in_([r.id for r, _ in pairs])
                    )
                )
            ).all()
        )
        assert statuses == {
            only_stale[0].id: AgentRunStatus.FAILED,
            mixed[0].id: AgentRunStatus.AWAITING_APPROVAL,
            unrelated[0].id: AgentRunStatus.AWAITING_APPROVAL,
            decided[0].id: AgentRunStatus.COMPLETED,
        }
        trace = await session.scalar(select(AgentRun.trace).where(AgentRun.id == only_stale[0].id))
        assert trace[-1]["type"] == "error" and trace[-1]["error"] == "MigrationDowngrade"
        payloads = dict(
            (
                await session.execute(
                    select(ApprovalItem.id, ApprovalItem.proposed_payload).where(
                        ApprovalItem.id.in_([i.id for _, i in pairs])
                    )
                )
            ).all()
        )
        assert only_stale[1].id not in payloads
        assert payloads[mixed[1].id]["signal_ids"] == [str(other.id)]
        assert payloads[unrelated[1].id]["signal_ids"] == [str(other.id)]
        assert payloads[decided[1].id]["signal_ids"] == [str(stale.id)]
    finally:
        await session.rollback()


def test_the_collateral_downgrade_cleans_escalations_before_deleting_alerts() -> None:
    source = (
        BACKEND / "migrations" / "versions" / "20261202_a8c4e2f61d39_collateral.py"
    ).read_text()
    downgrade = source[source.index("def downgrade()") :]
    order = [
        downgrade.index(step)
        for step in (
            "op.execute(END_STALE_ESCALATION_RUNS)",
            "op.execute(DELETE_STALE_ESCALATIONS)",
            "op.execute(STRIP_STALE_SIGNAL_IDS)",
            "DELETE FROM early_warning_signals WHERE trigger = 'VALUATION_STALE'",
        )
    ]
    assert order == sorted(order)
