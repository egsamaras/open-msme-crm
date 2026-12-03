"""Security headers on every API response (`core/middleware.py`), and the docs under /api."""

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import get_settings
from app.core.middleware import DOCS_CSP, STRICT_CSP
from app.main import create_app

BASE = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "cross-origin-resource-policy": "same-origin",
}


@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("GET", "/api/health", 200),
        ("GET", "/api/no-such-route", 404),
        ("GET", "/api/auth/me", 401),
        ("POST", "/api/auth/login", 422),
    ],
)
async def test_every_answer_has_the_security_headers(
    client: AsyncClient, method: str, path: str, status: int
) -> None:
    r = await client.request(method, path)
    assert r.status_code == status
    for name, value in BASE.items():
        assert r.headers[name] == value, name
    assert r.headers["content-security-policy"] == STRICT_CSP
    assert "strict-transport-security" not in r.headers  # plain HTTP unless COOKIE_SECURE


async def test_the_api_docs_live_under_api_with_a_csp_that_lets_them_load(
    client: AsyncClient,
) -> None:
    for path in ("/api/docs", "/api/redoc"):
        r = await client.get(path)
        assert r.status_code == 200, path
        assert r.headers["content-security-policy"] == DOCS_CSP
        directives = dict(
            (d.split()[0], d.split()[1:]) for d in r.headers["content-security-policy"].split("; ")
        )
        # Swagger UI loads its bundle from jsDelivr; nothing else may run scripts.
        assert directives["script-src"] == ["'self'", "'unsafe-inline'", "https://cdn.jsdelivr.net"]
        assert directives["frame-ancestors"] == ["'none'"]
    r = await client.get("/api/openapi.json")
    assert r.status_code == 200 and r.json()["info"]["title"] == "Open MSME CRM"
    assert r.headers["content-security-policy"] == STRICT_CSP
    assert (await client.get("/docs")).status_code == 404


@pytest.mark.usefixtures("server_errors_answer_500")
async def test_a_500_and_a_cors_preflight_have_the_security_headers_too() -> None:
    """Starlette builds its own 500 outside every middleware; `RequestContextMiddleware` answers
    it instead, inside the headers. The CORS preflight is answered inside them too."""

    async def boom() -> None:
        raise RuntimeError("kaput")

    app = create_app()
    app.add_api_route("/api/test-boom", boom, methods=["GET"])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/test-boom")
        assert r.status_code == 500 and r.headers["x-request-id"]
        preflight = await c.options(
            "/api/health",
            headers={
                "Origin": get_settings().cors_origins[0],
                "Access-Control-Request-Method": "GET",
            },
        )
        assert preflight.status_code == 200 and preflight.headers["x-request-id"]
    for answer in (r, preflight):
        for name, value in BASE.items():
            assert answer.headers[name] == value, name
        assert answer.headers["content-security-policy"] == STRICT_CSP


@pytest.fixture
async def https_client() -> AsyncIterator[AsyncClient]:
    s = get_settings().model_copy(update={"cookie_secure": True})
    async with AsyncClient(transport=ASGITransport(app=create_app(s)), base_url="http://test") as c:
        yield c


async def test_hsts_only_behind_https(https_client: AsyncClient) -> None:
    r = await https_client.get("/api/health")
    assert r.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
