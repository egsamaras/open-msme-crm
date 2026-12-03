"""app.db.create: the DSN it hands asyncpg, and creating a missing database (SPEC 8.1)."""

import uuid

import asyncpg
import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy.engine import make_url

from app.core.config import plain_url
from app.db.create import ensure_database
from tests.conftest import TEST_DB


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("", ""),
        ("?ssl=require", "?sslmode=require"),
        ("?ssl=true", "?sslmode=require"),
        ("?ssl=verify-full", "?sslmode=verify-full"),
        ("?sslmode=disable&ssl=require", "?sslmode=disable"),
        # asyncpg-dialect arguments are not libpq keywords: psycopg would refuse the DSN.
        ("?prepared_statement_cache_size=0", ""),
        ("?command_timeout=30&ssl=require", "?sslmode=require"),
        (
            "?prepared_statement_cache_size=0&application_name=crm&sslrootcert=/ca.pem",
            "?application_name=crm&sslrootcert=%2Fca.pem",
        ),
    ],
)
def test_plain_url_gives_asyncpg_its_own_tls_parameter(query: str, expected: str) -> None:
    url = f"postgresql+asyncpg://u:p@db.example:5432/crm{query}"
    assert plain_url(url) == f"postgresql://u:p@db.example:5432/crm{expected}"
    assert plain_url(url, "postgres").startswith("postgresql://u:p@db.example:5432/postgres")
    conninfo_to_dict(plain_url(url))  # psycopg (the checkpointer) accepts it


async def test_ensure_database_creates_a_missing_database_once() -> None:
    url = make_url(TEST_DB).set(database=f"crm_create_{uuid.uuid4().hex[:8]}")
    target = url.render_as_string(hide_password=False)
    try:
        assert await ensure_database(target) is True
        assert await ensure_database(target) is False
    finally:
        admin = await asyncpg.connect(plain_url(target, "postgres"))
        try:
            await admin.execute(f'DROP DATABASE IF EXISTS "{url.database}"')
        finally:
            await admin.close()


async def test_ensure_database_leaves_an_existing_database_alone() -> None:
    assert await ensure_database(TEST_DB) is False
