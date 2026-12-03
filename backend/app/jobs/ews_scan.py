"""Cron entry point for the early-warning scan: `uv run python -m app.jobs.ews_scan`.

Runs the same graphs as the button, attributed to no user ("system"). Each flagged company's
review stops at its approval, which a person resolves later in the app. While the scan, the
early-warning review, the proposal drafter (watchlist entries) or every agent is paused (the kill
switch), it starts nothing, prints why and exits with status 1 so the scheduler shows the skipped
run. A scan that ends FAILED (a pause that lands after it started, or any error) also exits with
status 1, its error on stderr. The summary counts as waiting only the child reviews (and
watchlist proposals, listed apart when there are any) that reached their approval; a child run
that failed (a blocking guard, a citation error, a provider error) is listed on stderr with its
error, and the job then exits with status 1 too, so no flagged company is left without a review
unseen. Before starting, it ends runs a stopped process left (`runtime.sweep_orphaned_runs`).
"""

import asyncio
import sys
from typing import Any

from sqlalchemy import select

from app.agents import graphs, runtime  # noqa: F401  (graphs registers the graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer
from app.agents.graphs.ews import REVIEW, WATCH_AGENT, drive_scan, start_scan
from app.core.config import get_settings
from app.db.session import dispose_engine, get_sessionmaker
from app.models import AgentRun
from app.models.enums import AgentRunStatus
from app.services.agent_controls import AgentPaused
from app.services.wording import count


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
                print(f"Scan not started. {e}.", file=sys.stderr)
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
            print(f"Scan FAILED. {_error(done)}.", file=sys.stderr)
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
        print(f"{summary}, {len(failed)} failed." if failed else f"{summary}.")
        for c in failed:
            kind = "Review" if c.agent_name == REVIEW else "Watchlist proposal"
            print(f"{kind} {c.id} (company {c.company_id}) FAILED. {_error(c)}.", file=sys.stderr)
        if failed:
            raise SystemExit(1)
    finally:
        await close_checkpointer()
        await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
