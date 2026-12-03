"""One version, set in backend/pyproject.toml (SPEC 8.1): the app, its OpenAPI document and
/api/info report it, and the frontend's package.json agrees. GIT_SHA is shown in /api/info only,
never in the OpenAPI version (the committed openapi.json would change with each build)."""

import json
import tomllib
from collections.abc import Iterator
from pathlib import Path

import pytest
from httpx import AsyncClient
from pydantic import ValidationError

from app.core import version
from app.core.config import Settings, get_settings, settings_problems
from app.core.version import app_version
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT_VERSION = tomllib.loads((ROOT / "backend" / "pyproject.toml").read_text())["project"][
    "version"
]


@pytest.fixture
def git_sha() -> Iterator[None]:
    # Its own MonkeyPatch, so undoing it leaves the test's other patches alone.
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("GIT_SHA", " ABCDEF0123456789abcdef0123456789abcdef01 ")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def test_app_version_is_read_from_pyproject() -> None:
    assert version.PYPROJECT.is_file()
    assert app_version() == PYPROJECT_VERSION != version.UNKNOWN


def test_app_version_falls_back_when_pyproject_is_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(version, "PYPROJECT", tmp_path / "missing.toml")
    app_version.cache_clear()
    try:
        assert app_version() == version.UNKNOWN
    finally:
        monkeypatch.undo()
        app_version.cache_clear()
    assert app_version() == PYPROJECT_VERSION


def test_the_app_and_its_openapi_carry_the_version() -> None:
    app = create_app()
    assert app.version == PYPROJECT_VERSION
    assert app.openapi()["info"]["version"] == PYPROJECT_VERSION


def test_frontend_package_version_matches() -> None:
    package = json.loads((ROOT / "frontend" / "package.json").read_text())
    assert package["version"] == PYPROJECT_VERSION, (
        "frontend/package.json and backend/pyproject.toml must carry the same version"
    )


RELEASES = "bump it with the steps in CONTRIBUTING.md 'Releases'"


def test_uv_lock_carries_the_version() -> None:
    lock = tomllib.loads((ROOT / "backend" / "uv.lock").read_text())
    [project] = [
        p
        for p in lock["package"]
        if p["name"] == "open-msme-crm" and p.get("source") == {"virtual": "."}
    ]
    assert project["version"] == PYPROJECT_VERSION, f"backend/uv.lock is stale: {RELEASES}"


def test_package_lock_carries_the_version() -> None:
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text())
    assert lock["version"] == PYPROJECT_VERSION, f"frontend/package-lock.json: {RELEASES}"
    assert lock["packages"][""]["version"] == PYPROJECT_VERSION, (
        f"frontend/package-lock.json: {RELEASES}"
    )


def test_committed_openapi_carries_the_version() -> None:
    spec = json.loads((ROOT / "frontend" / "openapi.json").read_text())
    assert spec["info"]["version"] == PYPROJECT_VERSION, f"frontend/openapi.json: {RELEASES}"


async def test_info_shows_the_version_and_no_commit_by_default(client: AsyncClient) -> None:
    assert get_settings().git_sha is None
    info = (await client.get("/api/info")).json()
    assert info["version"] == PYPROJECT_VERSION
    assert info["git_sha"] is None


@pytest.mark.usefixtures("git_sha")
async def test_info_shows_the_commit_cut_to_12_characters(client: AsyncClient) -> None:
    info = (await client.get("/api/info")).json()
    assert info["git_sha"] == "abcdef012345"
    assert create_app().openapi()["info"]["version"] == PYPROJECT_VERSION


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_git_sha_means_unknown(value: str) -> None:
    assert Settings(git_sha=value, _env_file=None).git_sha is None  # type: ignore[call-arg]


@pytest.mark.parametrize("value", ["abc12", "not-a-commit-SECRET", "a" * 41, "abcdef0 1234"])
def test_invalid_git_sha_is_refused_without_echoing_it(value: str) -> None:
    with pytest.raises(ValidationError) as info:
        Settings(git_sha=value, _env_file=None)  # type: ignore[call-arg]
    assert settings_problems(info.value) == "GIT_SHA: GIT_SHA must be a hex commit id"
    assert value.strip() not in str(info.value)
