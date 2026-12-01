"""Data minimisation and pseudonymisation before a prompt is rendered (SPEC 4.1, rule 9).

Every LLM task declares a `DataPolicy` next to its graph code:

- `fields`: the field paths of the facts that may reach the model. A path is dotted, with `[]`
  for "each item of this list" (`signals[].metrics`); it selects that node and everything under
  it. Anything not listed is withheld, so a field added to the facts later stays out of the prompt
  until someone allows it.
- `people`: the paths whose values are person names (contacts, beneficial owners, the RM). They
  are read from the *full* facts, so a name may be listed only to be masked where it turns up in
  free text, without ever being sent. Each name becomes a stable token, `[PERSON_1]`, wherever it
  appears in a string the model will see (case-insensitive, whole words), and so do its first
  name (`[PERSON_1_FIRST]`), surname (`[PERSON_1_LAST]`) and their parts (`[PERSON_1_LAST_2]`)
  on their own, each restoring to exactly the form it replaced; see `Pseudonyms`. Email
  addresses and international phone numbers in free text are replaced too. Company names stay as
  they are, even when named after a person: at `verbatim` paths, and wherever such a name turns
  up in free text, unless it overlaps a longer match of a person's name.
- A task that is not pseudonymised says why (`not_pseudonymised`).

`AgentContext.generate` filters, then masks, then renders the prompt, so a real provider (which
sees only the prompt string) and the mock (which gets the facts) see the same thing. On the way
back `Pseudonyms.restore` puts the real names into the parsed output before citations, guards,
state or approvals see it. A token it can't map back (mangled or invented) is a blocking
`pseudonymisation` finding: the call fails, so a token never reaches a person.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from app.agents.guards import Finding, GuardResult

PSEUDONYMISATION = "pseudonymisation"

# [PERSON_n], [PERSON_n_FIRST], [PERSON_n_LAST], and [PERSON_n_FIRST_k] / [PERSON_n_LAST_k] for
# the k-th part of a first name or surname masked on its own.
_TOKEN = re.compile(r"\[PERSON_(\d+)(?:_(FIRST|LAST)(?:_(\d+))?)?\]")
# Anything still looking like a token once the real ones are restored: "[PERSON", "[person 2]",
# "PERSON_3" without brackets.
_SUSPECT = re.compile(r"\[\s*person(?![a-z])(?:[\s_-]*\w+)?\]?|\bperson_\d+\w*", re.IGNORECASE)
_MISSING = object()


def token(index: int) -> str:
    return f"[PERSON_{index}]"


def first_name(name: str) -> str:
    """The first name of a real name, or the first-name token of a person token (for mock
    handlers, which get the masked facts as a real model would). It follows the rule masking
    uses (`_given`): leading particles belong to it ("Abu Bakr"), and a name with no first name
    ("Al Mansoori") gives itself whole, which is also what `[PERSON_n_FIRST]` restores to."""
    m = _TOKEN.fullmatch(name.strip())
    if m and not m.group(2):
        return f"[PERSON_{m.group(1)}_FIRST]"
    return _given(name) or " ".join(name.split())


def _split(path: str) -> tuple[str, ...]:
    parts = tuple(re.findall(r"\[\]|[^.\[\]]+", path))
    if not parts or "".join(p if p == "[]" else f".{p}" for p in parts).lstrip(".") != path:
        raise ValueError(f"Bad field path {path!r}: use dotted keys and [] for list items")
    return parts


def _join(parts: tuple[str, ...]) -> str:
    return "".join(p if p == "[]" else f".{p}" for p in parts).lstrip(".")


@dataclass(frozen=True)
class DataPolicy:
    task: str
    fields: tuple[str, ...]
    people: tuple[str, ...] = ()
    verbatim: tuple[str, ...] = ()
    not_pseudonymised: str | None = None

    def __post_init__(self) -> None:
        for p in (*self.fields, *self.people, *self.verbatim):
            _split(p)
        if not self.fields:
            raise ValueError(f"{self.task}: a data policy allows at least one field")
        if bool(self.people) == bool(self.not_pseudonymised):
            raise ValueError(
                f"{self.task}: name the person fields to pseudonymise, or say why none apply"
            )

    @property
    def pseudonymised(self) -> bool:
        return bool(self.people)

    def minimise(self, facts: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The facts cut down to the allowlist, and the manifest for the trace: the field paths
        sent (never their values) and how many were withheld."""
        allowed = [_split(p) for p in self.fields]
        sent = _filter(facts, (), allowed)
        kept: dict[str, Any] = {} if sent is _MISSING else sent
        sent_paths = leaf_paths(kept)
        manifest = {
            "fields_sent": sorted(sent_paths),
            "fields_withheld": len(leaf_paths(facts) - sent_paths),
        }
        return kept, manifest

    def pseudonyms(self, facts: dict[str, Any]) -> "Pseudonyms":
        """The person names at the `people` paths of the full facts, in order of first appearance,
        each with its token."""
        names: list[str] = []
        for path in self.people:
            for value in _values_at(facts, _split(path)):
                if isinstance(value, str) and value.strip() and value.strip() not in names:
                    names.append(value.strip())
        keep = [
            v
            for path in self.verbatim
            for v in _values_at(facts, _split(path))
            if isinstance(v, str) and v.strip()
        ]
        return Pseudonyms(names, tuple(_split(p) for p in self.verbatim), tuple(keep))


def _covers(allowed: tuple[str, ...], path: tuple[str, ...]) -> bool:
    return path[: len(allowed)] == allowed


def _filter(value: Any, path: tuple[str, ...], allowed: list[tuple[str, ...]]) -> Any:
    if any(_covers(a, path) for a in allowed):
        return value
    if not any(a[: len(path)] == path for a in allowed):
        return _MISSING
    if value is None:
        return None  # an allowed field's parent that is absent: null carries nothing
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            kept = _filter(v, (*path, str(k)), allowed)
            if kept is not _MISSING:
                out[k] = kept
        return out
    if isinstance(value, list):
        items = [_filter(v, (*path, "[]"), allowed) for v in value]
        return [v for v in items if v is not _MISSING]
    return _MISSING  # a scalar where the allowlist expected more structure


def leaf_paths(value: Any, path: tuple[str, ...] = ()) -> set[str]:
    """The normalised path (`a[].b`) of every leaf value; an empty list or dict is a leaf."""
    if isinstance(value, dict) and value:
        return {p for k, v in value.items() for p in leaf_paths(v, (*path, str(k)))}
    if isinstance(value, list) and value:
        return {p for v in value for p in leaf_paths(v, (*path, "[]"))}
    return {_join(path)} if path else set()


def _values_at(value: Any, path: tuple[str, ...]) -> Iterator[Any]:
    if not path:
        yield value
    elif path[0] == "[]":
        if isinstance(value, list):
            for v in value:
                yield from _values_at(v, path[1:])
    elif isinstance(value, dict) and path[0] in value:
        yield from _values_at(value[path[0]], path[1:])


# Name parts never masked on their own: connecting particles (they say nothing about who someone
# is, and would mask every "Al" in a sentence). Parts shorter than MIN_PART are skipped too.
_PARTICLES = frozenset(
    {"abd", "abu", "al", "bin", "bint", "da", "de", "del", "della", "den", "der", "di", "du"}
    | {"el", "ibn", "la", "le", "st", "umm", "van", "von"}
)
MIN_PART = 3
# Contact details in free text: an email address, or a phone number in international format (a
# leading +). A local-format number ("3912 3456") is not recognised, and is sent as written.
_EMAIL = r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
_PHONE = r"(?<![\w+])\+\d[\d ().-]{6,}\d(?!\w)"
EMAIL_MASK = "[email removed]"
PHONE_MASK = "[phone removed]"


def _given_count(parts: list[str]) -> int:
    """How many leading words of a name are its first name: any leading particles plus the word
    after them ("Abu Bakr Al-Hashimi" -> 2), as long as a surname is left; 0 when none is
    ("Al Mansoori", "Abu Bakr" alone). A one-word name is its own first name."""
    lead = 0
    while lead < len(parts) and parts[lead].casefold() in _PARTICLES:
        lead += 1
    if len(parts) == 1:
        return 1 - lead
    return lead + 1 if lead + 1 < len(parts) else 0


def _given(name: str) -> str | None:
    """The first name, or None when the name has none (see `_given_count`)."""
    parts = name.split()
    n = _given_count(parts)
    return " ".join(parts[:n]) if n else None


def _surname(name: str) -> str | None:
    """Everything after the first name; for a name without one, everything after its leading
    particles ("Al Mansoori" -> "Mansoori"). None for a one-word name."""
    parts = name.split()
    n = _given_count(parts)
    if not n:
        while len(parts) > 1 and parts[0].casefold() in _PARTICLES:
            parts = parts[1:]
    rest = parts[n:] if n else parts
    return " ".join(rest) if rest and len(rest) < len(name.split()) else None


def _parts(segment: str) -> list[str]:
    """The words of a first name or surname, and the pieces of a hyphenated word, that are masked
    on their own, in order: MIN_PART or more characters, not a particle, not the whole segment."""
    out: list[str] = []
    for word in segment.split():
        for part in (word, *re.split(r"[-'\u2019\u2018\u02bc]", word)):
            if (
                len(part) >= MIN_PART
                and part.casefold() not in _PARTICLES
                and part.casefold() != segment.casefold()
                and part.casefold() not in {o.casefold() for o in out}
            ):
                out.append(part)
    return out


_APOSTROPHE = re.compile(r"\\?['\u2019\u2018\u02bc]")
_ANY_APOSTROPHE = "['\u2019\u2018\u02bc]"


def _words(text: str) -> str:
    """`text` as a pattern: each run of whitespace matches any run of whitespace, and any
    apostrophe (straight, curly or modifier) matches any other, so a stored "D'Souza" also
    masks the same name typed with a curly apostrophe."""
    return r"\s+".join(_APOSTROPHE.sub(_ANY_APOSTROPHE, re.escape(w)) for w in text.split())


def _short(literal: str, pattern: str) -> str:
    """A name or surname shorter than MIN_PART ("Bo", "Li") matches only in its own casing."""
    return pattern if len(literal) >= MIN_PART else f"(?-i:{pattern})"


@dataclass
class Pseudonyms:
    """The people of one call and their tokens.

    `mask` replaces, as whole words and ignoring case (runs of spaces tolerated):
    - a full name with `[PERSON_n]`;
    - the first name with `[PERSON_n_FIRST]`: leading particles belong to it ("Abu Bakr"), and a
      name whose only other word is its surname ("Al Mansoori") has none (see `_given_count`);
    - the surname (everything after the first name) with `[PERSON_n_LAST]`;
    - each part of either, of MIN_PART or more characters and not a particle ("Al", "bin"), with
      its own numbered token, `[PERSON_n_FIRST_k]` or `[PERSON_n_LAST_k]`, so "Ms Al-Sayed",
      "Mr Sayed" and "Khalid Al-Mansoori" (the patronymic dropped) are caught;
    - a first name or surname shorter than MIN_PART only in its own casing ("Li", not "li");
    - an email address or an international phone number with a plain placeholder.
    Each token restores to exactly the form it replaced (in the name's own casing), so a short
    form the text used comes back as that short form. `[PERSON_n_FIRST]` for a name with no first
    name restores to the whole name, which is also what `first_name` gives for it.
    Text inside a company name (`keep`: the values at the policy's `verbatim` paths) is left as
    it is, so "Amira Holdings" stays whole even when a contact is called Amira. Where a company
    name and a person's form overlap, the longer match wins (a tie goes to the company name), so
    a contact "Khalid Al Mansoori" is masked whole even when the company trades as "Al Mansoori":
    the company name is sent anyway, and keeping it discloses nothing more only when it does not
    split a person's name. When two people share a name part, the first person listed takes it;
    every token restores to that same word.

    Output restored from an earlier call goes through `mask` again before it is re-sent, with the
    same mapping, so a first name the model wrote as `[PERSON_2_FIRST]` and got back as "Fatima"
    goes out as `[PERSON_2_FIRST]` again.
    """

    names: list[str]
    verbatim: tuple[tuple[str, ...], ...] = ()
    keep: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # (literal, pattern, replacement, rank): rank orders equal-length forms, full name first.
        forms: list[tuple[str, str, str, int]] = []
        self._first: list[str] = []
        self._last: list[str] = []
        self._first_parts: list[list[str]] = []
        self._last_parts: list[list[str]] = []
        for i, name in enumerate(self.names, start=1):
            given, surname = _given(name), _surname(name)
            whole = " ".join(name.split())
            self._first.append(given or whole)
            self._last.append(surname or whole)
            first_parts = _parts(given) if given else []
            last_parts = _parts(surname) if surname else []
            self._first_parts.append(first_parts)
            self._last_parts.append(last_parts)
            forms.append((name, _words(name), token(i), 0))
            if surname:
                forms.append((surname, _short(surname, _words(surname)), f"[PERSON_{i}_LAST]", 1))
            if given and surname:
                forms.append((given, _short(given, _words(given)), f"[PERSON_{i}_FIRST]", 2))
            for k, part in enumerate(first_parts, start=1):
                forms.append((part, re.escape(part), f"[PERSON_{i}_FIRST_{k}]", 3))
            for k, part in enumerate(last_parts, start=1):
                forms.append((part, re.escape(part), f"[PERSON_{i}_LAST_{k}]", 3))
        # Every form is its own pattern, matched separately; `_mask_text` takes the longest match
        # where two overlap. None as the replacement keeps the text (a company name).
        rules: list[tuple[re.Pattern[str], str | None]] = [
            (re.compile(_EMAIL, re.IGNORECASE), EMAIL_MASK),
            (re.compile(_PHONE), PHONE_MASK),
        ]
        companies = {c.strip() for c in self.keep if c.strip()}
        for company in sorted(companies, key=len, reverse=True):
            rules.append((re.compile(rf"(?<!\w){_words(company)}(?!\w)", re.IGNORECASE), None))
        seen: set[str] = set()
        for literal, pattern, replacement, _ in sorted(forms, key=lambda f: (-len(f[0]), f[3])):
            key = " ".join(literal.split()).casefold()
            if key in seen:
                continue  # an earlier person (or a longer form) already has it
            seen.add(key)
            # The form picks its replacement, so no lookup by a case-folded string (which
            # disagrees with IGNORECASE for the Turkish dotted/dotless i).
            rules.append((re.compile(rf"(?<!\w){pattern}(?!\w)", re.IGNORECASE), replacement))
        self._rules = rules

    def _mask_text(self, text: str) -> str:
        # Every match of every rule, longest first (then by rule order: contact details, company
        # names, full names, ...); a match overlapping one already taken is dropped.
        found = sorted(
            (m.start() - m.end(), order, m.start(), m.end(), replacement)
            for order, (rule, replacement) in enumerate(self._rules)
            for m in rule.finditer(text)
        )
        taken: list[tuple[int, int, str | None]] = []
        for _, _, start, end, replacement in found:
            if all(end <= s or start >= e for s, e, _ in taken):
                taken.append((start, end, replacement))
        out, at = [], 0
        for start, end, replacement in sorted(taken, key=lambda t: t[0]):
            out.append(text[at:start])
            out.append(text[start:end] if replacement is None else replacement)
            at = end
        out.append(text[at:])
        return "".join(out)

    def mask(self, value: Any, path: tuple[str, ...] = ()) -> Any:
        """`value` with every known name replaced by its token (verbatim paths left alone)."""
        if isinstance(value, str):
            if any(_covers(v, path) for v in self.verbatim):
                return value
            return self._mask_text(value)
        if isinstance(value, dict):
            return {k: self.mask(v, (*path, str(k))) for k, v in value.items()}
        if isinstance(value, list):
            return [self.mask(v, (*path, "[]")) for v in value]
        return value

    def restore(self, value: Any) -> tuple[Any, GuardResult]:
        """`value` (a dumped model) with each token back to the real name, and the guard result:
        a finding for every token-like span left over."""
        result = GuardResult(PSEUDONYMISATION, blocking=True)

        def sub(m: re.Match[str]) -> str:
            i = int(m.group(1))
            if not 1 <= i <= len(self.names):
                return m.group(0)  # invented: left in place, so the check below finds it
            kind, k = m.group(2), m.group(3)
            if kind is None:
                return self.names[i - 1]
            if k is None:
                return (self._first if kind == "FIRST" else self._last)[i - 1]
            parts = (self._first_parts if kind == "FIRST" else self._last_parts)[i - 1]
            if not 1 <= int(k) <= len(parts):
                return m.group(0)  # a part the name doesn't have: the check below finds it
            return parts[int(k) - 1]

        def walk(v: Any, path: str) -> Any:
            if isinstance(v, str):
                restored = _TOKEN.sub(sub, v)
                for m in _SUSPECT.finditer(restored):
                    result.findings.append(
                        Finding(path, m.group(0), f"{m.group(0)} is not a token the model was sent")
                    )
                return restored
            if isinstance(v, dict):
                return {k: walk(x, f"{path}.{k}" if path else str(k)) for k, x in v.items()}
            if isinstance(v, list):
                return [walk(x, f"{path}[{i}]") for i, x in enumerate(v)]
            return v

        return walk(value, ""), result

    def validate(
        self, schema: type[BaseModel], restored: Any, result: GuardResult
    ) -> BaseModel | None:
        """`restored` as `schema`, or None with a finding on `result` for each field the real
        names pushed past a schema limit (the model wrote within it using the shorter tokens)."""
        try:
            return schema.model_validate(restored)
        except ValidationError as e:
            for err in e.errors():
                where = ".".join(str(p) for p in err["loc"])
                result.findings.append(
                    Finding(
                        where,
                        str(err.get("input", ""))[:80],
                        f"with the real names restored, {where} breaks the schema: {err['msg']}",
                    )
                )
            return None


def blocking_message(result: GuardResult) -> str:
    if any("breaks the schema" in f.reason for f in result.findings):
        fields = ", ".join(sorted({f.field for f in result.findings}))
        return (
            "With the real names put back, the model's answer no longer fits the schema "
            f"({fields}), so it was stopped before anyone saw it"
        )
    spans = ", ".join(sorted({f'"{f.span}"' for f in result.findings}))
    return (
        f"The model's answer had a person token that could not be restored ({spans}), so it was "
        "stopped before anyone saw it"
    )


# ---------------- registry ----------------

_POLICIES: dict[str, DataPolicy] = {}


def register(policy: DataPolicy) -> DataPolicy:
    _POLICIES[policy.task] = policy
    return policy


def policy(task: str) -> DataPolicy:
    try:
        return _POLICIES[task]
    except KeyError:
        raise LookupError(f"No data policy registered for task {task!r}") from None


def registry() -> dict[str, DataPolicy]:
    return dict(_POLICIES)
