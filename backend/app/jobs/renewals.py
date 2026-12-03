"""Cron entry point for reviews and renewals due: `uv run python -m app.jobs.renewals`.

For every facility maturing within RENEWAL_WINDOW_DAYS and every annual credit review within
CREDIT_REVIEW_WINDOW_DAYS (overdue included) that nobody has asked a preparation task for yet, it
starts the proposal drafter, attributed to no user ("system"). Each run stops at its CREATE_TASK
approval, which the account's RM (or an admin) resolves in the app. Nothing renews: a renewal deal
and the credit decision stay with people. An item is asked for once: a second run starts nothing
for it. Not run by the seed or the demo reset.

Logs how many proposals it started and skipped (INFO). While the proposal drafter or every agent
is paused it starts nothing, logs why (ERROR) and exits with status 1; a run that fails is logged
(ERROR) and the job exits with status 1 too. Before starting, it ends runs a stopped process left
(`runtime.sweep_orphaned_runs`). Any other error (the database unreachable, say) is logged as
one ERROR line (`core/logging.run_cron_job`) and the job exits with status 1. Everything goes to
stderr as log lines (`core/logging.py`); the job's own lines stay at INFO whatever LOG_LEVEL is,
so the summary always shows.
"""

import logging
from typing import Any

from sqlalchemy import select

from app.agents import graphs, runtime  # noqa: F401  (graphs registers the graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer
from app.core.config import get_settings
from app.core.logging import run_cron_job
from app.db.session import dispose_engine, get_sessionmaker
from app.models import AgentRun, Company
from app.models.enums import ActionType, AgentRunStatus
from app.schemas.agents import PrepTaskRequest
from app.services import proposals, renewals
from app.services.agent_controls import AgentPaused
from app.services.wording import count

ACTOR = "renewals_job"
# Named, not __name__: run with `python -m` this module is `__main__`.
logger = logging.getLogger("app.jobs.renewals")


async def start_due(session: Any) -> tuple[list[tuple[AgentRun, dict[str, Any]]], int]:
    """Start a proposal for every due item not asked for yet. Returns the runs with their graph
    input, and how many items were skipped (asked for before, waiting, or no longer due)."""
    await runtime.ensure_can_start(session, proposals.AGENT)
    companies = list(await session.scalars(select(Company).order_by(Company.legal_name)))
    items = await renewals.due_items(session, companies, renewals.today_utc())
    started: list[tuple[AgentRun, dict[str, Any]]] = []
    skipped = 0
    for item in items:
        request = PrepTaskRequest(kind=item.kind, note=renewals.JOB_NOTE)
        run = await proposals.start_system(
            session,
            action=ActionType.CREATE_TASK,
            target_id=item.target_id,
            request=request,
            actor_agent=ACTOR,
        )
        if run is None:
            skipped += 1
            continue
        assert run.company_id is not None
        started.append(
            (
                run,
                proposals.graph_input(
                    ActionType.CREATE_TASK, item.target_id, run.company_id, request
                ),
            )
        )
    return started, skipped


def _error(run: AgentRun) -> str:
    error: dict[str, Any] = next((e for e in reversed(run.trace) if e.get("type") == "error"), {})
    return str(error.get("message") or error.get("error") or "No error recorded").rstrip(" .")


async def run_job() -> tuple[int, int, list[AgentRun]]:
    """Start and drive the proposals. Returns (waiting for approval, skipped, failed runs)."""
    async with get_sessionmaker()() as session:
        started, skipped = await start_due(session)
        await session.commit()
    ids = [run.id for run, _ in started]
    # The runs wait their turn as RUNNING: keep them touched so the orphan sweep
    # (`runtime.fail_stale_runs`) doesn't take a queued run for one a stopped process left.
    async with runtime.keep_alive(ids):
        for run, graph_input in started:
            await runtime.execute(run.id, graph_input)
    async with get_sessionmaker()() as session:
        runs: list[AgentRun] = []
        for batch in renewals.batches(ids):
            runs += await session.scalars(select(AgentRun).where(AgentRun.id.in_(batch)))
    waiting = sum(r.status == AgentRunStatus.AWAITING_APPROVAL for r in runs)
    # A run that ended COMPLETED proposed nothing (the item stopped being due while it started).
    skipped += sum(r.status == AgentRunStatus.COMPLETED for r in runs)
    failed = [r for r in runs if r.status == AgentRunStatus.FAILED]
    return waiting, skipped, failed


async def main() -> None:
    await open_checkpointer(get_settings().checkpoint_database_url)
    try:
        await runtime.sweep_orphaned_runs()
        try:
            waiting, skipped, failed = await run_job()
        except AgentPaused as e:
            logger.error(
                f"Renewals job started nothing. {e}.", extra={"fields": {"reason": str(e)}}
            )
            raise SystemExit(1) from e
        summary = (
            f"Renewals job: {count(waiting, 'task proposal')} waiting for approval, "
            f"{skipped} skipped"
        )
        logger.info(
            f"{summary}, {len(failed)} failed." if failed else f"{summary}.",
            extra={"fields": {"waiting": waiting, "skipped": skipped, "failed": len(failed)}},
        )
        for r in failed:
            logger.error(
                f"Proposal {r.id} (company {r.company_id}) FAILED. {_error(r)}.",
                extra={"fields": {"run_id": str(r.id), "company_id": str(r.company_id)}},
            )
        if failed:
            raise SystemExit(1)
    finally:
        await close_checkpointer()
        await dispose_engine()


if __name__ == "__main__":
    run_cron_job(main, get_settings(), logger, "Renewals job")
