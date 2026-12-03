"""Print the release notes for one version from CHANGELOG.md.

    python .github/scripts/changelog_section.py 0.1.0 > notes.md

Prints the body of the `## [0.1.0]` section (without its heading) and exits 0. Exits 1 if the
section is missing or empty, so a release never goes out without notes. Stdlib only: the release
workflow runs it with the runner's Python, and backend/tests/test_changelog.py imports it.
"""

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parents[2] / "CHANGELOG.md"
VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")
# The next section heading, or the link references at the foot of the file.
SECTION_END = re.compile(r"^(?:## |\[[^\]]+\]:\s)")


def changelog_section(text: str, version: str) -> str | None:
    """The body of `## [version]` (an optional ` - date` may follow), or None if the section is
    missing or has no text."""
    heading = re.compile(rf"^## \[{re.escape(version)}\](?: - \d{{4}}-\d{{2}}-\d{{2}})?\s*$")
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if heading.match(line)), None)
    if start is None:
        return None
    body: list[str] = []
    for line in lines[start + 1 :]:
        if SECTION_END.match(line):
            break
        body.append(line)
    notes = "\n".join(body).strip()
    return notes or None


def main(argv: list[str]) -> int:
    if len(argv) != 1 or not VERSION.fullmatch(argv[0]):
        print("usage: changelog_section.py X.Y.Z", file=sys.stderr)
        return 2
    notes = changelog_section(CHANGELOG.read_text(encoding="utf-8"), argv[0])
    if notes is None:
        print(f"CHANGELOG.md has no notes for [{argv[0]}]", file=sys.stderr)
        return 1
    print(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
