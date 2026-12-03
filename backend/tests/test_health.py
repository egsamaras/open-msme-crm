"""Liveness and readiness (SPEC 8.1): /api/health touches nothing, /api/ready checks the
database, the checkpointer and the migrations, and answers 503 with the failing check named."""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.agents import checkpointer
from app.api.routes import system
from app.db import migrations_state
from app.db.session import get_session
from app.main import create_app


async def test_health_needs_no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_database() -> None:
        raise AssertionError("liveness touched the database")

    async def no_session() -> AsyncIterator[None]:
        no_database()
        yield None

    monkeypatch.setattr(system, "get_engine", no_database)
    app = create_app()
    app.dependency_overrides[get_session] = no_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


async def test_ready_when_every_check_passes(client: AsyncClient) -> None:
    """The test session migrated to head and opened the checkpointer, as the lifespan does."""
    r = await client.get("/api/ready")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert set(body["checks"]) == {"database", "checkpointer", "migrations"}
    for check in body["checks"].values():
        assert check["ok"] is True and check["detail"] is None and check["ms"] >= 0


def _failed(body: dict[str, Any], name: str) -> dict[str, Any]:
    """The one failed check, which must be `name`."""
    assert body["status"] == "not_ready"
    checks: dict[str, dict[str, Any]] = body["checks"]
    assert {n for n, c in checks.items() if not c["ok"]} == {name}
    return checks[name]


async def test_ready_503_when_the_database_is_behind_the_code(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(migrations_state, "expected_heads", lambda: frozenset({"0000deadbeef"}))
    r = await client.get("/api/ready")
    assert r.status_code == 503
    detail = _failed(r.json(), "migrations")["detail"]
    assert detail.startswith("database at ") and detail.endswith(", code expects 0000deadbeef")


async def test_ready_503_names_a_database_never_migrated(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reachable, but with no revision table: a migrations problem, not a connection one."""
    monkeypatch.setattr(system, "VERSION_TABLE", "no_such_alembic_version")
    r = await client.get("/api/ready")
    assert r.status_code == 503
    detail = _failed(r.json(), "migrations")["detail"]
    assert detail.startswith("database at no revision, code expects ")


async def test_ready_503_when_the_checkpointer_is_not_opened(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def not_opened(wait_seconds: float = 2) -> None:
        raise checkpointer.CheckpointerNotOpened("Checkpointer not opened")

    monkeypatch.setattr(checkpointer, "ping", not_opened)
    r = await client.get("/api/ready")
    assert r.status_code == 503
    assert _failed(r.json(), "checkpointer")["detail"] == "not opened"


async def test_ready_503_when_a_check_times_out(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hangs() -> str | None:
        await asyncio.sleep(5)
        return None

    async def instant() -> str | None:
        return None

    monkeypatch.setattr(system, "READY_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setitem(system.READY_CHECKS, "database", hangs)
    # The others answer at once: the 50 ms budget is for the hanging check alone.
    monkeypatch.setitem(system.READY_CHECKS, "checkpointer", instant)
    monkeypatch.setitem(system.READY_CHECKS, "migrations", instant)
    r = await client.get("/api/ready")
    assert r.status_code == 503
    result = _failed(r.json(), "database")
    assert result["detail"] == "timed out"
    assert result["ms"] < 2000


async def test_a_failed_check_names_the_error_class_never_its_text(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A connection error's message can hold the DSN (user, password, host)."""

    async def refused() -> str | None:
        raise OSError("could not connect to postgresql://crm:crm@db:5432/crm")

    monkeypatch.setitem(system.READY_CHECKS, "database", refused)
    r = await client.get("/api/ready")
    assert r.status_code == 503
    assert _failed(r.json(), "database")["detail"] == "unreachable (OSError)"
    assert "crm:crm@" not in r.text and "postgresql://" not in r.text


async def test_a_failed_readiness_check_is_logged_at_the_default_level(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Docker, nginx and Kubernetes probes keep only the status code: the logs must say which
    check failed and why, at INFO (the default level), never the error's text."""

    async def refused() -> str | None:
        raise OSError("could not connect to postgresql://crm:crm@db:5432/crm")

    monkeypatch.setitem(system.READY_CHECKS, "database", refused)
    caplog.set_level(logging.INFO)
    r = await client.get("/api/ready")
    assert r.status_code == 503
    [failed] = [rec for rec in caplog.records if rec.getMessage() == "ready.failed"]
    assert failed.levelno == logging.WARNING
    assert failed.fields == {"failed": {"database": "unreachable (OSError)"}}  # type: ignore[attr-defined]
    [line] = [rec for rec in caplog.records if rec.name == "app.request"]
    assert line.levelno >= logging.INFO and line.fields["status"] == 503  # type: ignore[attr-defined]
    assert "crm:crm@" not in caplog.text and "postgresql://" not in caplog.text


async def test_a_successful_readiness_check_stays_out_of_the_default_level(
    client: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Probes call every few seconds: a ready answer is DEBUG only."""
    caplog.set_level(logging.DEBUG)
    assert (await client.get("/api/ready")).status_code == 200
    assert not [rec for rec in caplog.records if rec.getMessage() == "ready.failed"]
    [line] = [rec for rec in caplog.records if rec.name == "app.request"]
    assert line.levelno == logging.DEBUG


async def test_ready_needs_no_sign_in(client: AsyncClient) -> None:
    client.cookies.clear()
    assert (await client.get("/api/ready")).status_code == 200


def test_expected_heads_are_the_migration_heads() -> None:
    """One head: two would mean an unmerged branch in migrations/."""
    heads = migrations_state.expected_heads()
    assert len(heads) == 1 and all(heads)
