"""The cron jobs as an operator runs them: `python -m app.jobs.<job>` writes its lines to stderr
as log lines (JSON here), nothing to stdout, and its summary shows whatever LOG_LEVEL is."""

import asyncio
import json
import logging
import os
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from app.db.session import get_sessionmaker
from app.jobs import renewals as renewals_job
from app.main import create_app
from app.models import AgentControl, AgentRun
from app.models.enums import AgentRunStatus
from tests.conftest import login

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
async def lift_pauses() -> AsyncIterator[None]:
    yield
    async with get_sessionmaker()() as s:
        await s.execute(update(AgentControl).values(paused=False))
        await s.commit()


async def _pause_everything() -> None:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        await login(c, "admin@demo.local")
        r = await c.post(
            "/api/agents/controls/pause",
            json={"agent_name": None, "reason": "Quarter-end freeze"},
        )
        assert r.status_code == 200, r.text


async def _run(module: str, **extra_env: str) -> tuple[int, str, str]:
    env = {**os.environ, "LOG_FORMAT": "json", "LOG_LEVEL": "WARNING", **extra_env}
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        module,
        cwd=BACKEND,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), 120)
    assert proc.returncode is not None
    return proc.returncode, out.decode(), err.decode()


@pytest.mark.parametrize(
    ("module", "starts_with"),
    [
        ("app.jobs.ews_scan", "Scan not started."),
        ("app.jobs.renewals", "Renewals job started nothing."),
    ],
)
async def test_a_paused_job_writes_one_json_error_line_to_stderr_and_exits_1(
    module: str, starts_with: str
) -> None:
    await _pause_everything()
    code, out, err = await _run(module)
    assert code == 1, err
    assert out == ""
    lines = [json.loads(line) for line in err.splitlines() if line.strip()]
    [line] = [x for x in lines if x["logger"] == module]
    assert line["level"] == "ERROR"
    assert line["msg"].startswith(starts_with) and "Quarter-end freeze" in line["msg"]
    assert "Quarter-end freeze" in line["reason"]


@pytest.mark.parametrize(
    ("module", "msg"),
    [("app.jobs.ews_scan", "Scan failed."), ("app.jobs.renewals", "Renewals job failed.")],
)
async def test_an_unexpected_failure_is_one_json_error_line_and_exit_1(
    module: str, msg: str
) -> None:
    """The database unreachable: a log line like any other, never Python's raw traceback."""
    nowhere = "crm:crm@127.0.0.1:9"  # the discard port: nothing listens there
    code, out, err = await _run(
        module,
        DATABASE_URL=f"postgresql+asyncpg://{nowhere}/crm_test",
        CHECKPOINT_DATABASE_URL=f"postgresql://{nowhere}/crm_test",
    )
    assert code == 1, err
    assert out == ""
    lines = [json.loads(line) for line in err.splitlines() if line.strip()]  # all JSON
    [line] = [x for x in lines if x["logger"] == module]
    assert line["level"] == "ERROR" and line["msg"] == msg
    assert line["error_type"] and "Traceback" in line["exc"]


async def _nothing(*_: Any) -> None:
    return None


@pytest.fixture
def renewals_main(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # Keep the test session's checkpointer and engine open: main() closes them on its way out.
    for name in ("open_checkpointer", "close_checkpointer", "dispose_engine"):
        monkeypatch.setattr(renewals_job, name, _nothing)
    caplog.set_level(logging.INFO, logger=renewals_job.__name__)


def _lines(caplog: pytest.LogCaptureFixture, level: int) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == renewals_job.__name__ and r.levelno == level
    ]


@pytest.mark.usefixtures("renewals_main")
async def test_the_renewals_job_logs_its_summary(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def done() -> tuple[int, int, list[AgentRun]]:
        return 2, 1, []

    monkeypatch.setattr(renewals_job, "run_job", done)
    await renewals_job.main()
    assert _lines(caplog, logging.INFO) == [
        "Renewals job: 2 task proposals waiting for approval, 1 skipped."
    ]
    assert _lines(caplog, logging.ERROR) == []


@pytest.mark.usefixtures("renewals_main")
async def test_the_renewals_job_logs_each_failed_run_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    company_id = uuid.uuid4()
    failed = AgentRun(
        id=uuid.uuid4(),
        agent_name="proposal",
        status=AgentRunStatus.FAILED,
        company_id=company_id,
        trace=[{"type": "error", "message": "Provider timed out."}],
    )

    async def done() -> tuple[int, int, list[AgentRun]]:
        return 0, 0, [failed]

    monkeypatch.setattr(renewals_job, "run_job", done)
    with pytest.raises(SystemExit) as exit_:
        await renewals_job.main()
    assert exit_.value.code == 1
    assert _lines(caplog, logging.INFO) == [
        "Renewals job: 0 task proposals waiting for approval, 0 skipped, 1 failed."
    ]
    assert _lines(caplog, logging.ERROR) == [
        f"Proposal {failed.id} (company {company_id}) FAILED. Provider timed out."
    ]
