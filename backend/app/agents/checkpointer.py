"""LangGraph checkpointer on Postgres, in its own `langgraph` schema (SPEC 3).

psycopg 3 (not asyncpg) with autocommit, no prepared statements and dict rows, as
langgraph-checkpoint-postgres requires. Opened once in the FastAPI lifespan.
"""

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg import AsyncConnection
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool

SCHEMA = "langgraph"


class CheckpointerNotOpened(RuntimeError):
    pass


_pool: AsyncConnectionPool[AsyncConnection[DictRow]] | None = None
_saver: AsyncPostgresSaver | None = None


async def open_checkpointer(conninfo: str) -> AsyncPostgresSaver:
    global _pool, _saver
    if _saver is not None:
        return _saver
    # Make sure the schema exists before the pool pins search_path to it.
    async with await AsyncConnection.connect(conninfo, autocommit=True) as conn:
        await conn.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
    pool: AsyncConnectionPool[AsyncConnection[DictRow]] = AsyncConnectionPool(
        conninfo,
        min_size=1,
        max_size=10,
        open=False,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "options": f"-c search_path={SCHEMA}",
        },
    )
    await pool.open()
    saver = AsyncPostgresSaver(pool)
    await saver.setup()
    _pool, _saver = pool, saver
    return saver


def get_checkpointer() -> AsyncPostgresSaver:
    if _saver is None:
        raise RuntimeError("Checkpointer not opened; it is opened in the FastAPI lifespan")
    return _saver


async def ping(wait_seconds: float = 2) -> None:
    """One `SELECT 1` through the pool (the readiness probe). Raises if the pool isn't open or
    no connection is free within `wait_seconds`."""
    if _pool is None:
        raise CheckpointerNotOpened("Checkpointer not opened; it is opened in the FastAPI lifespan")
    async with _pool.connection(timeout=wait_seconds) as conn:
        await conn.execute("SELECT 1")


async def clear_checkpoints() -> None:
    """Delete every saved thread (development demo reset only). Keeps `checkpoint_migrations`, so
    `setup()` doesn't try to re-create the tables."""
    if _pool is None:
        raise RuntimeError("Checkpointer not opened; it is opened in the FastAPI lifespan")
    async with _pool.connection() as conn:
        rows = await conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = %s"
            " AND tablename <> 'checkpoint_migrations'",
            (SCHEMA,),
        )
        tables = [f'{SCHEMA}."{r["tablename"]}"' for r in await rows.fetchall()]
        if tables:
            await conn.execute(f"TRUNCATE {', '.join(tables)}")


async def close_checkpointer() -> None:
    global _pool, _saver
    if _pool is not None:
        await _pool.close()
    _pool, _saver = None, None
