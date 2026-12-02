"""Real-model readiness: a misconfigured LLM is caught at startup, and a provider that can't be
built fails the run cleanly instead of leaving it RUNNING. No real model is ever called."""

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from pydantic import BaseModel, ValidationError

from app import main
from app.agents import llm, runtime
from app.core.config import Settings, SettingsError, get_settings, settings_problems
from app.db.seed import sid
from tests.conftest import login

FALCON = sid("company", "falcon-steel")


@pytest.fixture(autouse=True)
def _no_keys_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Settings tests below must see only what they pass in."""
    for name in ("ANTHROPIC_API_KEY", "LLM_BASE_URL", "OPENAI_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


# ---------- settings ----------


@pytest.mark.parametrize(
    ("values", "variable"),
    [
        ({"llm_provider": "anthropic"}, "ANTHROPIC_API_KEY"),
        ({"llm_provider": "anthropic", "anthropic_api_key": ""}, "ANTHROPIC_API_KEY"),
        ({"llm_provider": "openai_compatible"}, "LLM_BASE_URL"),
        ({"llm_provider": "openai_compatible", "llm_base_url": ""}, "LLM_BASE_URL"),
        # No LLM_MODEL: the Anthropic default name would reach the server and fail every run.
        (
            {"llm_provider": "openai_compatible", "llm_base_url": "http://127.0.0.1:1/v1"},
            "LLM_MODEL",
        ),
        (
            {"llm_provider": "anthropic", "anthropic_api_key": "test-key", "llm_model": " "},
            "LLM_MODEL",
        ),
    ],
)
def test_settings_name_the_missing_variable(values: dict[str, Any], variable: str) -> None:
    with pytest.raises(ValidationError, match=variable):
        _settings(**values)


def test_complete_llm_settings_are_accepted() -> None:
    assert _settings().llm_provider == "mock"
    assert _settings(llm_provider="mock", llm_model="").llm_model == ""  # mock needs no model
    assert _settings(llm_provider="anthropic", anthropic_api_key="test-key").anthropic_api_key
    s = _settings(
        llm_provider="openai_compatible", llm_base_url="http://127.0.0.1:1/v1", llm_model="m"
    )
    assert s.openai_api_key is None  # a local server needs no key


def test_openai_compatible_takes_llm_model_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_MODEL", "local-model")
    s = _settings(llm_provider="openai_compatible", llm_base_url="http://127.0.0.1:1/v1")
    assert s.llm_model == "local-model"
    # Anthropic alone falls back to the default model name.
    monkeypatch.delenv("LLM_MODEL")
    assert _settings(llm_provider="anthropic", anthropic_api_key="k").llm_model


# ---------- build_provider ----------


def test_build_provider_names_a_missing_setting() -> None:
    # model_copy skips the validators, so build_provider checks again.
    s = get_settings().model_copy(update={"llm_provider": "anthropic", "anthropic_api_key": None})
    with pytest.raises(llm.LLMConfigError, match="needs ANTHROPIC_API_KEY"):
        llm.build_provider(s)
    s = get_settings().model_copy(update={"llm_provider": "openai_compatible"})
    with pytest.raises(llm.LLMConfigError, match="needs LLM_BASE_URL"):
        llm.build_provider(s)


@pytest.mark.parametrize(
    ("update", "module", "package"),
    [
        (
            {"llm_provider": "anthropic", "anthropic_api_key": "test-key"},
            "langchain_anthropic",
            "langchain-anthropic",
        ),
        (
            {
                "llm_provider": "openai_compatible",
                "llm_base_url": "http://127.0.0.1:1/v1",
                "llm_model": "m",
            },
            "langchain_openai",
            "langchain-openai",
        ),
    ],
)
def test_build_provider_names_a_missing_package(
    monkeypatch: pytest.MonkeyPatch, update: dict[str, Any], module: str, package: str
) -> None:
    monkeypatch.setitem(sys.modules, module, None)  # makes `import module` raise ImportError
    with pytest.raises(llm.LLMConfigError, match=f"needs the {package} package"):
        llm.build_provider(get_settings().model_copy(update=update))


# ---------- boot check ----------


def test_boot_check_builds_the_mock_provider() -> None:
    assert isinstance(llm.check_llm_at_boot(), llm.MockProvider)


def test_boot_check_explains_a_constructor_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> llm.LLMProvider:
        raise ValueError("unknown model parameter")

    monkeypatch.setattr(llm, "get_llm", broken)
    with pytest.raises(llm.LLMConfigError, match="Could not set up LLM_PROVIDER=mock"):
        llm.check_llm_at_boot()


async def test_lifespan_stops_before_connecting_when_the_llm_is_misconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing_key() -> llm.LLMProvider:
        raise llm.LLMConfigError("LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY")

    opened: list[str] = []

    async def open_checkpointer(conninfo: str) -> None:
        opened.append(conninfo)

    monkeypatch.setattr(llm, "get_llm", missing_key)
    monkeypatch.setattr(main, "open_checkpointer", open_checkpointer)
    with pytest.raises(llm.LLMConfigError, match="ANTHROPIC_API_KEY"):
        async with main.lifespan(FastAPI()):
            pass  # pragma: no cover - never reached
    assert opened == []


# ---------- runs fail cleanly ----------


def _unbuildable() -> llm.LLMProvider:
    raise llm.LLMConfigError("LLM_PROVIDER=anthropic needs the langchain-anthropic package")


async def _start_demo(client: AsyncClient) -> str:
    await login(client, "rm@demo.local")
    r = await client.post(f"/api/dev/agents/demo-followup/{FALCON}")
    assert r.status_code == 202, r.text
    return str(r.json()["id"])


def _assert_failed_cleanly(run: dict[str, Any]) -> None:
    assert run["status"] == "FAILED"
    assert run["finished_at"] is not None
    last = run["trace"][-1]
    assert last["type"] == "error" and last["error"] == "LLMConfigError"
    assert "langchain-anthropic" in last["message"]


async def test_a_run_fails_with_an_error_event_when_the_provider_cannot_be_built(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime, "get_llm", _unbuildable)
    run_id = await _start_demo(client)
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    _assert_failed_cleanly(run)
    assert [e["type"] for e in run["trace"]] == ["error"]  # no node ran


async def test_a_resumed_run_fails_too_never_stuck_running(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = await _start_demo(client)
    items = (await client.get("/api/approvals")).json()
    item = next(i for i in items if i["run"]["id"] == run_id)
    monkeypatch.setattr(runtime, "get_llm", _unbuildable)
    r = await client.post(f"/api/approvals/{item['id']}/resolve", json={"decision": "APPROVE"})
    assert r.status_code == 200, r.text
    assert r.json()["run"]["status"] == "FAILED"
    run = (await client.get(f"/api/agent-runs/{run_id}")).json()
    _assert_failed_cleanly(run)
    assert [e["type"] for e in run["trace"][-2:]] == ["resume", "error"]


async def test_execute_fails_the_run_when_the_graph_cannot_be_compiled(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_graph(name: str) -> Any:
        raise KeyError(name)

    monkeypatch.setattr(runtime, "compiled_graph", no_graph)
    run = (await client.get(f"/api/agent-runs/{await _start_demo(client)}")).json()
    assert run["status"] == "FAILED" and run["trace"][-1]["error"] == "KeyError"


# ---------- /api/info ----------


async def test_info_reports_no_model_in_mock_mode(client: AsyncClient) -> None:
    info = (await client.get("/api/info")).json()
    assert info["llm_provider"] == "mock" and info["llm_model"] is None


async def test_info_reports_the_configured_model_for_a_real_provider(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "llm_provider", "anthropic")
    monkeypatch.setattr(get_settings(), "llm_model", "test-model-1")
    await login(client, "rm@demo.local")
    info = (await client.get("/api/info")).json()
    assert (info["llm_provider"], info["llm_model"]) == ("anthropic", "test-model-1")


async def test_info_gives_a_signed_out_caller_no_model_name(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "llm_provider", "anthropic")
    monkeypatch.setattr(get_settings(), "llm_model", "test-model-1")
    info = (await client.get("/api/info")).json()
    assert (info["llm_provider"], info["llm_model"]) == ("anthropic", None)


@pytest.mark.parametrize(
    ("model", "shown"),
    [
        ("/home/svc-crm/models/Qwen2.5-14B-Instruct", "Qwen2.5-14B-Instruct"),
        ("~/models/m/", "m"),
        ("C:\\Users\\svc\\models\\m", "m"),
        ("Qwen/Qwen2.5-7B-Instruct", "Qwen/Qwen2.5-7B-Instruct"),
    ],
)
async def test_info_never_shows_a_local_model_path(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, model: str, shown: str
) -> None:
    """vLLM names a model by the path it was loaded from: /api/info (and so the header badge)
    shows only its last part, as the scorecard does, even to a signed-in user."""
    monkeypatch.setattr(get_settings(), "llm_provider", "openai_compatible")
    monkeypatch.setattr(get_settings(), "llm_model", model)
    assert (await client.get("/api/info")).json()["llm_model"] is None  # signed out
    await login(client, "rm@demo.local")
    info = (await client.get("/api/info")).json()
    assert info["llm_model"] == shown
    assert "svc" not in info["llm_model"] and "home" not in info["llm_model"]


# ---------- a failed config check never prints a secret ----------

FAKE_KEY = "gw-key-SECRET42"
FAKE_JWT = "jwt-SECRET-0123456789abcdef0123456789abcdef"
FAKE_DB_PASSWORD = "dbpw-SECRET77"


def _leaky_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """openai_compatible without LLM_MODEL (a model validator error), with secrets beside it."""
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("OPENAI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.setenv("JWT_SECRET", FAKE_JWT)
    monkeypatch.setenv(
        "DATABASE_URL", f"postgresql+asyncpg://crm:{FAKE_DB_PASSWORD}@127.0.0.1:1/crm"
    )


def _no_secret(text: str) -> None:
    for secret in (FAKE_KEY, FAKE_JWT, FAKE_DB_PASSWORD, "SECRET"):
        assert secret not in text


def test_a_settings_validation_error_hides_its_input(monkeypatch: pytest.MonkeyPatch) -> None:
    _leaky_env(monkeypatch)
    with pytest.raises(ValidationError) as info:
        _settings()
    _no_secret(str(info.value))
    _no_secret(repr(info.value))
    assert "needs LLM_MODEL" in str(info.value)


def test_get_settings_raises_a_clean_settings_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _leaky_env(monkeypatch)
    get_settings.cache_clear()
    try:
        with pytest.raises(SettingsError) as info:
            get_settings()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    e = info.value
    assert str(e) == (
        "Invalid settings: LLM_PROVIDER=openai_compatible needs LLM_MODEL: set it to the name "
        "the server knows the model by"
    )
    assert e.__cause__ is None and e.__context__ is None  # no pydantic dump chained to it


def test_boot_check_names_the_problem_once_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _leaky_env(monkeypatch)
    get_settings.cache_clear()
    llm.get_llm.cache_clear()
    try:
        with pytest.raises(llm.LLMConfigError) as info:
            llm.check_llm_at_boot()
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
        llm.get_llm.cache_clear()
    e = info.value
    assert "needs LLM_MODEL" in str(e)
    _no_secret(str(e))
    assert e.__cause__ is None and e.__suppress_context__


def test_settings_problems_name_the_variable_not_the_value() -> None:
    with pytest.raises(ValidationError) as info:
        _settings(llm_max_tokens="lots-SECRET", mock_llm_latency_ms=-1)
    text = settings_problems(info.value)
    assert "LLM_MAX_TOKENS: Input should be a valid integer" in text
    assert "MOCK_LLM_LATENCY_MS:" in text
    _no_secret(text)


def test_boot_check_drops_a_constructor_validation_errors_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Quoting(BaseModel):
        api_key: int

    def constructor() -> llm.LLMProvider:
        Quoting.model_validate({"api_key": FAKE_KEY})
        raise AssertionError("unreachable")  # pragma: no cover

    monkeypatch.setattr(llm, "get_llm", constructor)
    with pytest.raises(llm.LLMConfigError, match="Could not set up LLM_PROVIDER=mock") as info:
        llm.check_llm_at_boot()
    _no_secret(str(info.value))
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_importing_the_app_with_bad_settings_prints_no_secret(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # What uvicorn would print: the app module is imported in a fresh process, away from any
    # .env file, with secrets in the environment and LLM_MODEL missing.
    backend = Path(__file__).resolve().parents[1]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LLM_", "OPENAI_", "ANTH"))}
    env.update(
        PYTHONPATH=str(backend),
        LLM_PROVIDER="openai_compatible",
        LLM_BASE_URL="http://127.0.0.1:1/v1",
        OPENAI_API_KEY=FAKE_KEY,
        ANTHROPIC_API_KEY=FAKE_KEY,
        JWT_SECRET=FAKE_JWT,
        DATABASE_URL=f"postgresql+asyncpg://crm:{FAKE_DB_PASSWORD}@127.0.0.1:1/crm",
    )
    done = subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0
    output = done.stdout + done.stderr
    assert "needs LLM_MODEL" in output and "SettingsError" in output
    assert "input_value" not in output and "ValidationError" not in output
    _no_secret(output)
