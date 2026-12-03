# 0002. One Postgres, two drivers

- Status: Accepted
- SPEC: [2 Stack](../../SPEC.md#2-stack-pinned-majors), [3 LangGraph tables](../../SPEC.md#langgraph-tables)

## Context

The app uses async SQLAlchemy. The LangGraph checkpointer (`AsyncPostgresSaver`) needs psycopg 3
with autocommit and no prepared statements. Running a second database only for checkpoints would
make the demo and the tests heavier.

## Decision

One Postgres 16 database. The app talks to it through SQLAlchemy and asyncpg, in the `public`
schema. The checkpointer has its own psycopg 3 pool (`backend/app/agents/checkpointer.py`) and its
own `langgraph` schema. `open_checkpointer` creates the schema before the pool pins `search_path`
to it; the saver's `setup()` then creates its tables there. Alembic manages only `public`
(`backend/app/db/schema_filter.py`).

## Consequences

- One container to run and back up. A paused run and the data it will change sit in the same
  database.
- Two connection pools and two drivers. One setting serves both: `CHECKPOINT_DATABASE_URL`
  defaults to `DATABASE_URL` as a plain `postgresql://` URL and is set only to split them.
- Without the schema filter, Alembic autogenerate would propose dropping the checkpoint tables.
- The checkpoint and the app's tables are written in separate transactions, which is why
  appliers are idempotent and orphaned runs are swept (ADR 0008).
