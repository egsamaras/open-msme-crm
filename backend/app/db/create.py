"""Create the database named in DATABASE_URL if it doesn't exist yet. Touches nothing else.

    uv run python -m app.db.create

The Docker demo runs this before migrating, so it can live in its own database (crm_demo) next to
a developer's crm data in the same Postgres.
"""

import asyncio

import asyncpg
from sqlalchemy.engine import make_url

from app.core.config import get_settings


def plain_url(url: str, database: str | None = None) -> str:
    """The SQLAlchemy URL as a plain postgresql:// DSN for asyncpg, optionally for another db."""
    u = make_url(url).set(drivername="postgresql")
    if database is not None:
        u = u.set(database=database)
    return u.render_as_string(hide_password=False)


async def ensure_database(url: str) -> bool:
    """Create the URL's database if missing. Returns True when it was created."""
    name = make_url(url).database
    admin = await asyncpg.connect(plain_url(url, "postgres"))
    try:
        if await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            return False
        await admin.execute(f'CREATE DATABASE "{name}"')
        return True
    finally:
        await admin.close()


def main() -> int:
    url = get_settings().database_url
    created = asyncio.run(ensure_database(url))
    name = make_url(url).database
    print(f"Created database '{name}'." if created else f"Database '{name}' already exists.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
