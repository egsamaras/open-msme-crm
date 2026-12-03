"""Exit 0 only if every job of ci.yml passed for one commit; the release workflow runs it before
publishing anything.

    GH_TOKEN=... python .github/scripts/ci_passed.py OWNER/REPO SHA

The required checks are the job ids in .github/workflows/ci.yml as it is in that commit (a new
CI job is required at once, with nothing to keep in step). For each, the latest check run on the
commit must have completed with success. A job that is still running fails this too: wait for CI,
then re-run the release workflow. Stdlib only, plus the `gh` CLI that runners have.
"""

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CI = Path(__file__).resolve().parents[1] / "workflows" / "ci.yml"
_JOB = re.compile(r"^  ([A-Za-z0-9_-]+):\s*(?:#.*)?$")
_NAME = re.compile(r"^    name:\s*(.+?)\s*$")


def required_checks(ci_yml: str) -> list[str]:
    """The check-run names of ci.yml's jobs: each job's `name:` if it sets one, else its id.
    (A matrix job would add its values to the name; ci.yml has none.)"""
    names: list[str] = []
    in_jobs = False
    for line in ci_yml.splitlines():
        if not in_jobs:
            in_jobs = line.rstrip() == "jobs:"
            continue
        if line and not line.startswith(" ") and not line.startswith("#"):
            break  # the next top-level key
        if job := _JOB.match(line):
            names.append(job.group(1))
        elif (name := _NAME.match(line)) and names:
            names[-1] = name.group(1).strip("\"'")
    return names


def failures(required: list[str], runs: list[dict[str, Any]]) -> list[str]:
    """One line per required check that did not pass: missing, still running or not success.
    Only the latest run of each name counts (a re-run replaces a failed run)."""
    latest: dict[str, dict[str, Any]] = {}
    for run in runs:
        name = run.get("name")
        if not isinstance(name, str):
            continue
        if name not in latest or str(run.get("started_at") or "") >= str(
            latest[name].get("started_at") or ""
        ):
            latest[name] = run
    problems: list[str] = []
    for name in required:
        last = latest.get(name)
        if last is None:
            problems.append(f"{name}: no CI run for this commit")
        elif last.get("status") != "completed":
            problems.append(f"{name}: still {last.get('status')}; wait for CI, then re-run")
        elif last.get("conclusion") != "success":
            problems.append(f"{name}: {last.get('conclusion')}")
    return problems


def _check_runs(repo: str, sha: str) -> list[dict[str, Any]]:
    out = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
            "--jq",
            ".check_runs[] | {name, status, conclusion, started_at}",
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    repo, sha = argv[1], argv[2]
    required = required_checks(CI.read_text(encoding="utf-8"))
    if not required:
        print(f"::error::no jobs found in {CI}", file=sys.stderr)
        return 1
    problems = failures(required, _check_runs(repo, sha))
    for problem in problems:
        print(f"::error::CI for {sha[:12]}: {problem}", file=sys.stderr)
    if not problems:
        print(f"CI passed for {sha[:12]}: {', '.join(required)}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
