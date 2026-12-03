"""Cron entry point for the early-warning scan: `uv run python -m app.jobs.ews_scan`.

Runs the same graphs as the button, attributed to no user ("system"). Each flagged company's
review stops at its approval, which a person resolves later in the app. While the scan, the
early-warning review, the proposal drafter (watchlist entries) or every agent is paused (the kill
switch), it starts nothing, logs why (ERROR) and exits with status 1 so the scheduler shows the
skipped run. A scan that ends FAILED (a pause that lands after it started, or any error) also
exits with status 1, its error logged. The summary (INFO) counts as waiting only the child reviews
(and watchlist proposals, listed apart when there are any) that reached their approval; a child
run that failed (a blocking guard, a citation error, a provider error) is logged (ERROR) with its
error, and the job then exits with status 1 too, so no flagged company is left without a review
unseen. Before starting, it ends runs a stopped process left (`runtime.sweep_orphaned_runs`).
Any other error is logged as one ERROR line (`core/logging.run_cron_job`); status 1 too.
Everything goes to stderr as log lines (`core/logging.py`: text in development, JSON otherwise);
the job's own lines stay at INFO whatever LOG_LEVEL is, so the summary always shows.
"""

import logging
from typing import Any

from sqlalchemy import select

from app.agents import graphs, runtime  # noqa: F401  (graphs registers the graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer
from app.agents.graphs.ews import REVIEW, WATCH_AGENT, drive_scan, start_scan
from app.core.config import get_settings
from app.core.logging import run_cron_job
from app.db.session import dispose_engine, get_sessionmaker
from app.models import AgentRun
from app.models.enums import AgentRunStatus
from app.services.agent_controls import AgentPaused
from app.services.wording import count

# Named, not __name__: run with `python -m` this module is `__main__`.
logger = logging.getLogger("app.jobs.ews_scan")


def _error(run: AgentRun) -> str:
    error: dict[str, Any] = next((e for e in reversed(run.trace) if e.get("type") == "error"), {})
    return str(error.get("message") or error.get("error") or "No error recorded").rstrip(" .")


async def main() -> None:
    await open_checkpointer(get_settings().checkpoint_database_url)
    try:
        await runtime.sweep_orphaned_runs()
        async with get_sessionmaker()() as session:
            try:
                run = await start_scan(session, None)
            except AgentPaused as e:
                logger.error(f"Scan not started. {e}.", extra={"fields": {"reason": str(e)}})
                raise SystemExit(1) from e
            await session.commit()
        await drive_scan(run.id)
        async with get_sessionmaker()() as session:
            done = await session.get(AgentRun, run.id)
            assert done is not None
            result = done.result or {}
            children = list(
                await session.scalars(
                    select(AgentRun)
                    .where(AgentRun.parent_run_id == run.id)
                    .order_by(AgentRun.created_at, AgentRun.id)
                )
            )
        if done.status == AgentRunStatus.FAILED:
            logger.error(f"Scan FAILED. {_error(done)}.", extra={"fields": {"run_id": str(run.id)}})
            raise SystemExit(1)
        reviews = [c for c in children if c.agent_name == REVIEW]
        watch = [c for c in children if c.agent_name == WATCH_AGENT]
        waiting = sum(c.status == AgentRunStatus.AWAITING_APPROVAL for c in reviews)
        watch_waiting = sum(c.status == AgentRunStatus.AWAITING_APPROVAL for c in watch)
        failed = [c for c in children if c.status == AgentRunStatus.FAILED]
        listed = f"{count(watch_waiting, 'watchlist proposal')} and " if watch else ""
        summary = (
            f"Scan {done.status.value}: {count(result.get('signals_found', 0), 'signal')} found, "
            f"{result.get('new_signals', 0)} new, {result.get('raised_to_high', 0)} raised to "
            f"high, {listed}{count(waiting, 'review')} waiting for approval"
        )
        logger.info(
            f"{summary}, {len(failed)} failed." if failed else f"{summary}.",
            extra={
                "fields": {
                    "run_id": str(run.id),
                    "signals_found": result.get("signals_found", 0),
                    "new_signals": result.get("new_signals", 0),
                    "raised_to_high": result.get("raised_to_high", 0),
                    "waiting": waiting,
                    "watch_waiting": watch_waiting,
                    "failed": len(failed),
                }
            },
        )
        for c in failed:
            kind = "Review" if c.agent_name == REVIEW else "Watchlist proposal"
            logger.error(
                f"{kind} {c.id} (company {c.company_id}) FAILED. {_error(c)}.",
                extra={
                    "fields": {
                        "run_id": str(c.id),
                        "company_id": str(c.company_id),
                        "graph": c.agent_name,
                    }
                },
            )
        if failed:
            raise SystemExit(1)
    finally:
        await close_checkpointer()
        await dispose_engine()


if __name__ == "__main__":
    run_cron_job(main, get_settings(), logger, "Scan")
