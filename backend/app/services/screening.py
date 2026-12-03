"""Sanctions and PEP screening of beneficial owners against a fictional test list (SPEC 4.2).

Deterministic and demo-grade: names are normalised (case, accents, punctuation, the particles
al, el, bin, bint and ibn, and a few common transliteration variants), their tokens sorted and
compared with `difflib`. A nationality that differs from the list entry's lowers the score, but
only a nationality on record: an owner added by a KYB register update has none (the register does
not state it, and assuming the company's country could push a close name match under the
threshold), so their name score stands. A score at or above `SCREENING_MATCH_SCORE` is a possible
match, stored as a `ScreeningResult` for a compliance officer to resolve through the
RESOLVE_SCREENING_HIT approval (four-eyes).

Each owner's `pep_status` and `sanctions_status` follow from their results: HIT if one is a
confirmed hit on that list, PENDING if one is still a possible match, otherwise CLEAR. Setting
CLEAR when nothing matches is a deterministic, audited system write, not an AI action.

Screening and resolving a match both lock the company row first (`lock_company`) and read the
results fresh (`populate_existing`), so a run that waits on a decision being applied works from
the decided statuses, and two runs at once take turns instead of inserting the same match twice.

The list (`app/data/screening_list.json`) is invented for the demo: every entry says
`"fictional": true`. It is not a real sanctions or PEP list.
"""

import json
import re
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from difflib import SequenceMatcher
from functools import cache
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import BeneficialOwner, ScreeningResult
from app.models.base import utcnow
from app.models.enums import ScreeningList, ScreeningResultStatus, ScreeningStatus
from app.services import locks

LIST_PATH = Path(__file__).resolve().parent.parent / "data" / "screening_list.json"
LIST_LABEL = "Fictional test list"

# Points taken off when the owner's nationality and the entry's country are both known and differ.
NATIONALITY_PENALTY = Decimal("15")

DROP = frozenset({"Lm", "Sk"})
PARTICLES = frozenset({"al", "el", "bin", "bint", "ibn"})
VARIANTS = {
    "mohammed": "muhammad",
    "mohamed": "muhammad",
    "muhammed": "muhammad",
    "mohammad": "muhammad",
    "abdel": "abd",
    "abdul": "abd",
    "yousef": "yusuf",
    "yusuf": "yusuf",
    "youssef": "yusuf",
}

STATUS_FIELD = {ScreeningList.SANCTIONS: "sanctions_status", ScreeningList.PEP: "pep_status"}
LIST_LABELS = {ScreeningList.SANCTIONS: "sanctions", ScreeningList.PEP: "PEP"}
OPEN_STATUSES = (ScreeningStatus.PENDING, ScreeningStatus.HIT)


@dataclass(frozen=True)
class ListEntry:
    id: str
    list: ScreeningList
    name: str
    aliases: tuple[str, ...]
    country: str | None


@dataclass(frozen=True)
class Match:
    entry: ListEntry
    score: Decimal
    matched_fields: dict[str, Any]


@cache
def load_list(path: Path = LIST_PATH) -> tuple[ListEntry, ...]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    return tuple(
        ListEntry(
            id=e["id"],
            list=ScreeningList(e["list"]),
            name=e["name"],
            aliases=tuple(e.get("aliases") or ()),
            country=e.get("country"),
        )
        for e in raw["entries"]
    )


def normalise(name: str) -> list[str]:
    """The name's comparable tokens: casefolded, accents and punctuation dropped (a hyphen splits
    words), particles dropped, common transliteration variants mapped to one spelling."""
    text = unicodedata.normalize("NFKD", name.casefold())
    # Accents go, and so do transliteration marks such as the ayn and hamza (modifier letters).
    text = "".join(
        c for c in text if not unicodedata.combining(c) and unicodedata.category(c) not in DROP
    )
    text = re.sub(r"[-\u2010\u2013\u2014_/]", " ", text)
    text = re.sub(r"[^\w\s]", "", text)
    tokens = [VARIANTS.get(t, t) for t in text.split() if t not in PARTICLES]
    return tokens


def token_sort_score(a: str, b: str) -> Decimal:
    """0 to 100: how alike two names are once normalised, with their words sorted."""
    left, right = " ".join(sorted(normalise(a))), " ".join(sorted(normalise(b)))
    if not left or not right:
        return Decimal("0.00")
    ratio = SequenceMatcher(None, left, right).ratio()
    return (Decimal(str(ratio)) * 100).quantize(Decimal("0.01"))


def match(name: str, nationality: str | None, entry: ListEntry) -> Match:
    """The best score of `name` against the entry's name and aliases, less the nationality
    penalty when both countries are known and differ (an owner with no nationality on record
    gets none)."""
    best_name, best = entry.name, Decimal("0.00")
    for candidate in (entry.name, *entry.aliases):
        score = token_sort_score(name, candidate)
        if score > best:
            best_name, best = candidate, score
    if entry.country and nationality:
        country = "same" if entry.country == nationality else "differs"
    else:
        country = "unknown"
    total = best - NATIONALITY_PENALTY if country == "differs" else best
    return Match(
        entry=entry,
        score=max(total, Decimal("0.00")),
        matched_fields={
            "name": best_name,
            "name_score": str(best),
            "nationality": nationality,
            "entry_country": entry.country,
            "country": country,
        },
    )


def matches(
    name: str,
    nationality: str | None,
    threshold: Decimal,
    entries: Iterable[ListEntry] | None = None,
) -> list[Match]:
    """Every list entry scoring `threshold` or more against the owner, best first."""
    found = [match(name, nationality, e) for e in (load_list() if entries is None else entries)]
    return sorted((m for m in found if m.score >= threshold), key=lambda m: (-m.score, m.entry.id))


def owner_statuses(results: Iterable[ScreeningResult]) -> dict[ScreeningList, ScreeningStatus]:
    """Per list: HIT if a result is a confirmed hit, PENDING if one is open, else CLEAR."""
    out = {kind: ScreeningStatus.CLEAR for kind in ScreeningList}
    for r in results:
        if r.status == ScreeningResultStatus.CONFIRMED_HIT:
            out[r.list_type] = ScreeningStatus.HIT
        elif (
            r.status == ScreeningResultStatus.POSSIBLE_MATCH
            and out[r.list_type] != ScreeningStatus.HIT
        ):
            out[r.list_type] = ScreeningStatus.PENDING
    return out


async def lock_company(session: AsyncSession, company_id: uuid.UUID) -> None:
    """Take the company row's lock (FOR NO KEY UPDATE) for the rest of the transaction. Everything
    that writes screening results takes it first, always before any result row, so they queue in
    one order and can't deadlock. NO KEY so it still serialises writers but doesn't block a
    portfolio scan's FK checks (FOR KEY SHARE) on rows that reference the company: the scan holds
    the audit lock while it inserts, and we take the audit lock after this one."""
    await locks.lock_company(session, company_id)


async def _owner_results(session: AsyncSession, owner_id: uuid.UUID) -> list[ScreeningResult]:
    """The owner's results as the database has them now, not as this session last loaded them
    (another transaction may have resolved one while this one waited on the lock)."""
    return list(
        await session.scalars(
            select(ScreeningResult)
            .where(ScreeningResult.owner_id == owner_id)
            .execution_options(populate_existing=True)
        )
    )


async def refresh_owner(session: AsyncSession, owner: BeneficialOwner) -> dict[str, str]:
    """Set the owner's two status fields from their results; returns the new values."""
    results = await _owner_results(session, owner.id)
    statuses = owner_statuses(results)
    for kind, status in statuses.items():
        setattr(owner, STATUS_FIELD[kind], status)
    return {STATUS_FIELD[k]: v.value for k, v in statuses.items()}


async def screen_owner(
    session: AsyncSession,
    owner: BeneficialOwner,
    *,
    actor_user_id: uuid.UUID | None,
    threshold: Decimal,
    reason: str,
    now: datetime | None = None,
) -> list[ScreeningResult]:
    """Screen one owner: store each new possible match, keep results already resolved as they
    are, update the owner's status fields and audit it. Returns the owner's results."""
    from app.services import audit  # local: audit imports the models

    when = now or utcnow()
    await lock_company(session, owner.company_id)
    existing = {(r.list_type, r.entry_id): r for r in await _owner_results(session, owner.id)}
    new = 0
    for m in matches(owner.full_name, owner.nationality, threshold):
        row = existing.get((m.entry.list, m.entry.id))
        if row is None:
            row = ScreeningResult(
                company_id=owner.company_id,
                owner_id=owner.id,
                list_type=m.entry.list,
                entry_id=m.entry.id,
                entry_name=m.entry.name,
                score=m.score,
                matched_fields=m.matched_fields,
                status=ScreeningResultStatus.POSSIBLE_MATCH,
                screened_at=when,
            )
            session.add(row)
            existing[(m.entry.list, m.entry.id)] = row
            new += 1
        elif row.status == ScreeningResultStatus.POSSIBLE_MATCH:
            row.score, row.matched_fields, row.screened_at = m.score, m.matched_fields, when
    await session.flush()
    statuses = await refresh_owner(session, owner)
    await audit.record(
        session,
        action="screening.run",
        entity_type="beneficial_owner",
        entity_id=owner.id,
        payload={
            "company_id": str(owner.company_id),
            "list": LIST_LABEL,
            "threshold": str(threshold),
            "new_matches": new,
            "reason": reason,
            **statuses,
        },
        actor_user_id=actor_user_id,
        actor_agent=None if actor_user_id else "screening",
    )
    return list(existing.values())


async def screen_company(
    session: AsyncSession,
    company_id: uuid.UUID,
    *,
    actor_user_id: uuid.UUID | None,
    threshold: Decimal,
    reason: str,
) -> list[BeneficialOwner]:
    await lock_company(session, company_id)
    owners = list(
        await session.scalars(
            select(BeneficialOwner)
            .where(BeneficialOwner.company_id == company_id)
            .order_by(BeneficialOwner.ownership_pct.desc(), BeneficialOwner.full_name)
        )
    )
    for owner in owners:
        await screen_owner(
            session, owner, actor_user_id=actor_user_id, threshold=threshold, reason=reason
        )
    return owners


def _open_lists(owner: BeneficialOwner) -> list[str]:
    out = []
    for kind in (ScreeningList.SANCTIONS, ScreeningList.PEP):
        status = getattr(owner, STATUS_FIELD[kind])
        if status in OPEN_STATUSES:
            word = "hit" if status == ScreeningStatus.HIT else "pending"
            out.append(f"{LIST_LABELS[kind]} {word}")
    return out


def gate_blockers(
    owners: Sequence[BeneficialOwner], threshold_pct: Decimal, *, show_names: bool
) -> list[str]:
    """Why credit can't go forward: one line per owner at or above the UBO threshold whose
    sanctions or PEP screening is PENDING or HIT. Names only for those who may see screening
    details (compliance, credit, admin); others get a count."""
    open_owners = [
        (o, lists) for o in owners if o.ownership_pct >= threshold_pct and (lists := _open_lists(o))
    ]
    if not open_owners:
        return []
    if show_names:
        return [
            f"Owner screening open: {o.full_name} ({', '.join(lists)})" for o, lists in open_owners
        ]
    n = len(open_owners)
    return [f"Owner screening open ({n} owner{'s' if n != 1 else ''})"]


async def company_gate(
    session: AsyncSession, company_id: uuid.UUID, threshold_pct: Decimal, *, show_names: bool
) -> list[str]:
    owners = list(
        await session.scalars(
            select(BeneficialOwner)
            .where(BeneficialOwner.company_id == company_id)
            .order_by(BeneficialOwner.ownership_pct.desc(), BeneficialOwner.full_name)
        )
    )
    return gate_blockers(owners, threshold_pct, show_names=show_names)


async def has_confirmed_hit(session: AsyncSession, company_id: uuid.UUID) -> bool:
    found = await session.scalar(
        select(ScreeningResult.id)
        .where(
            ScreeningResult.company_id == company_id,
            ScreeningResult.status == ScreeningResultStatus.CONFIRMED_HIT,
        )
        .limit(1)
    )
    return found is not None
