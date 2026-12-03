#!/bin/sh
# Container start: migrate, then serve. In development (the compose demo) it first creates
# DATABASE_URL's database if missing, and seeds the demo users and data only if there are no
# users yet (so a restart keeps your changes; "Reset demo data" starts over). Anywhere else it
# never seeds (the demo users share one known password) and creates no database: that step
# connects to the `postgres` maintenance database, which a managed Postgres role often may not
# use. CREATE_DATABASE=true or false overrides the create step either way.
set -eu
case "${CREATE_DATABASE:-}" in
    true | false) create_database=$CREATE_DATABASE ;;
    "") if [ "${ENVIRONMENT:-production}" = "development" ]; then create_database=true; else create_database=false; fi ;;
    *) echo "CREATE_DATABASE must be true or false, not '$CREATE_DATABASE'." >&2; exit 2 ;;
esac
if [ "$create_database" = true ]; then
    python -m app.db.create
fi
alembic upgrade head
if [ "${ENVIRONMENT:-production}" = "development" ]; then
    python -m app.db.seed --if-empty
else
    echo "ENVIRONMENT=${ENVIRONMENT:-production}: not seeding demo data."
fi
# The sign-in throttle and the audit trail use the client address. uvicorn takes it from
# X-Forwarded-For only when the direct peer is in FORWARDED_ALLOW_IPS, which defaults to this
# container itself (127.0.0.1,::1): run on its own, the image uses the real peer address, and no
# client can choose its own. Behind a proxy, set FORWARDED_ALLOW_IPS to that proxy's address or
# network, and make the proxy overwrite X-Forwarded-For, never append to it (frontend/nginx.conf
# sets it to $remote_addr). The compose demo sets it for nginx (docker-compose.yml).
exec uvicorn app.main:app --host 0.0.0.0 --port 8000 \
    --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1,::1}"
