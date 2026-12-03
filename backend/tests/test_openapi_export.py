"""The committed OpenAPI document matches the backend code: a route or schema docstring (an
OpenAPI description) or a field changed without `npm run generate:api` fails here. That also
regenerates `frontend/src/api/schema.d.ts`, which is built from this file."""

import json
import os
import subprocess
import sys
from pathlib import Path

from app.main import OPENAPI_TAGS, create_app

BACKEND = Path(__file__).resolve().parents[1]
COMMITTED = BACKEND.parent / "frontend" / "openapi.json"


def test_frontend_openapi_json_matches_the_backend() -> None:
    exported = json.dumps(create_app().openapi(), indent=2, sort_keys=True) + "\n"
    assert exported == COMMITTED.read_text(), (
        "frontend/openapi.json is stale: run `npm run generate:api` from frontend/"
    )


def test_llm_usage_says_replayed_calls_count_for_nothing() -> None:
    schema = create_app().openapi()["components"]["schemas"]["LlmUsage"]
    assert "replay" in schema["description"]


def test_export_is_deterministic(tmp_path: Path) -> None:
    """The same code always gives the same bytes, whatever the hash seed (a schema built from a
    set would not), so the committed file only changes when the API does."""
    outputs = []
    for seed in ("1", "2"):
        out = tmp_path / f"openapi-{seed}.json"
        subprocess.run(
            [sys.executable, "-m", "app.export_openapi", str(out)],
            cwd=BACKEND,
            env={**os.environ, "PYTHONHASHSEED": seed},
            check=True,
            capture_output=True,
        )
        outputs.append(out.read_bytes())
    assert outputs[0] == outputs[1]


def test_every_tag_in_use_is_described_in_order() -> None:
    schema = create_app().openapi()
    used = {tag for path in schema["paths"].values() for op in path.values() for tag in op["tags"]}
    declared = [t["name"] for t in OPENAPI_TAGS]
    assert set(declared) == used and len(declared) == len(used)
    assert [t["name"] for t in schema["tags"]] == declared
    assert all(t["description"].strip() for t in OPENAPI_TAGS)


def test_key_routes_have_a_summary() -> None:
    paths = create_app().openapi()["paths"]
    for path, method in [
        ("/api/approvals/{approval_id}/resolve", "post"),
        ("/api/agent-runs/{run_id}/stream", "get"),
        ("/api/health", "get"),
        ("/api/ready", "get"),
        ("/api/accounts/{company_id}/proposals/watchlist", "post"),
        ("/api/agents/cam/{deal_id}", "post"),
    ]:
        assert paths[path][method].get("summary"), (method, path)
    stream = paths["/api/agent-runs/{run_id}/stream"]["get"]["responses"]["200"]
    assert set(stream["content"]) == {"text/event-stream"}
