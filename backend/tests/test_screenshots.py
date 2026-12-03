"""The README screenshots: every image the Playwright `screenshots` project writes is in
`docs/screenshots`, every file there is one it writes and the README shows, each has its own
description (alt text) and the full-page shots keep the size the spec sets (1440x900 at 2x)."""

import re
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SHOTS = ROOT / "docs" / "screenshots"
SPEC = ROOT / "frontend" / "e2e" / "screenshots.spec.ts"
README = ROOT / "README.md"

IMAGE = re.compile(r"!\[([^\]]*)\]\(docs/screenshots/([\w-]+)\.png\)")
FULL_PAGE = re.compile(r"\bshot\(page, '([\w-]+)'\)")
ELEMENT = re.compile(r"path: '\.\./docs/screenshots/([\w-]+)\.png'")
FULL_SIZE = (2880, 1800)


def png_size(path: Path) -> tuple[int, int]:
    """Width and height from the PNG header (the IHDR chunk comes first)."""
    head = path.read_bytes()[:24]
    assert head[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} is not a PNG"
    width, height = struct.unpack(">II", head[16:24])
    return width, height


def _spec_names() -> tuple[set[str], set[str]]:
    text = SPEC.read_text(encoding="utf-8")
    full = set(FULL_PAGE.findall(text))
    # The `shot` helper itself builds its path from `${name}`, so only literal names count here.
    element = set(ELEMENT.findall(text))
    return full, element


def test_the_spec_writes_exactly_the_files_in_docs_screenshots() -> None:
    full, element = _spec_names()
    assert not full & element
    on_disk = {p.stem for p in SHOTS.glob("*.png")}
    assert full | element == on_disk
    assert not [p.name for p in SHOTS.iterdir() if p.suffix != ".png"]


def test_the_readme_shows_every_screenshot_once_with_its_own_description() -> None:
    images = IMAGE.findall(README.read_text(encoding="utf-8"))
    names = [name for _, name in images]
    assert sorted(names) == sorted(p.stem for p in SHOTS.glob("*.png"))
    assert len(set(names)) == len(names), "a screenshot is shown twice"
    alts = [alt.strip() for alt, _ in images]
    assert all(len(alt.split()) >= 5 for alt in alts), "describe what the image shows"
    assert len(set(alts)) == len(alts), "two images share a description"


def test_the_new_pipeline_and_account_shots_are_in_the_gallery() -> None:
    gallery = README.read_text(encoding="utf-8").split("## Screenshots", 1)[1].split("\n## ", 1)[0]
    for name in ("pipeline", "account-security"):
        assert f"docs/screenshots/{name}.png" in gallery


def test_full_page_shots_keep_the_spec_size() -> None:
    full, element = _spec_names()
    assert "deviceScaleFactor: 2, viewport: { width: 1440, height: 900 }" in SPEC.read_text(
        encoding="utf-8"
    )
    wrong = {n: png_size(SHOTS / f"{n}.png") for n in full}
    assert {n: s for n, s in wrong.items() if s != FULL_SIZE} == {}
    for n in element:  # an element shot is narrower than the page, still at 2x
        width, height = png_size(SHOTS / f"{n}.png")
        assert 0 < width <= FULL_SIZE[0] and height > 0, n
