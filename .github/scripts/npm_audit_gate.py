"""Fail on high or critical npm advisories, except the ones waived in .github/npm-audit-waivers.txt.
`npm audit` has no per-advisory ignore, and an `overrides` entry only helps when a fixed version
exists, so this is the waiver for an advisory with no fix yet.

    npm audit --omit=dev --audit-level=high --json > audit.json || true
    python .github/scripts/npm_audit_gate.py audit.json

Each waiver line is `GHSA-xxxx-xxxx-xxxx  YYYY-MM-DD  reason`: the advisory, the date to look at
it again, and why it is waived. A waiver past its date fails the check, so none outlives its
review. Exit 0 when nothing unwaived is high or critical; 1 otherwise, or if npm audit itself
failed (no report). Stdlib only: CI runs it with the runner's Python.
"""

import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any

WAIVERS = Path(__file__).resolve().parents[1] / "npm-audit-waivers.txt"
BLOCKING = frozenset({"high", "critical"})
_WAIVER = re.compile(r"^(GHSA(?:-[0-9a-z]{4}){3})\s+(\d{4}-\d{2}-\d{2})\s+(\S.*)$")
_GHSA = re.compile(r"GHSA(?:-[0-9a-z]{4}){3}")


def parse_waivers(text: str) -> dict[str, dt.date]:
    """GHSA id -> review date. Blank lines and `#` comments are skipped; any other line that is
    not `GHSA-id  date  reason` is an error, so a typo can't silently waive nothing."""
    waivers: dict[str, dt.date] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _WAIVER.match(line)
        if m is None:
            raise ValueError(f"waiver line {n}: expected 'GHSA-xxxx-xxxx-xxxx YYYY-MM-DD reason'")
        waivers[m.group(1)] = dt.date.fromisoformat(m.group(2))
    return waivers


def blocking_advisories(report: dict[str, Any]) -> dict[str, str]:
    """GHSA id -> 'package: title' for every high or critical advisory in an `npm audit --json`
    report (npm 7+). Raises ValueError if the report is an npm error, not an audit."""
    if "error" in report or not isinstance(report.get("vulnerabilities"), dict):
        raise ValueError(f"npm audit did not produce a report: {report.get('error', report)}")
    found: dict[str, str] = {}
    for package, vuln in report["vulnerabilities"].items():
        for via in vuln.get("via", []):
            # A string names another vulnerable package; that package's own entry lists it.
            if not isinstance(via, dict) or via.get("severity") not in BLOCKING:
                continue
            m = _GHSA.search(str(via.get("url", "")))
            advisory = m.group(0) if m else f"npm-{via.get('source', '?')}"
            found[advisory] = f"{via.get('name', package)}: {via.get('title', '')}"
    return found


def problems(report: dict[str, Any], waivers: dict[str, dt.date], today: dt.date) -> list[str]:
    out = [
        f"{advisory} ({what}) is high or critical and not waived"
        for advisory, what in sorted(blocking_advisories(report).items())
        if advisory not in waivers
    ]
    out += [
        f"the waiver for {advisory} was due for review on {due}: fix, renew or drop it"
        for advisory, due in sorted(waivers.items())
        if due < today
    ]
    return out


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    try:
        report = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
        waivers = parse_waivers(WAIVERS.read_text(encoding="utf-8"))
        found = problems(report, waivers, dt.datetime.now(dt.UTC).date())
    except (OSError, ValueError) as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    for problem in found:
        print(f"::error::npm audit: {problem}", file=sys.stderr)
    if not found:
        print(f"npm audit: no unwaived high or critical advisories ({len(waivers)} waived)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
