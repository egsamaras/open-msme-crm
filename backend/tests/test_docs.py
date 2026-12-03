"""The repository's Markdown docs: relative links and their anchors resolve, the decision records
follow their template, the architecture diagrams name the real code (middleware order, the
proposal graph's nodes), and the security policy sends reports to GitHub, never to an email."""

import re
from pathlib import Path

import pytest

from app.agents.graphs import proposal
from app.main import create_app

ROOT = Path(__file__).resolve().parents[2]
ADR_DIR = ROOT / "docs" / "adr"
ARCHITECTURE = ROOT / "docs" / "architecture.md"

FENCE = re.compile(r"^(```|~~~).*?^\1\s*$", re.M | re.S)
LINK = re.compile(r"\]\(([^)\s]+)\)")
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.M)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MERMAID = re.compile(r"^```mermaid\n(.*?)^```", re.M | re.S)
DIAGRAM_TYPES = ("flowchart", "graph", "sequenceDiagram")


def _docs() -> list[Path]:
    """Every Markdown file people read on GitHub: the top level and `docs/`."""
    return sorted([*ROOT.glob("*.md"), *(ROOT / "docs").rglob("*.md")])


def _prose(text: str) -> str:
    return FENCE.sub("", text)


def github_slug(heading: str) -> str:
    """The anchor GitHub gives a heading: link text kept, then lower case, punctuation dropped
    (hyphens and underscores kept) and spaces turned into hyphens."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    text = re.sub(r"[^\w\- ]", "", text.lower())
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    out: set[str] = set()
    for _, title in HEADING.findall(_prose(path.read_text(encoding="utf-8"))):
        slug = github_slug(title)
        n = seen.get(slug, 0)
        out.add(slug if n == 0 else f"{slug}-{n}")
        seen[slug] = n + 1
    return out


def test_github_slug_matches_the_real_anchors() -> None:
    assert github_slug("4.1 Guardrails (all agents)") == "41-guardrails-all-agents"
    assert github_slug("2. Stack (pinned majors)") == "2-stack-pinned-majors"
    assert github_slug("8.1 Operations") == "81-operations"
    assert github_slug("Just want to see it? One command.") == "just-want-to-see-it-one-command"


def test_the_contributor_docs_exist() -> None:
    for name in ("CONTRIBUTING.md", "SECURITY.md", "CHANGELOG.md", "docs/architecture.md"):
        assert (ROOT / name).is_file(), name
    assert (ADR_DIR / "README.md").is_file()


@pytest.mark.parametrize("doc", _docs(), ids=lambda p: str(p.relative_to(ROOT)))
def test_relative_links_and_anchors_resolve(doc: Path) -> None:
    broken = []
    for target in LINK.findall(_prose(doc.read_text(encoding="utf-8"))):
        if re.match(r"[a-z]+:", target):  # http(s), mailto: checked elsewhere
            continue
        file_part, _, anchor = target.partition("#")
        dest = (doc.parent / file_part).resolve() if file_part else doc
        if not dest.exists():
            broken.append(f"{target}: no such file")
        elif anchor and dest.suffix == ".md" and anchor not in anchors(dest):
            broken.append(f"{target}: no heading with that anchor")
    assert not broken, f"{doc.relative_to(ROOT)}: {broken}"


def test_the_readme_links_every_contributor_doc() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for target in (
        "CONTRIBUTING.md",
        "SECURITY.md",
        "docs/architecture.md",
        "docs/adr/README.md",
        "CHANGELOG.md",
    ):
        assert f"]({target})" in readme, target


def test_the_security_policy_uses_private_reporting_and_no_email() -> None:
    policy = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    assert "/security/advisories/new" in policy
    assert "Report a vulnerability" in policy
    for name in ("SECURITY.md", "CONTRIBUTING.md", "docs/architecture.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert not EMAIL.findall(text), name
        assert "mailto:" not in text, name
    for adr in ADR_DIR.glob("*.md"):
        assert not EMAIL.findall(adr.read_text(encoding="utf-8")), adr.name


def _records() -> list[Path]:
    return sorted(ADR_DIR.glob("[0-9][0-9][0-9][0-9]-*.md"))


def test_decision_records_are_numbered_in_order_and_indexed() -> None:
    records = _records()
    assert len(records) >= 8
    numbers = [int(p.name[:4]) for p in records]
    assert numbers == list(range(1, len(records) + 1))
    index = (ADR_DIR / "README.md").read_text(encoding="utf-8")
    for p in records:
        assert f"]({p.name})" in index, p.name


@pytest.mark.parametrize("record", _records(), ids=lambda p: p.name)
def test_each_decision_record_follows_the_template(record: Path) -> None:
    text = record.read_text(encoding="utf-8")
    first = text.splitlines()[0]
    assert first.startswith(f"# {record.name[:4]}. "), first
    assert re.search(r"^- Status: (Proposed|Accepted|Replaced by \d{4})$", text, re.M)
    assert re.search(r"^- SPEC: .*\]\(\.\./\.\./SPEC\.md#[\w-]+\)", text, re.M)
    headings = [h for _, h in HEADING.findall(text)][1:]
    assert headings == ["Context", "Decision", "Consequences"]


def _diagrams() -> list[str]:
    return MERMAID.findall(ARCHITECTURE.read_text(encoding="utf-8"))


def test_the_architecture_page_has_four_diagrams() -> None:
    diagrams = _diagrams()
    assert len(diagrams) == 4
    for d in diagrams:
        assert d.split(None, 1)[0] in DIAGRAM_TYPES, d[:40]
        if d.startswith(("flowchart", "graph")):
            # A lower-case `end` as a flowchart node breaks Mermaid's parser.
            assert not re.search(r"(^|\s|>)end(\s|$|\(|\[)", d), "name it something else"


def test_the_request_diagram_shows_the_middlewares_in_order() -> None:
    """Outermost first, as `app.user_middleware` lists them."""
    names = [m.cls.__name__ for m in create_app().user_middleware]
    request = _diagrams()[0]
    positions = [request.index(n) for n in names]
    assert positions == sorted(positions), names


def test_the_proposal_diagram_names_the_real_nodes() -> None:
    nodes = set(proposal.build().nodes)
    fixed = {n for n in nodes if not n.startswith(("propose_", "await_", "apply_"))}
    assert fixed == {"record_request", "gather_evidence", "draft_rationale", "summarise"}
    diagram = next(d for d in _diagrams() if "record_request" in d)
    for node in fixed:
        assert node in diagram, node
    for prefix in ("propose_", "await_", "apply_"):
        assert any(n.startswith(prefix) for n in nodes)
        assert f"{prefix}*" in diagram


def test_the_docs_never_call_the_checks_merge_blocking_while_main_has_no_ruleset() -> None:
    """No check is required on `main`, so a red check does not stop a merge by itself."""
    for name in ("CONTRIBUTING.md", "CLAUDE.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8").lower()
        for phrase in ("block a merge", "blocks a merge", "both block", "block merging"):
            assert phrase not in text, f"{name}: {phrase}"


def test_the_docs_give_the_coverage_commands_ci_runs() -> None:
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8").replace("'", "")
    assert "pytest -q --cov=app --cov-report=" in ci
    assert "coverage report --include=app/services/financial_math.py" in ci
    assert "--fail-under=100" in ci
    gate = "coverage report --include=app/services/financial_math.py --fail-under=100"
    for name in ("CONTRIBUTING.md", "CLAUDE.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert gate in text, name
        assert "--cov=app --cov-report=" in text, name
