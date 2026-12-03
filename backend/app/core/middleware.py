"""Pure ASGI middlewares (not `BaseHTTPMiddleware`, which buffers and would hold back the SSE
trace stream): a request id and one log line per request, and the security headers."""

import json
import logging
import re
import time
import uuid
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.logging import error_fields, request_context

logger = logging.getLogger("app.request")

# An incoming X-Request-ID is kept only if it is short and plain, so it can't break a log line.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
# Probes call these every few seconds: a successful answer is logged at DEBUG, not INFO. A failed
# one (503 from /api/ready) is logged at INFO like any other request.
QUIET_PATHS = frozenset({"/api/health", "/api/ready"})


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            text = value.decode("latin-1")
            return text if _REQUEST_ID.fullmatch(text) else None
    return None


def _path(scope: Scope) -> str:
    """The path as sent (still percent-encoded, so one line), never the query string: a search
    can carry a customer's name."""
    raw = scope.get("raw_path")
    path = raw.decode("latin-1") if isinstance(raw, bytes) else str(scope.get("path", ""))
    return path.split("?", 1)[0]


class RequestContextMiddleware:
    """Gives each request an id (a valid incoming `X-Request-ID`, else a new one), returns it as
    `X-Request-ID`, and logs one `app.request` line when the response's last body message goes
    out: method, path, route template, status, milliseconds and the signed-in user's id. So the
    time is the request's own, never the background tasks (agent runs) Starlette runs after the
    response inside the same call. An SSE stream logs when it ends.

    An unhandled exception is logged here at ERROR with its traceback, while the request id is
    still set, and is not raised further: before the response started, this sends a JSON 500
    carrying the id (Starlette's own 500 would be built outside every middleware, with no id and
    no security headers); after, there is nothing left to send.

    `raise_errors` (the backend tests set it, `tests/conftest.py`) raises it further after the
    500 and the log line, as Starlette's own error handler does: a test client then fails the
    test that crashed the server, whether or not it checks the status. Off in the app, where the
    server would only log the same traceback a second time."""

    raise_errors = False

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        ctx: dict[str, Any] = {"request_id": request_id, "user_id": None}
        token = request_context.set(ctx)
        started = time.perf_counter()
        status: int | None = None
        logged = False

        async def send_with_id(message: Message) -> None:
            nonlocal status, logged
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append("x-request-id", request_id)
            await send(message)
            if (
                message["type"] == "http.response.body"
                and not message.get("more_body", False)
                and not logged
            ):
                logged = True
                self._log(scope, ctx, status or 500, started, {})

        try:
            await self.app(scope, receive, send_with_id)
        except Exception as e:
            if status is None:
                await self._send_500(send, request_id)
                status = 500
            elif logged:
                # The response went out whole; a background task failed after it.
                logger.error(
                    "Background work after %s %s failed",
                    scope.get("method"),
                    _path(scope),
                    exc_info=True,
                    extra={"fields": error_fields(e), "text_fields": ()},
                )
                if self.raise_errors:
                    raise
                return
            logged = True
            self._log(scope, ctx, status, started, error_fields(e), exc_info=True)
            if self.raise_errors:
                raise
        else:
            if not logged:  # the app returned without finishing its response
                self._log(scope, ctx, status or 500, started, {})
        finally:
            request_context.reset(token)

    @staticmethod
    async def _send_500(send: Send, request_id: str) -> None:
        body = json.dumps({"detail": "Internal Server Error", "request_id": request_id}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 500,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"x-request-id", request_id.encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    def _log(
        scope: Scope,
        ctx: dict[str, Any],
        status: int,
        started: float,
        extra: dict[str, str],
        *,
        exc_info: bool = False,
    ) -> None:
        path = _path(scope)
        ms = int((time.perf_counter() - started) * 1000)
        route = scope.get("route")
        fields = {
            "method": scope.get("method"),
            "path": path,
            "route": getattr(route, "path_format", None),
            "status": status,
            "ms": ms,
            "user_id": ctx.get("user_id"),
            **extra,
        }
        if extra:
            level = logging.ERROR
        elif path in QUIET_PATHS and status < 400:
            level = logging.DEBUG
        else:
            level = logging.INFO
        logger.log(
            level,
            "%s %s %s %dms",
            fields["method"],
            path,
            status,
            ms,
            # The text format shows the rest on the line already, in the message.
            extra={"fields": fields, "text_fields": ("user_id", *extra)},
            exc_info=exc_info,
        )


# The API answers JSON: nothing in a response may load, run or frame anything.
STRICT_CSP = "default-src 'none'; frame-ancestors 'none'"
# The Swagger UI and ReDoc pages load their scripts and styles from cdn.jsdelivr.net and run an
# inline bootstrap script; ReDoc also loads Google Fonts and its logo, and starts a worker from a
# blob. Checked in a browser: no violations on either page.
DOCS_CSP = (
    "default-src 'none'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
    "worker-src blob:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'"
)
HSTS = "max-age=31536000; includeSubDomains"


class SecurityHeadersMiddleware:
    """Adds the security headers to every response that does not set them itself: no sniffing,
    no referrer, no framing, a CSP (relaxed only on the API docs pages) and, behind HTTPS
    (`COOKIE_SECURE=true`), HSTS."""

    def __init__(self, app: ASGIApp, *, hsts: bool, docs_paths: frozenset[str]) -> None:
        self.app = app
        self.docs_paths = docs_paths
        self.base: list[tuple[str, str]] = [
            ("x-content-type-options", "nosniff"),
            ("referrer-policy", "no-referrer"),
            ("x-frame-options", "DENY"),
            ("cross-origin-resource-policy", "same-origin"),
        ]
        if hsts:
            self.base.append(("strict-transport-security", HSTS))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        csp = DOCS_CSP if scope.get("path") in self.docs_paths else STRICT_CSP

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in [*self.base, ("content-security-policy", csp)]:
                    if name not in headers:
                        headers.append(name, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)
