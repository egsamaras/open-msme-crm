"""Versioned system prompts, one Markdown file per LLM task (`<task>.md` in this package).

Each file opens with a small front-matter header (`id`, `version`, `purpose`) between `---`
lines; the body is the system prompt. Lines inside a paragraph are joined with single spaces and
paragraphs are separated by a blank line, so a file can be wrapped for reading without changing
the text the model sees. Every prompt carries a fingerprint: the SHA-256 of that system text. The
output model's schema has its own hash (`schema_hash`), recorded next to it in the run trace.
"""

import hashlib
import json
from dataclasses import dataclass
from functools import cache
from importlib import resources
from typing import Any

from pydantic import BaseModel

from app.services.audit import canonical_json, json_default

_REQUIRED = ("id", "version", "purpose")


@dataclass(frozen=True)
class Prompt:
    id: str
    version: str
    purpose: str
    system: str

    @property
    def hash(self) -> str:
        return sha256(self.system)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def parse(source: str, *, name: str = "prompt") -> Prompt:
    """Read one prompt file's text: the front-matter header, then the system prompt."""
    lines = source.splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"{name}: a prompt file starts with a '---' front-matter header")
    try:
        end = next(i for i, line in enumerate(lines[1:], start=1) if line.strip() == "---")
    except StopIteration:
        raise ValueError(f"{name}: the front-matter header is not closed with '---'") from None
    header: dict[str, str] = {}
    for line in lines[1:end]:
        if line.strip():
            key, sep, value = line.partition(":")
            if not sep:
                raise ValueError(f"{name}: front-matter line {line!r} is not 'key: value'")
            header[key.strip()] = value.strip()
    missing = [k for k in _REQUIRED if not header.get(k)]
    if missing:
        raise ValueError(f"{name}: front matter is missing {', '.join(missing)}")
    paragraphs, current = [], []
    for line in lines[end + 1 :]:
        if line.strip():
            current.append(line.strip())
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    if not paragraphs:
        raise ValueError(f"{name}: the system prompt is empty")
    return Prompt(
        id=header["id"],
        version=header["version"],
        purpose=header["purpose"],
        system="\n\n".join(paragraphs),
    )


@cache
def registry() -> dict[str, Prompt]:
    """Every prompt shipped in this package, by task id."""
    out: dict[str, Prompt] = {}
    for entry in resources.files(__package__).iterdir():
        if not entry.name.endswith(".md"):
            continue
        prompt = parse(entry.read_text(encoding="utf-8"), name=entry.name)
        if f"{prompt.id}.md" != entry.name:
            raise ValueError(f"{entry.name}: its id is {prompt.id!r}; name the file <id>.md")
        out[prompt.id] = prompt
    return out


def get(task: str) -> Prompt:
    try:
        return registry()[task]
    except KeyError:
        raise LookupError(f"No prompt registered for task {task!r}") from None


@cache
def schema_hash(schema: type[BaseModel]) -> str:
    """SHA-256 of the output model's JSON schema, so a changed field shows in the trace."""
    return sha256(canonical_json(schema.model_json_schema()))


def to_json(value: Any) -> str:
    """Facts for a prompt as real JSON, keys in the order given. Decimal, UUID and datetime
    become strings (as in the audit log); other non-JSON values are an error."""
    return json.dumps(value, ensure_ascii=False, default=json_default)
