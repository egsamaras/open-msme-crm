#!/bin/sh
# Demo container start: make sure DATABASE_URL's database exists, migrate, seed only if it has
# no users yet (so a restart keeps your changes; "Reset demo data" starts over), then serve.
set -eu
python -m app.db.create
alembic upgrade head
python -m app.db.seed --if-empty
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
