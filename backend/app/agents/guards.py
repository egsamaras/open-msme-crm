"""Deterministic output guards (SPEC 4.1, rules 3 to 5), run by `AgentContext.generate` on every
parsed, citation-checked LLM output before anything sees it.

- `number_grounding` (narrative tasks): every figure in the prose must be one of the figures the
  model was given, allowing for formatting, percent against fraction and rounding to the precision
  shown. A miss is a WARNING: the run goes on and the reviewer must acknowledge it.
- `client_language` (client-facing text, when the run will propose it to a client): no internal
  risk wording in what a client would read. A hit is BLOCKING: the call fails, so no person is
  ever shown the draft.
- `extraction_grounding` (KYB extraction): each extracted value must appear in the document text,
  allowing for case, spacing, date and percent formats. A value that doesn't is dropped (the field
  becomes unreadable, so the KYB rules send the document to a person) and recorded as a warning.

Each guard is pure: it gets the output and the facts and returns findings; nothing here calls a
model or the database.
"""

import contextlib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel

NUMBER_GROUNDING = "number_grounding"
CLIENT_LANGUAGE = "client_language"
EXTRACTION_GROUNDING = "extraction_grounding"

# Tasks whose prose is checked for ungrounded figures, and which fields of each are client-facing.
NARRATIVE_TASKS = frozenset(
    {
        "cam_draft.sections",
        "ews_review.root_cause",
        "ews_review.draft",
        "briefing.synthesize",
        "proposal.rationale",
    }
)
CLIENT_FACING_FIELDS: dict[str, tuple[str, ...]] = {
    "ews_review.draft": ("email_subject", "email_body"),
}
EXTRACTION_TASKS = frozenset({"kyb_intake.extract"})

# Internal wording a client must never read: (what it is, pattern). Case-insensitive unless the
# pattern says otherwise with (?-i:...).
CLIENT_BANNED_TERMS: tuple[tuple[str, str], ...] = (
    ("early warning", r"\bearly[\s-]*warnings?\b"),
    ("EWS", r"\bEWS\b"),
    ("warning signal", r"\bwarning\s+signals?\b"),
    ("watchlist", r"\bwatch[\s-]?list(?:s|ed)?\b"),
    ("risk grade or rating", r"\b(?:risk|credit|internal)[\s-]+(?:grades?|ratings?)\b"),
    ("grade or rating value", r"\b(?:grade|rating|rated)\s*(?:of\s*)?\d{1,2}\b"),
    ("grade out of 10", r"(?<![/\d])(?<!/\s)\b\d{1,2}\s*/\s*10\b(?!\s*/\s*\d)"),
    ("scorecard", r"\bscore[\s-]?card\b"),
    ("severity", r"\bseverity\b"),
    (
        # Upper case only, and next to a risk word ("HIGH risk", "Severity: HIGH") or not part of
        # an upper-case or hyphenated name, so "GULF HIGH-TECH TRADING" doesn't match.
        "severity label",
        r"(?-i:\b(?:LOW|MEDIUM|HIGH|CRITICAL)\b)(?=[\s-]+(?:risks?|severity|priority|alerts?|"
        r"signals?|grades?|ratings?|levels?|status)\b)"
        r"|\b(?:risk|severity|priority|grade|rating|level|status|rated|graded)\s*(?:is\s+|of\s+|:\s*|"
        r"=\s*|-\s*|as\s+)?(?-i:(?:LOW|MEDIUM|HIGH|CRITICAL)\b)"
        r"|(?-i:(?<![A-Z]{2}[\s-])\b(?:LOW|MEDIUM|HIGH|CRITICAL)\b(?![\s-]+[A-Z]{2,}\b)(?!-\w))",
    ),
    (
        "alert trigger code",
        r"\b(?:CASHFLOW_DROP|UTILI[SZ]ATION_SPIKE|DOC_EXPIRY|BOUNCED_CHEQUES|COVENANT_BREACH"
        r"|VALUATION_STALE)\b",
    ),
    (
        "internal threshold name",
        r"\b(?:EWS_[A-Z_]+|UBO_THRESHOLD_PCT|KYB_MAX_VALIDITY_YEARS)\b|\balert\s+threshold\b",
    ),
    ("flagged", r"\bflagged\b"),
    ("escalation", r"\bescalations?\b|\bescalated\s+(?:to|for|with)\b"),
)
_BANNED = [(label, re.compile(p, re.IGNORECASE)) for label, p in CLIENT_BANNED_TERMS]


class GuardError(ValueError):
    """A blocking guard failed: the output must not reach a person."""


@dataclass(frozen=True)
class Finding:
    field: str
    span: str
    reason: str


@dataclass
class GuardResult:
    guard: str
    blocking: bool
    findings: list[Finding] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.findings

    def event(self, task: str) -> dict[str, Any]:
        return {
            "guard": self.guard,
            "task": task,
            "passed": self.passed,
            "blocking": self.blocking,
            "findings": [
                {"field": f.field, "span": f.span, "reason": f.reason} for f in self.findings
            ],
        }


# ---------------- walking the output ----------------


def _strings(value: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """(field path, text) for every string in a dumped model, ids excluded."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            if k == "source_record_ids" or k == "id" or k.endswith("_id") or k.endswith("_ids"):
                continue
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")


# ---------------- numbers ----------------

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
# "May" is a month only with a capital or before a year, so "these 12 may lapse" keeps its 12.
_MONTHS = (
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|(?-i:M)ay|may(?=\.?,?[\s/-]+\d{4}\b)|"
    r"june?|july?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?"
)
_DATES = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|\b\d{4}-\d{2}\b"
    r"|\b\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}\b"
    r"|\b\d{4}/\d{1,2}/\d{1,2}\b"
    # 5 March 2027, 1st of March, 01-Mar-2027, 1/Mar/27
    rf"|\b\d{{1,2}}(?:st|nd|rd|th)?(?:\s+of)?(?:\s+|\s*[-/]\s*)(?:{_MONTHS})\b\.?"
    r"(?:,?\s+\d{4}\b|\s*[-/]\s*(?:\d{4}|\d{2})\b)?"
    rf"|\b(?:{_MONTHS})\b\.?\s+\d{{1,2}}(?:st|nd|rd|th)?(?:,?\s+\d{{4}})?\b"
    rf"|\b(?:{_MONTHS})\b\.?\s+\d{{4}}\b",
    re.IGNORECASE,
)
# A list marker starts a line ("1.", "2)", "(3)") or follows a separator in a run-on list
# ("causes: (1) ..., (2) ..."); "bounced cheques (14)" is a figure.
_LIST_MARKERS = re.compile(
    r"(?m)^\s*\(?\d{1,2}[.)](?=\s)|(?:(?<=[:;,.]\s)|(?<=\band\s)|(?<=\bor\s))\(\d{1,2}\)(?=\s)"
)
# The currency codes taken as part of an amount ("BHD 125,000", "BD125k"); any other capitals
# before a figure ("YTD 2026", "CBB 2025") are words, not a currency.
CURRENCY_CODES: tuple[str, ...] = (
    *("BHD", "BD", "SAR", "SR", "AED", "KWD", "KD", "QAR", "QR", "OMR", "RO"),
    *("USD", "EUR", "GBP"),
)
_CURRENCY = "|".join(sorted(CURRENCY_CODES, key=len, reverse=True))
_NUMBER = re.compile(
    # Not inside a word, number or path; a comma may come right before ("Ali,40%",
    # "Revenue,1,250,000") unless it follows a digit (a thousands separator).
    rf"(?<![\w./])(?<!\d,)(?P<cur>(?-i:\b(?:{_CURRENCY}))\s?)?"
    # Never a decimal's integer part alone: "4.5mn" is 4.5 million or nothing, never 4.
    r"(?P<num>\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![.,]\d)"
    r"(?P<suf>\s?%|(?i:\s?(?:thousand|million|billion|mn|bn|pp|k|m|x)))?"
    r"(?![\w%])"
)
_MULTIPLIER = {
    "k": Decimal(1000),
    "thousand": Decimal(1000),
    "m": Decimal(1_000_000),
    "mn": Decimal(1_000_000),
    "million": Decimal(1_000_000),
    "bn": Decimal(1_000_000_000),
    "billion": Decimal(1_000_000_000),
}
_PERCENT = frozenset({"%", "pp"})
# A bare 1900 to 2100 is a year only with year context: after FY, YTD, Q3, "in", "for", "as of",
# "year-end", an acronym and the like (or at the start of a sentence), and not followed by a word
# it would be counting, so "in FY 2026." is a year and "a limit of 2000 cheques" is a figure.
# ("of" and "the" alone are not year context: "a total of 2000 was" is a count.) Any other year
# is checked like a figure, and is grounded when the facts hold a date in that year.
_YEAR_BEFORE = re.compile(
    r"(?:\b(?:FY|CY|YTD|LTM|TTM|in|since|during|from|until|till|between|before|after|through|"
    r"by|and|to|or|for|as\s+of|year|years|year-end|early|late|mid|Q[1-4]|H[12]|"
    r"(?:end|start|beginning|middle|close)(?:\s+of)?)"
    # An acronym such as a regulator's ("under CBB 2025 rules")
    r"|(?-i:\b[A-Z]{2,5})"
    r"|[.!?:;(\[])[\s-]*$",
    re.IGNORECASE,
)
_YEAR_FOLLOWER_WORDS = (
    "and or to the a an was were is are has had have when as with for compared versus vs against "
    "but while onwards onward through until in on at from it its we they this that there which "
    "year levels results figures financials budget rules regulations guidelines standards "
    "framework requirements"
)
_YEAR_FOLLOWERS = frozenset(_YEAR_FOLLOWER_WORDS.split())
_NEXT_WORD = re.compile(r"\s*([A-Za-z]+)")


@dataclass(frozen=True)
class _Figure:
    span: str
    value: Decimal  # absolute: prose carries the sign in words ("fell 12%")
    tolerance: Decimal  # half a unit of the last digit shown, scaled by K/M
    percent: bool = False  # written with % or pp
    ratio: bool = False  # a bare decimal no bigger than 1 ("0.125"), which may be a fraction


def _blank(pattern: re.Pattern[str], text: str) -> str:
    return pattern.sub(lambda m: " " * len(m.group(0)), text)


def _is_fraction(value: Decimal) -> bool:
    """At most 1 in size: 1 itself only when written with decimals (1.00, not a count of 1)."""
    v = abs(value)
    return v < 1 or (v == 1 and isinstance(e := v.as_tuple().exponent, int) and e < 0)


def _is_year(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 40) : start]
    if not (_YEAR_BEFORE.search(before) or not text[:start].strip()):
        return False
    nxt = _NEXT_WORD.match(text, end)
    return nxt is None or nxt.group(1).lower() in _YEAR_FOLLOWERS


def figures(text: str, *, skip_years: bool = True) -> list[_Figure]:
    """The figures in a piece of text, with dates, ids and list markers taken out."""
    for pattern in (_UUID, _DATES, _LIST_MARKERS):
        text = _blank(pattern, text)
    out = []
    for m in _NUMBER.finditer(text):
        raw, suffix = m.group("num"), (m.group("suf") or "").strip().lower()
        whole = "," not in raw and "." not in raw
        bare = whole and not suffix and not m.group("cur")
        if (
            skip_years
            and bare
            and len(raw) == 4
            and 1900 <= int(raw) <= 2100
            and _is_year(text, m.start(), m.end())
        ):
            continue
        digits = raw.replace(",", "")
        places = len(digits.partition(".")[2])
        mult = _MULTIPLIER.get(suffix, Decimal(1))
        value = abs(Decimal(digits)) * mult
        tolerance = Decimal(5).scaleb(-(places + 1)) * mult
        ratio = not suffix and not m.group("cur") and places > 0 and _is_fraction(Decimal(digits))
        out.append(
            _Figure(m.group(0).strip(), value, tolerance, percent=suffix in _PERCENT, ratio=ratio)
        )
    return out


_ISO_DATE_PARTS = re.compile(r"\b(\d{4})-(\d{2})(?:-(\d{2}))?\b")


def fact_values(facts: Any) -> set[Decimal]:
    """Every figure the model was given: numbers, numeric strings, figures inside text, the
    year of each ISO date (so "revenue for 2026" is grounded by a period_end of 2026-12-31;
    not its month or day, or a dozen dates would ground nearly every count from 1 to 31),
    and the length of each list (so "3 open alerts" may count the records it was handed).
    NaN and infinities are not figures."""
    found: set[Decimal] = set()

    def add(d: Decimal) -> None:
        if d.is_finite():
            found.add(abs(d))

    def walk(v: Any) -> None:
        if isinstance(v, bool) or v is None:
            return
        if isinstance(v, int | float | Decimal):
            with contextlib.suppress(InvalidOperation):
                add(Decimal(str(v)))
        elif isinstance(v, str):
            try:
                add(Decimal(v.strip()))
            except InvalidOperation:
                found.update(f.value for f in figures(v, skip_years=False))
            for m in _ISO_DATE_PARTS.finditer(v):
                found.add(Decimal(int(m.group(1))))
        elif isinstance(v, date):
            found.add(Decimal(v.year))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list | tuple | set):
            found.add(Decimal(len(v)))
            for x in v:
                walk(x)

    walk(facts)
    return found


def _grounded(fig: _Figure, facts: set[Decimal]) -> bool:
    """`fig` is one of `facts` as shown. Percent against fraction only where the units say so: a
    percent figure may be a fraction fact times 100 ("12.5%" for 0.125), and a bare decimal no
    bigger than 1 may be a percent fact over 100 ("0.125" for 12.5). An amount is never 100 times
    a fact."""
    hundred = Decimal(100)
    for f in facts:
        candidates = [f]
        if fig.percent and _is_fraction(f):
            candidates.append(f * hundred)
        if fig.ratio and f <= hundred:
            candidates.append(f / hundred)
        if any(abs(c - fig.value) <= fig.tolerance for c in candidates):
            return True
    return False


def _top_field(path: str) -> str:
    return re.split(r"[.\[]", path, maxsplit=1)[0]


def number_grounding(
    output: dict[str, Any], facts: Any, shown: tuple[str, ...] | None = None
) -> GuardResult:
    """Ungrounded figures in the output's text; only in the top-level `shown` fields if given."""
    known = fact_values(facts)
    result = GuardResult(NUMBER_GROUNDING, blocking=False)
    for path, text in _strings(output):
        if shown is not None and _top_field(path) not in shown:
            continue
        for fig in figures(text):
            if not _grounded(fig, known):
                result.findings.append(
                    Finding(path, fig.span, f"{fig.span} is not a figure the model was given")
                )
    return result


# ---------------- client language ----------------


def banned_terms(text: str) -> list[tuple[str, str]]:
    """(what it is, the text matched) for each internal term in `text`. Dates are taken out
    first, so "by 20/10/2026" is not a grade out of 10."""
    text = _blank(_DATES, text)
    return [(label, m.group(0)) for label, p in _BANNED for m in p.finditer(text)]


def known_names(facts: Any) -> list[str]:
    """The company, contact and RM names in a task's facts, each company name also without its
    legal suffix: a client email may use them as they are, even when one reads like internal
    wording ("GULF HIGH-TECH TRADING", "Grade 1 Contracting" for "Grade 1 Contracting
    W.L.L.")."""
    if not isinstance(facts, dict):
        return []
    company, contact = facts.get("company"), facts.get("contact")
    names = [
        company.get("name") if isinstance(company, dict) else None,
        contact.get("name") if isinstance(contact, dict) else None,
        facts.get("relationship_manager"),
    ]
    out = []
    for n in names:
        if isinstance(n, str) and n.strip():
            out.append(n.strip())
            short = without_legal_suffix(n)
            if short and short != n.strip():
                out.append(short)  # "Grade 1 Contracting" for "Grade 1 Contracting W.L.L."
    return out


_LEGAL_SUFFIX = re.compile(
    r"[\s,]+(?:W\.?\s?L\.?\s?L|B\.?\s?S\.?\s?C(?:\.?\s*\(c\))?|S\.?\s?P\.?\s?C|L\.?\s?L\.?\s?C|"
    r"P\.?\s?J\.?\s?S\.?\s?C|Co|Ltd|Limited|Inc|Corp)\.?\s*$",
    re.IGNORECASE,
)


def without_legal_suffix(name: str) -> str:
    """`name` without its legal-form suffixes: "Grade 1 Contracting W.L.L." gives "Grade 1
    Contracting", "Gulf Foods Trading Co. LLC" gives "Gulf Foods Trading"."""
    out = name.strip()
    while (short := _LEGAL_SUFFIX.sub("", out)) != out and short:
        out = short
    return out.strip()


def client_language(
    output: dict[str, Any], fields: tuple[str, ...], names: list[str] | tuple[str, ...] = ()
) -> GuardResult:
    """Internal wording in the client-facing `fields`; the `names` (from `known_names`) are taken
    out of the text before matching."""
    result = GuardResult(CLIENT_LANGUAGE, blocking=True)
    blank = [re.compile(re.escape(n.strip()), re.IGNORECASE) for n in names if n.strip()]
    for name in fields:
        text = str(output.get(name) or "")
        for pattern in blank:
            text = _blank(pattern, text)
        for label, span in banned_terms(text):
            result.findings.append(Finding(name, span, f"internal wording ({label})"))
    return result


# ---------------- extraction grounding ----------------

_WS = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip().casefold()


def _text_has(value: str, norm_text: str) -> bool:
    """`value` appears in the (normalised) text as whole words, ignoring case and spacing."""
    needle = _norm(value)
    return bool(needle) and re.search(rf"(?<!\w){re.escape(needle)}(?!\w)", norm_text) is not None


def _full_year(digits: str) -> int:
    """A two-digit year pivots at 70: 27 is 2027, 98 is 1998."""
    y = int(digits)
    if len(digits) == 4:
        return y
    return 2000 + y if y < 70 else 1900 + y


def document_dates(text: str) -> set[date]:
    """Dates written in the text: ISO (2027-03-01, 2027/03/01), day first (01/03/2027,
    1.3.2027, 01-03-2027) and with a month name, the day first or second, separated by spaces,
    hyphens, slashes or dots, with an optional "of" and a four- or two-digit year (1 March 2027,
    1st of March 2027, 01-Mar-2027, 1 Mar 27, March 1, 2027)."""
    months = {
        m: i
        for i, m in enumerate(
            ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1
        )
    }
    found: set[date] = set()

    def add(y: int, mo: int, d: int) -> None:
        with contextlib.suppress(ValueError):
            found.add(date(y, mo, d))

    sep = r"(?:,?\s+|\s*[-/.]\s*)"
    for m in re.finditer(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", text):
        add(int(m[1]), int(m[2]), int(m[3]))
    for m in re.finditer(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\b", text):
        add(int(m[3]), int(m[2]), int(m[1]))
    for m in re.finditer(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?(?:\s+of)?(?:\s+|\s*[-/.]\s*)({_MONTHS})\b\.?{sep}"
        r"(\d{4}|\d{2})\b",
        text,
        re.I,
    ):
        add(_full_year(m[3]), months[m[2][:3].lower()], int(m[1]))
    for m in re.finditer(
        rf"\b({_MONTHS})\b\.?{sep}(\d{{1,2}})(?:st|nd|rd|th)?{sep}(\d{{4}}|\d{{2}})\b", text, re.I
    ):
        add(_full_year(m[3]), months[m[1][:3].lower()], int(m[2]))
    return found


def _amount_in(value: Decimal, text: str) -> bool:
    """`value` is written in `text` as it is (commas, trailing zeros, K/M/mn/bn allowed), never
    100 times bigger or smaller."""
    target = abs(value)
    return any(fig.value == target for fig in figures(text, skip_years=False))


def _percent_in(value: Decimal, text: str) -> bool:
    """An ownership percentage is written in `text`: as itself (40%, or a bare 40), or as a
    fraction written as a bare decimal (0.4). 0.25 never matches "25%"."""
    target = abs(value)
    for fig in figures(text, skip_years=False):
        if fig.value == target:
            return True
        if fig.ratio and fig.value * 100 == target:
            return True
    return False


def extraction_grounding(output: dict[str, Any], text: str) -> tuple[dict[str, Any], GuardResult]:
    """Drop each extracted value the document doesn't contain; returns the cleaned output."""
    result = GuardResult(EXTRACTION_GROUNDING, blocking=False)
    norm_text, dates = _norm(text), document_dates(text)
    cleaned = dict(output)

    def miss(name: str, span: str) -> None:
        result.findings.append(
            Finding(name, span, f"{span} is not in the document text; treated as unreadable")
        )

    for name in ("cr_number", "legal_name"):
        v = output.get(name)
        if v is not None and not _text_has(str(v), norm_text):
            miss(name, str(v))
            cleaned[name] = None
    for name in ("expiry_date", "period_end"):
        v = output.get(name)
        if v is not None:
            d = v if isinstance(v, date) else date.fromisoformat(str(v))
            if d not in dates:
                miss(name, d.isoformat())
                cleaned[name] = None
    for name in ("revenue", "ebitda"):
        v = output.get(name)
        if v is not None and not _amount_in(Decimal(str(v)), text):
            miss(name, str(v))
            cleaned[name] = None
    owners = output.get("owners") or []
    bad = []
    for i, o in enumerate(owners):
        if not _text_has(str(o["full_name"]), norm_text):
            bad.append(Finding(f"owners[{i}].full_name", str(o["full_name"]), ""))
        if not _percent_in(Decimal(str(o["ownership_pct"])), text):
            bad.append(Finding(f"owners[{i}].ownership_pct", f"{o['ownership_pct']}%", ""))
    for f in bad:
        result.findings.append(
            Finding(f.field, f.span, f"{f.span} is not in the document text; owners unreadable")
        )
    if bad:
        cleaned["owners"] = []  # a partial list would read as owners leaving the register
    return cleaned, result


def unreadable_fields(results: list[GuardResult]) -> list[str]:
    """The top-level extraction fields an extraction_grounding result dropped."""
    names = {
        f.field.split("[")[0]
        for r in results
        if r.guard == EXTRACTION_GROUNDING
        for f in r.findings
    }
    return sorted(names)


# ---------------- running them ----------------


def applicable(task: str) -> list[str]:
    """The names of the output guards `run` applies to `task`, in the order it runs them."""
    names = []
    if task in NARRATIVE_TASKS:
        names.append(NUMBER_GROUNDING)
    if task in CLIENT_FACING_FIELDS:
        names.append(CLIENT_LANGUAGE)
    if task in EXTRACTION_TASKS:
        names.append(EXTRACTION_GROUNDING)
    return names


def run(
    task: str, output: BaseModel, context: dict[str, Any], *, shown: tuple[str, ...] | None = None
) -> tuple[BaseModel, list[GuardResult]]:
    """Every guard that applies to `task`. Returns the output (cleaned by extraction grounding,
    otherwise unchanged) and one result per guard run. `shown` names the top-level output fields
    this run will put in front of a person (None: all of them). The guards check only those: the
    EWS review drafts an email, an escalation summary and a call title in one call but proposes
    only one route's fields, so a figure in the unsent email never asks the escalation's reviewer
    for an acknowledgement, and `client_language` runs only when a client-facing field is shown
    (not at all on the escalation or call route)."""
    results: list[GuardResult] = []
    dumped = output.model_dump(mode="json")
    names = applicable(task)
    if NUMBER_GROUNDING in names:
        results.append(number_grounding(dumped, context, shown))
    client_fields = tuple(
        f for f in CLIENT_FACING_FIELDS.get(task, ()) if shown is None or f in shown
    )
    if CLIENT_LANGUAGE in names and client_fields:
        results.append(client_language(dumped, client_fields, known_names(context)))
    if EXTRACTION_GROUNDING in names:
        cleaned, r = extraction_grounding(dumped, str(context.get("text", "")))
        results.append(r)
        if not r.passed:
            output = type(output).model_validate(cleaned)
    return output, results


def blocking_message(results: list[GuardResult]) -> str | None:
    """Why the output was stopped, or None if no blocking guard failed."""
    failed = [f for r in results if r.blocking for f in r.findings]
    if not failed:
        return None
    spans = ", ".join(sorted({f'"{f.span}"' for f in failed}))
    return (
        f"The draft for the client used internal wording ({spans}), so it was stopped before "
        "anyone saw it"
    )
