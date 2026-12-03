"""The app's version, read from `pyproject.toml`: the one place it is set.

The project is never installed (`[tool.uv] package = false`), so `importlib.metadata` can't find
it. The Docker image copies `pyproject.toml` next to `app/` for this.
"""

import tomllib
from functools import lru_cache
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"
UNKNOWN = "0.0.0+unknown"


@lru_cache
def app_version() -> str:
    """`project.version` from `pyproject.toml`, or `UNKNOWN` if the file is missing."""
    try:
        data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return UNKNOWN
    return str(data["project"]["version"])
