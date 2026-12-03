"""CHANGELOG.md and .github/scripts/changelog_section.py, which the release workflow runs to get
the notes for a tag. A release must never fail on a parsing surprise, and the version in
backend/pyproject.toml must always have notes."""

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github" / "scripts" / "changelog_section.py"
VERSION = tomllib.loads((ROOT / "backend" / "pyproject.toml").read_text())["project"]["version"]


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("changelog_section", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


script = _load_script()

SAMPLE = """# Changelog

## [Unreleased]

Nothing yet.

## [1.2.0] - 2027-01-15

### Added

- A thing.

## [1.1.0]

- Older thing.

## [1.0.0] - 2026-12-03

## [0.9.0] - 2026-11-01

- Last one.

[Unreleased]: https://example.invalid/compare/v1.2.0...HEAD
[1.2.0]: https://example.invalid/releases/tag/v1.2.0
"""


def test_section_body_stops_at_the_next_heading() -> None:
    assert script.changelog_section(SAMPLE, "1.2.0") == "### Added\n\n- A thing."


def test_section_without_a_date_is_found() -> None:
    assert script.changelog_section(SAMPLE, "1.1.0") == "- Older thing."


def test_last_section_stops_at_the_link_references() -> None:
    assert script.changelog_section(SAMPLE, "0.9.0") == "- Last one."


def test_missing_or_empty_section_is_none() -> None:
    assert script.changelog_section(SAMPLE, "3.0.0") is None
    assert script.changelog_section(SAMPLE, "1.0.0") is None  # heading only


def test_version_dots_are_literal() -> None:
    # "1.2.0" as a pattern would also match "1x2y0".
    assert script.changelog_section("## [1x2y0]\n\n- no\n", "1.2.0") is None


def test_the_current_version_has_notes_and_links() -> None:
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    notes = script.changelog_section(text, VERSION)
    assert notes, f"CHANGELOG.md needs a non-empty ## [{VERSION}] section"
    assert "## [Unreleased]" in text
    assert f"[{VERSION}]: https://github.com/" in text
    assert f"compare/v{VERSION}...HEAD" in text


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False
    )


def test_cli_prints_the_notes_for_the_current_version() -> None:
    result = _run(VERSION)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == script.changelog_section(
        (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), VERSION
    )
    assert not result.stdout.startswith("## ")


def test_cli_fails_for_a_version_without_notes() -> None:
    result = _run("999.0.0")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "999.0.0" in result.stderr


def test_cli_refuses_a_bad_argument() -> None:
    assert _run().returncode == 2
    assert _run("v0.1.0").returncode == 2
    assert _run("0.1").returncode == 2
