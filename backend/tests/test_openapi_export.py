"""The committed OpenAPI document matches the backend code: a route or schema docstring (an
OpenAPI description) or a field changed without `npm run generate:api` fails here. That also
regenerates `frontend/src/api/schema.d.ts`, which is built from this file."""

import json
from pathlib import Path

from app.main import create_app

COMMITTED = Path(__file__).resolve().parents[2] / "frontend" / "openapi.json"


def test_frontend_openapi_json_matches_the_backend() -> None:
    exported = json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"
    assert exported == COMMITTED.read_text(), (
        "frontend/openapi.json is stale: run `npm run generate:api` from frontend/"
    )


def test_llm_usage_says_replayed_calls_count_for_nothing() -> None:
    schema = create_app().openapi()["components"]["schemas"]["LlmUsage"]
    assert "replay" in schema["description"]
