import os

# Point everything at the test database before the app reads its settings.
TEST_DB = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+asyncpg://crm:crm@localhost:5432/crm_test"
)
os.environ["DATABASE_URL"] = TEST_DB
os.environ["CHECKPOINT_DATABASE_URL"] = TEST_DB.replace("+asyncpg", "")
os.environ["ENVIRONMENT"] = "development"
os.environ["LLM_PROVIDER"] = "mock"
os.environ["MOCK_LLM_LATENCY_MS"] = "0"  # never pace tests, whatever .env says
# The defaults the tests count on, whatever a developer's .env or shell says.
os.environ["LOGIN_THROTTLE_ENABLED"] = "true"
os.environ["LOGIN_MAX_FAILURES_PER_EMAIL"] = "5"
os.environ["LOGIN_MAX_FAILURES_PER_IP"] = "20"
os.environ["LOGIN_FAILURE_WINDOW_SECONDS"] = "900"
os.environ["LOGIN_LOCKOUT_SECONDS"] = "900"
os.environ["GIT_SHA"] = ""
os.environ["LOG_LEVEL"] = "INFO"
os.environ["LOG_FORMAT"] = "auto"

import asyncio  # noqa: E402
from collections.abc import AsyncIterator  # noqa: E402
from typing import Any  # noqa: E402

import pytest  # noqa: E402
from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from app.agents import graphs  # noqa: E402, F401  (registers agent graphs)
from app.agents.checkpointer import close_checkpointer, open_checkpointer  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.logging import JsonFormatter, TextFormatter  # noqa: E402
from app.core.middleware import RequestContextMiddleware  # noqa: E402
from app.db.seed import seed  # noqa: E402
from app.db.session import dispose_engine, get_sessionmaker  # noqa: E402
from app.main import create_app  # noqa: E402

get_settings.cache_clear()


@pytest.fixture(scope="session", autouse=True)
async def database() -> AsyncIterator[None]:
    """Fresh schema, real migrations, real seed — once per test session."""
    engine = create_async_engine(TEST_DB)
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
        await conn.execute(text("DROP SCHEMA IF EXISTS langgraph CASCADE"))
    await engine.dispose()

    cfg = Config(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
    cfg.attributes["database_url"] = TEST_DB
    # env.py calls asyncio.run(), which can't nest inside the test loop; run it in a thread.
    await asyncio.to_thread(command.upgrade, cfg, "head")

    async with get_sessionmaker()() as session:
        await seed(session)
    # ASGITransport doesn't run the app lifespan, so open the checkpointer here.
    await open_checkpointer(os.environ["CHECKPOINT_DATABASE_URL"])
    yield
    await close_checkpointer()
    await dispose_engine()


@pytest.fixture(autouse=True)
def server_errors_fail_the_test(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unhandled server error is raised into the test that caused it (after the JSON 500 and
    its log line), so a crash fails the test even where the test never checks the status. A
    test about the 500 itself uses `server_errors_answer_500`."""
    monkeypatch.setattr(RequestContextMiddleware, "raise_errors", True)


@pytest.fixture
def server_errors_answer_500(monkeypatch: pytest.MonkeyPatch) -> None:
    """The app's own behaviour: an unhandled error answers the JSON 500 and is not raised."""
    monkeypatch.setattr(RequestContextMiddleware, "raise_errors", False)


@pytest.fixture
async def session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as s:
        yield s


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://test") as c:
        yield c


async def login(client: AsyncClient, email: str, password: str = "demo1234") -> None:
    r = await client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text


def rendered_logs(caplog: pytest.LogCaptureFixture) -> str:
    """Every captured record as the app's formatters write it, fields included. `caplog.text`
    shows the message only, never the `fields` a JSON or text log line carries."""
    lines = []
    for record in caplog.records:
        lines += [JsonFormatter().format(record), TextFormatter().format(record)]
        fields = getattr(record, "fields", None)
        if fields is not None:
            lines.append(repr(fields))  # every field, those the text format leaves out too
    return "\n".join(lines)


def assert_guards_passed(run: dict[str, Any], *guards: str) -> None:
    """The run's LLM outputs went through exactly these output guards, and every one passed (so a
    mock answer never raises a guard warning)."""
    events = [e for e in run["trace"] if e["type"] == "guard"]
    assert {e["guard"] for e in events} == set(guards), events
    assert [e for e in events if not e["passed"]] == []
