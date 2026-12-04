# API image for the one-command demo (docker compose --profile demo up). A demo shape, not a
# hardened deployment: see README "One-command demo".

# Python per pyproject.toml (requires-python >=3.12,<3.14; mypy and ruff target 3.12).
# Base images are pinned by digest, so a release's image is reproducible; Dependabot's docker
# entry moves the tag and the digest together (keep both python lines on the same one).

FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --home-dir /app --no-create-home app
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# pyproject.toml is where the app reads its version (`app/core/version.py`).
COPY pyproject.toml alembic.ini ./
COPY migrations ./migrations
COPY app ./app
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
# Production by default, so a released image run on its own refuses to start without a
# 32-character JWT_SECRET, never seeds the demo users, marks the session cookie Secure and sends
# HSTS (serve it over HTTPS). The compose demo sets development and COOKIE_SECURE=false.
# FORWARDED_ALLOW_IPS is left unset: docker-entrypoint.sh then trusts no proxy but this container.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ENVIRONMENT=production \
    COOKIE_SECURE=true
# The commit the image was built from, shown in /api/info; empty means not known. Last, so a new
# commit only rebuilds this layer.
ARG GIT_SHA=
ENV GIT_SHA=$GIT_SHA
USER app
EXPOSE 8000
ENTRYPOINT ["docker-entrypoint.sh"]
