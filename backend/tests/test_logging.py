"""Structured logs and request ids (`core/logging.py`, `core/middleware.py`): what is logged, and
what never is. Behaviour only, never the exact line format."""

import asyncio
import contextlib
import json
import logging
import logging.config
import re
import sys
import uuid
from datetime import timedelta
from typing import Any

import pytest
from fastapi import BackgroundTasks, FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import runtime
from app.core.config import Settings, get_settings
from app.core.logging import (
    LOG_TEXT_CAP,
    LOG_TRACEBACK_CAP,
    QUIET_LOGGERS,
    JsonFormatter,
    TextFormatter,
    configure_job_logging,
    configure_logging,
    error_fields,
    request_context,
    safe_text,
)
from app.db.seed import sid
from app.db.session import get_sessionmaker
from app.main import create_app
from app.models import AgentRun, Document, User
from app.models.base import utcnow
from app.models.enums import AgentRunStatus
from tests.conftest import login, rendered_logs

PEARL = sid("company", "pearl-bay")
SQL_ERROR = (
    "(sqlalchemy.dialects.postgresql.asyncpg.IntegrityError) <class 'UniqueViolationError'>: "
    'duplicate key value violates unique constraint "uq_users_email"\n'
    "DETAIL:  Key (email)=(someone@demo.local) already exists.\n"
    "[SQL: INSERT INTO users (email, password_hash) VALUES ($1::VARCHAR, $2::VARCHAR)]\n"
    "[parameters: ('someone@demo.local', '$argon2id$v=19$m=65536$SECRET-HASH')]\n"
    "(Background on this error at: https://sqlalche.me/e/20/gkpj)"
)


def _record(msg: str = "hello", **kw: Any) -> logging.LogRecord:
    record = logging.LogRecord("app.test", logging.WARNING, __file__, 1, msg, None, kw.get("exc"))
    if "fields" in kw:
        record.fields = kw["fields"]
    return record


# ---------- safe_text and the formatters ----------


def test_safe_text_drops_sql_and_parameters_collapses_lines_and_caps() -> None:
    out = safe_text(SQL_ERROR)
    assert "duplicate key value" in out
    for leaked in ("SECRET-HASH", "someone@demo.local", "INSERT INTO", "[parameters", "DETAIL"):
        assert leaked not in out
    assert "\n" not in out
    assert len(safe_text("x" * 5000)) == LOG_TEXT_CAP
    assert safe_text("line one\n\n  line two") == "line one line two"
    assert error_fields(ValueError(SQL_ERROR))["error_type"] == "ValueError"
    assert "SECRET-HASH" not in error_fields(ValueError(SQL_ERROR))["error"]


def test_json_formatter_writes_one_parseable_line_with_request_id_and_fields() -> None:
    token = request_context.set({"request_id": "req-1", "user_id": None})
    try:
        try:
            raise RuntimeError("boom " + "y" * 20_000 + SQL_ERROR)
        except RuntimeError:
            line = JsonFormatter().format(
                _record("agent_run.failed", fields={"run_id": "r1"}, exc=sys.exc_info())
            )
    finally:
        request_context.reset(token)
    assert "\n" not in line
    out = json.loads(line)
    assert out["level"] == "WARNING" and out["msg"] == "agent_run.failed"
    assert out["logger"] == "app.test" and out["request_id"] == "req-1"
    assert out["run_id"] == "r1"
    assert len(out["exc"]) <= LOG_TRACEBACK_CAP and "RuntimeError" in out["exc"]
    assert "SECRET-HASH" not in line and "[parameters" not in line


def test_text_formatter_keeps_each_value_on_the_line() -> None:
    line = TextFormatter().format(_record("hi\nthere", fields={"note": "two words\nx", "n": 3}))
    assert "\n" not in line
    assert 'note="two words x"' in line and "n=3" in line and "hi there" in line


# ---------- request ids ----------


async def test_every_response_has_a_request_id(client: AsyncClient) -> None:
    r = await client.get("/api/health")
    assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])
    assert (await client.get("/api/nope")).headers["x-request-id"]


async def test_a_valid_incoming_request_id_is_kept_and_a_bad_one_replaced(
    client: AsyncClient,
) -> None:
    r = await client.get("/api/health", headers={"X-Request-ID": "edge-1234.abc_9"})
    assert r.headers["x-request-id"] == "edge-1234.abc_9"
    for bad in ("a" * 200, "has space", "semi;colon"):
        r = await client.get("/api/health", headers={"X-Request-ID": bad})
        assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"]), bad


def _requests(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [r.fields for r in caplog.records if r.name == "app.request"]  # type: ignore[attr-defined]


async def test_the_request_line_names_the_user_and_never_the_query_string(
    client: AsyncClient, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await login(client, "rm@demo.local")
    rm = await session.scalar(select(User).where(User.email == "rm@demo.local"))
    assert rm is not None
    caplog.clear()
    r = await client.get("/api/accounts", params={"q": "Gulf Spice Trading"})
    assert r.status_code == 200
    [line] = _requests(caplog)
    assert line["user_id"] == str(rm.id)
    assert line["path"] == "/api/accounts" and line["route"] == "/api/accounts"
    assert line["method"] == "GET" and line["status"] == 200 and isinstance(line["ms"], int)
    assert "Gulf" not in rendered_logs(caplog)
    client.cookies.clear()
    await client.get("/api/auth/session")
    assert _requests(caplog)[-1]["user_id"] is None


async def test_a_sign_in_names_the_new_user_on_its_own_request_line(
    client: AsyncClient, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rm = await session.scalar(select(User).where(User.email == "rm@demo.local"))
    assert rm is not None
    await login(client, "rm@demo.local")
    assert _requests(caplog)[-1]["user_id"] == str(rm.id)
    client.cookies.clear()
    caplog.clear()
    r = await client.post("/api/auth/dev-switch", json={"user_id": str(rm.id)})
    assert r.status_code == 200
    assert _requests(caplog)[-1]["user_id"] == str(rm.id)


async def test_health_probes_log_at_debug(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await client.get("/api/health")
    [record] = [r for r in caplog.records if r.name == "app.request"]
    assert record.levelno == logging.DEBUG


async def test_a_record_logged_during_a_request_carries_its_id(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The request id reaches records logged while the request runs (here the failed sign-in),
    through the contextvar the formatter reads."""
    seen: list[str | None] = []

    class Spy(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            ctx = request_context.get()
            seen.append(ctx and ctx["request_id"])

    spy = Spy()
    logging.getLogger("app.api.routes.auth").addHandler(spy)
    try:
        r = await client.post(
            "/api/auth/login",
            json={"email": "nobody@demo.local", "password": "x"},
            headers={"X-Request-ID": "trace-me-1"},
        )
    finally:
        logging.getLogger("app.api.routes.auth").removeHandler(spy)
    assert r.status_code == 401
    assert seen == ["trace-me-1"]


# ---------- agent runs ----------


def _events(caplog: pytest.LogCaptureFixture, run_id: str) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == runtime.__name__ and getattr(r, "fields", {}).get("run_id") == run_id
    ]


async def test_a_failed_run_logs_ids_and_a_capped_error_only(
    client: AsyncClient,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def broken() -> Any:
        raise RuntimeError("x" * 2000 + "SECRET-SENTINEL")

    monkeypatch.setattr(runtime, "get_llm", broken)
    run = await runtime.create_run(session, agent_name="briefing", user_id=None)
    run_id = run.id
    await session.commit()
    try:
        assert await runtime.execute(run_id, {"company_id": "x"}) == "FAILED"
        assert _events(caplog, str(run_id)) == ["agent_run.started", "agent_run.failed"]
        failed = next(r for r in caplog.records if r.getMessage() == "agent_run.failed")
        assert failed.levelno == logging.WARNING
        assert failed.fields["graph"] == "briefing"  # type: ignore[attr-defined]
        assert failed.fields["error_type"] == "RuntimeError"  # type: ignore[attr-defined]
        # The error field is capped: the sentinel past the first 2000 characters never shows.
        assert len(failed.fields["error"]) <= LOG_TEXT_CAP  # type: ignore[attr-defined]
        logs = rendered_logs(caplog)
        assert "xxxxxxxxxx" in logs  # the error field is rendered
        assert "SECRET-SENTINEL" not in logs
        session.expire_all()
        stored = await session.get(AgentRun, run_id)
        assert stored is not None
        assert len(stored.trace[-1]["message"]) <= 500
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_a_paused_run_logs_its_steps_and_never_the_document_text(
    client: AsyncClient, session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """A licence with no readable expiry waits for compliance (as in test_kyb); its text, with a
    sentinel in it, appears in no log record at any level."""
    caplog.set_level(logging.DEBUG)
    await login(client, "rm@demo.local")
    text = "TRADE LICENCE\nLegal name: SENTINEL-DOC-TEXT-7731\nExpiry date: 31 December 2027\n"
    r = await client.post(
        "/api/documents/upload",
        data={"company_id": str(PEARL), "doc_type": "TRADE_LICENSE"},
        files={"file": ("licence.txt", text.encode(), "text/plain")},
    )
    assert r.status_code == 202, r.text
    run_id = r.json()["id"]
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    try:
        assert run["status"] == "AWAITING_APPROVAL"
        assert _events(caplog, run_id) == ["agent_run.started", "agent_run.interrupted"]
        items = (await client.get("/api/approvals")).json()
        item = next(i for i in items if i["run"]["id"] == run_id)
        await login(client, "compliance@demo.local")
        r = await client.post(
            f"/api/approvals/{item['id']}/resolve", json={"decision": "REJECT", "note": "No"}
        )
        assert r.status_code == 200, r.text
        assert _events(caplog, run_id)[2:] == ["agent_run.resumed", "agent_run.rejected"]
        resumed = next(r for r in caplog.records if r.getMessage() == "agent_run.resumed")
        assert resumed.fields["decision"] == "REJECTED"  # type: ignore[attr-defined]
        assert "SENTINEL-DOC-TEXT" not in rendered_logs(caplog)
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == uuid.UUID(run_id)))
        await session.execute(
            delete(Document).where(Document.id == uuid.UUID(run["result"]["document_id"]))
        )
        await session.commit()


def test_log_settings_take_any_case() -> None:
    s = Settings(log_level="debug", log_format="JSON")  # type: ignore[arg-type]
    assert s.log_level == "DEBUG" and s.log_format == "json"


@pytest.mark.parametrize(
    ("level", "expected"),
    [("warn", "WARNING"), ("CRITICAL", "ERROR"), ("fatal", "ERROR"), ("trace", "DEBUG")],
)
def test_common_log_level_names_from_other_tools_map_to_the_nearest(
    level: str, expected: str
) -> None:
    assert Settings(log_level=level).log_level == expected  # type: ignore[arg-type]


def test_a_log_format_alias_maps_and_nonsense_is_still_refused() -> None:
    assert Settings(log_format="Console").log_format == "text"  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Settings(log_level="loud")  # type: ignore[arg-type]


# ---------- what the safe text keeps ----------


def test_a_chained_traceback_keeps_the_outer_exception_after_a_database_error() -> None:
    from sqlalchemy.exc import IntegrityError

    try:
        try:
            raise IntegrityError(
                "INSERT INTO users (email) VALUES ($1)", ("someone@demo.local",), Exception("dup")
            )
        except IntegrityError as inner:
            raise RuntimeError("outer failure in apply step") from inner
    except RuntimeError:
        line = JsonFormatter().format(_record("x", exc=sys.exc_info()))
    exc = json.loads(line)["exc"]
    assert "IntegrityError" in exc and "dup" in exc
    assert "The above exception was the direct cause" in exc
    assert "RuntimeError: outer failure in apply step" in exc
    assert "someone@demo.local" not in exc and "INSERT INTO" not in exc


class _Payload(BaseModel):
    reason: str
    target: uuid.UUID


def _validation_error() -> ValidationError:
    try:
        _Payload.model_validate(
            {"reason": "x" * 10, "target": "Dear Jane Doe, your passport X1234 expired"}
        )
    except ValidationError as e:
        return e
    raise AssertionError("expected a ValidationError")


def test_a_validation_error_never_logs_the_value_it_refused() -> None:
    e = _validation_error()
    fields = error_fields(e)
    assert fields["error_type"] == "ValidationError"
    assert "target: uuid_parsing" in fields["error"] and "_Payload" in fields["error"]
    assert "passport" not in fields["error"]
    # Through safe_text too (a traceback, a run trace): the value goes, its type stays.
    text = safe_text(str(e), 2000)
    assert "passport" not in text and "input_value=…" in text and "input_type=str" in text


# ---------- logger levels ----------


def test_provider_sdks_and_http_clients_stay_quiet_even_at_debug() -> None:
    try:
        configure_logging(Settings(log_level="DEBUG", log_format="text"))
        assert logging.getLogger().isEnabledFor(logging.DEBUG)
        names = ("anthropic._base_client", "openai._base_client", "httpx2", "httpx")
        # sse_starlette logs each streamed event (a run's trace events) at DEBUG.
        for name in (*names, "sse_starlette.sse"):
            lg = logging.getLogger(name)
            assert not lg.isEnabledFor(logging.INFO), name
            assert lg.isEnabledFor(logging.WARNING), name
        assert {"anthropic", "openai", "httpx2", "langsmith"} <= set(QUIET_LOGGERS)
    finally:
        configure_logging(get_settings())


def test_uvicorns_loggers_follow_the_log_level_both_ways() -> None:
    from uvicorn.config import LOGGING_CONFIG

    logging.config.dictConfig(LOGGING_CONFIG)  # what uvicorn does before importing the app
    try:
        configure_logging(Settings(log_level="WARNING", log_format="json"))
        for name in ("uvicorn", "uvicorn.error"):
            assert not logging.getLogger(name).isEnabledFor(logging.INFO), name
            assert logging.getLogger(name).isEnabledFor(logging.WARNING), name
        configure_logging(Settings(log_level="DEBUG", log_format="json"))
        assert logging.getLogger("uvicorn.error").isEnabledFor(logging.DEBUG)
        assert not logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO)
    finally:
        configure_logging(get_settings())


def test_quiet_loggers_follow_a_log_level_above_warning() -> None:
    try:
        configure_logging(Settings(log_level="ERROR", log_format="json", _env_file=None))
        for name in ("langchain_core", "httpx", "anthropic._base_client", "sse_starlette.sse"):
            lg = logging.getLogger(name)
            assert not lg.isEnabledFor(logging.WARNING), name
            assert lg.isEnabledFor(logging.ERROR), name
        assert not logging.getLogger("app.x").isEnabledFor(logging.WARNING)
    finally:
        configure_logging(get_settings())


def test_a_job_keeps_its_summary_whatever_the_log_level() -> None:
    job = logging.getLogger("app.jobs.test_job")
    try:
        configure_job_logging(Settings(log_level="WARNING"), job)
        assert not logging.getLogger("app.other").isEnabledFor(logging.INFO)
        assert job.isEnabledFor(logging.INFO) and not job.isEnabledFor(logging.DEBUG)
        configure_job_logging(Settings(log_level="DEBUG"), job)
        assert job.isEnabledFor(logging.DEBUG)
    finally:
        job.setLevel(logging.NOTSET)
        configure_logging(get_settings())


# ---------- the request line, and failures ----------


def _app_with(path: str, endpoint: Any, **kw: Any) -> FastAPI:
    app = create_app()
    app.add_api_route(path, endpoint, **kw)
    return app


async def test_the_request_line_times_the_response_not_its_background_work(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    order: list[str] = []
    line_seen = asyncio.Event()
    hold_s = 2.0

    async def slow() -> None:
        # Held until the request line is out (or `hold_s` passes, if the line were to wait for
        # this work): no wall-clock race between the two.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(line_seen.wait(), hold_s)
        order.append("background done")

    async def start(background: BackgroundTasks) -> dict[str, str]:
        background.add_task(slow)
        return {"ok": "yes"}

    class Order(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.name == "app.request":
                order.append("request line")
                line_seen.set()

    app = _app_with("/api/test-start", start, methods=["POST"], status_code=202)
    spy = Order()
    logging.getLogger("app.request").addHandler(spy)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            r = await c.post("/api/test-start")
    finally:
        logging.getLogger("app.request").removeHandler(spy)
    assert r.status_code == 202
    assert order == ["request line", "background done"]
    [line] = _requests(caplog)
    # Had the timer run on through the background work, it would show at least `hold_s`.
    assert line["status"] == 202 and line["ms"] < hold_s * 1000


async def test_a_crash_is_raised_into_the_test_after_its_500_and_log_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The suite's setting (`server_errors_fail_the_test`): a server error fails the test that
    caused it even when the test never looks at the status."""
    caplog.set_level(logging.DEBUG)

    async def boom() -> None:
        raise RuntimeError("kaput for the test")

    app = _app_with("/api/test-boom", boom, methods=["GET"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        with pytest.raises(RuntimeError, match="kaput for the test"):
            await c.get("/api/test-boom")
    [record] = [x for x in caplog.records if x.name == "app.request"]
    assert record.levelno == logging.ERROR and record.fields["status"] == 500  # type: ignore[attr-defined]


@pytest.mark.usefixtures("server_errors_answer_500")
async def test_an_unhandled_error_answers_500_with_the_request_id_and_logs_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def boom() -> None:
        raise RuntimeError("kaput in the handler")

    app = _app_with("/api/test-boom", boom, methods=["GET"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/test-boom", headers={"X-Request-ID": "boom-1"})
    assert r.status_code == 500
    assert r.headers["x-request-id"] == "boom-1"
    assert r.json() == {"detail": "Internal Server Error", "request_id": "boom-1"}
    [record] = [x for x in caplog.records if x.name == "app.request"]
    assert record.levelno == logging.ERROR and record.exc_info is not None
    assert record.fields["status"] == 500  # type: ignore[attr-defined]
    assert record.fields["error_type"] == "RuntimeError"  # type: ignore[attr-defined]
    # The traceback is logged while the request id is set, so its line carries the id.
    token = request_context.set({"request_id": "boom-1", "user_id": None})
    try:
        out = json.loads(JsonFormatter().format(record))
    finally:
        request_context.reset(token)
    assert out["request_id"] == "boom-1" and "kaput in the handler" in out["exc"]


@pytest.mark.usefixtures("server_errors_answer_500")
async def test_a_background_failure_after_the_response_is_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    async def fails() -> None:
        raise RuntimeError("background kaput")

    async def start(background: BackgroundTasks) -> dict[str, str]:
        background.add_task(fails)
        return {"ok": "yes"}

    app = _app_with("/api/test-bg-fail", start, methods=["POST"], status_code=202)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.post("/api/test-bg-fail")
    assert r.status_code == 202
    lines = [x for x in caplog.records if x.name == "app.request"]
    assert [x.levelno for x in lines] == [logging.INFO, logging.ERROR]
    assert lines[0].fields["status"] == 202  # type: ignore[attr-defined]
    assert lines[1].exc_info is not None and lines[1].getMessage().startswith("Background work")


# ---------- an agent run's end, as the database keeps it ----------


async def test_a_run_failed_elsewhere_while_it_ran_logs_failed_not_completed(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    async def swept_meanwhile(run_id: uuid.UUID, *_: Any) -> tuple[AgentRunStatus, None]:
        async with get_sessionmaker()() as s:  # the orphan sweep, as another process
            await s.execute(
                update(AgentRun).where(AgentRun.id == run_id).values(status=AgentRunStatus.FAILED)
            )
            await s.commit()
        return AgentRunStatus.COMPLETED, None

    monkeypatch.setattr(runtime, "_drive", swept_meanwhile)
    run_id = (await runtime.create_run(session, agent_name="briefing", user_id=None)).id
    await session.commit()
    try:
        assert await runtime.execute(run_id, {"company_id": "x"}) == AgentRunStatus.FAILED
        assert _events(caplog, str(run_id)) == ["agent_run.started", "agent_run.failed"]
        failed = next(r for r in caplog.records if r.getMessage() == "agent_run.failed")
        assert failed.fields["error_type"] == "AlreadyFailed"  # type: ignore[attr-defined]

        # A resume of the failed run is refused and logged as such, never as resumed.
        status = await runtime.resume(
            run_id, decision="APPROVED", payload={}, reviewer_id=uuid.uuid4()
        )
        assert status == AgentRunStatus.FAILED
        assert _events(caplog, str(run_id))[2:] == ["agent_run.resume_refused"]
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()


async def test_an_orphaned_run_is_logged_once_its_sweep_commits_never_on_a_rollback(
    session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    """`fail_stale_runs` inside a start that is then refused (a pause, "already proposed") is
    rolled back: the run is still RUNNING, so nothing may say it was failed."""
    caplog.set_level(logging.DEBUG)
    key = f"test-orphan:{uuid.uuid4()}"
    old = utcnow() - runtime.STALE_RUN_AFTER - timedelta(minutes=5)
    run = AgentRun(
        id=uuid.uuid4(),
        thread_id=f"proposal:{uuid.uuid4()}",
        agent_name="proposal",
        status=AgentRunStatus.RUNNING,
        subject_key=key,
        trace=[],
        created_at=old,
        updated_at=old,
    )
    run_id = run.id
    session.add(run)
    await session.commit()

    def orphaned() -> list[logging.LogRecord]:
        return [r for r in caplog.records if r.getMessage() == "agent_run.orphaned"]

    try:
        async with get_sessionmaker()() as s:
            assert await runtime.fail_stale_runs(s, subject_key=key) == [run_id]
            assert orphaned() == []  # not before the commit
            await s.rollback()  # the start was refused
            assert orphaned() == []
            await s.commit()  # a later commit of the same session logs nothing stale
        assert orphaned() == []
        session.expire_all()
        still = await session.get(AgentRun, run_id)
        assert still is not None and still.status == AgentRunStatus.RUNNING

        async with get_sessionmaker()() as s:
            assert await runtime.fail_stale_runs(s, subject_key=key) == [run_id]
            await s.commit()
        [line] = orphaned()
        assert line.fields["run_ids"] == [str(run_id)]  # type: ignore[attr-defined]
    finally:
        await session.execute(delete(AgentRun).where(AgentRun.id == run_id))
        await session.commit()
