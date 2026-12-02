"""The seed rows that existed before the banking-depth batch stay exactly as they were.

New features plant their data with their own random generator (`random.Random(f"{key}:<feature>")`)
and apply overrides after the existing rows are built, so the values e2e and tests count on
(alerts, reviews, ratios) do not move. This test hashes those rows for a fixed day. A step that
deliberately changes a field or adds a row lists it below with its step letter.
"""

import hashlib
import json
import uuid
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import inspect

from app.db.seed import (
    COMPANIES,
    COVENANT_BREACH_EBITDA,
    COVENANT_BREACH_PLANT,
    CREDIT_CHECKLIST,
    RENEWAL_PLANT,
    WATCHLIST_PLANT,
    WATCHLIST_REVIEW_TASK,
    build,
    month_ends,
    sid,
)
from app.models import (
    BeneficialOwner,
    Company,
    Contact,
    Deal,
    Document,
    Facility,
    FacilityUtilization,
    FinancialSnapshot,
    Interaction,
    Task,
    User,
)

TODAY = date(2026, 12, 2)
HASHED = (
    User,
    Company,
    BeneficialOwner,
    Contact,
    Facility,
    FacilityUtilization,
    FinancialSnapshot,
    Document,
    Interaction,
    Deal,
    Task,
)

# Rows a step added: left out of the hash.
ADDED: dict[uuid.UUID, str] = {
    sid("doc", "marina-cafe", "licence-reupload"): "A: Marina Cafe's rejected licence re-upload",
    **{
        sid("doc", key, doc): "C: verified financials and bank statement (complete checklist)"
        for key in CREDIT_CHECKLIST
        for doc in ("financials", "bank-statement")
    },
    # F: Nakheel Dates' open watchlist review task, due on its review date (TODAY + 10).
    WATCHLIST_REVIEW_TASK: "F: Nakheel Dates' watchlist review task",
}

# Fields a step deliberately changed on an existing row: left out of that row's hash.
PLANTED: dict[uuid.UUID, dict[str, str]] = {
    sid("company", "marina-cafe"): {"kyb_status": "A: Marina Cafe is FLAGGED"},
    sid("owner", "oasis-clinics", 0): {
        "sanctions_status": "B: Oasis Clinics' largest owner is a possible sanctions match"
    },
}
# C: a new column, set on every company (it was unset before, so leaving it out keeps the hash).
for _c in COMPANIES:
    PLANTED.setdefault(sid("company", _c.key), {})["next_credit_review"] = (
        "C: next credit review from the company's own generator"
    )

# E: every covenant gains its test frequency; Pearl Bay's EBITDA (and so net profit) is cut so its
# term loan's DSCR covenant breaches its latest quarterly test. Neither field is left out whole:
# `UNPLANT` hashes the covenants without the planted frequency (metric, operator and threshold
# still count) and Pearl Bay's EBITDA scaled back up by the fixed cut. Only net profit, which
# follows the cut EBITDA, is left out.
COVENANTS_PLANT = "E: covenant test frequency (QUARTERLY)"
EBITDA_PLANT = "E: Pearl Bay's DSCR covenant breaches"
for _f in build(TODAY, "fixed-hash"):
    if isinstance(_f, Facility) and _f.covenants:
        PLANTED.setdefault(_f.id, {})["covenants"] = COVENANTS_PLANT
for _end in month_ends(TODAY, 6):
    PLANTED[sid("snapshot", COVENANT_BREACH_PLANT, _end)] = {
        "ebitda": EBITDA_PLANT,
        "net_profit": "E: follows the lower EBITDA",
    }


def _without_frequency(covenants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in c.items() if k != "frequency"} for c in covenants]


def _ebitda_before_cut(ebitda: Decimal) -> Decimal:
    """Pearl Bay's EBITDA as seeded before step E's cut, to the cent (the cut rounds, so this is
    the cut figure scaled back, not the exact original; a change to either still shows)."""
    return (ebitda / COVENANT_BREACH_EBITDA).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# Planted fields hashed through a function that takes the plant back out, rather than left out.
UNPLANT: dict[str, Callable[[Any], Any]] = {
    COVENANTS_PLANT: _without_frequency,
    EBITDA_PLANT: _ebitda_before_cut,
}

# F: Nakheel Dates is on WATCH (new columns: unset on every other company, so the hash holds).
PLANTED[sid("company", WATCHLIST_PLANT)].update(
    {
        f: "F: Nakheel Dates on the watchlist"
        for f in ("watch_status", "watch_since", "watch_review_date", "watch_plan")
    }
)

# G: Falcon Steel's second facility matures in 45 days (Dunes Freight's and Pearl Bay's credit
# reviews are already left out under C).
PLANTED[sid("facility", RENEWAL_PLANT, "second")]["maturity_date"] = (
    "G: Falcon Steel's facility is due for renewal"
)

# Dropping a planted field from a row changes the hash, so a step that plants one updates this
# (after checking that, with its plant left out, the old hash still comes out).
# Checked against the pre-batch seed (its rows with step E's EBITDA cut applied) when `UNPLANT`
# came in: the same hash comes out.
EXPECTED = "3634f1742489453fa868defe9f3ecb896d87e7bbffad04aa37dbc71a8efafa89"


def _row(obj: Any) -> dict[str, Any]:
    skip = PLANTED.get(obj.id, {})
    out: dict[str, Any] = {"table": obj.__tablename__}
    for attr in inspect(type(obj)).column_attrs:
        value = getattr(obj, attr.key)
        if attr.key in skip:
            unplant = UNPLANT.get(skip[attr.key])
            if unplant is None or value is None:
                continue
            value = unplant(value)
        if value is not None:  # a column added later, left unset, doesn't change the hash
            out[attr.key] = value
    return out


def seed_hash(today: date = TODAY) -> str:
    rows = [
        _row(o) for o in build(today, "fixed-hash") if isinstance(o, HASHED) and o.id not in ADDED
    ]
    rows.sort(key=lambda r: (r["table"], str(r["id"])))
    text = json.dumps(rows, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def test_pre_batch_seed_rows_are_unchanged() -> None:
    assert seed_hash() == EXPECTED


def test_added_and_planted_rows_exist() -> None:
    ids = {o.id for o in build(TODAY, "fixed-hash") if isinstance(o, HASHED)}
    assert set(ADDED) <= ids
    assert set(PLANTED) <= ids


def test_planted_fields_still_guard_their_pre_batch_values() -> None:
    """A covenant's metric, operator or threshold, or Pearl Bay's EBITDA, changing still changes
    the hash: only the planted part (the frequency, the cut) is taken out."""
    rows = [o for o in build(TODAY, "fixed-hash") if isinstance(o, Facility | FinancialSnapshot)]
    facility = next(o for o in rows if isinstance(o, Facility) and o.covenants)
    snapshot = next(o for o in rows if o.id in PLANTED and isinstance(o, FinancialSnapshot))
    before = (_row(facility), _row(snapshot))
    facility.covenants = [{**facility.covenants[0], "threshold": "9.99"}, *facility.covenants[1:]]
    snapshot.ebitda = snapshot.ebitda + Decimal("1000")
    assert _row(facility) != before[0]
    assert _row(snapshot) != before[1]
    # The frequency alone is the plant: dropping it hashes the same.
    facility.covenants = before[0]["covenants"]
    assert all("frequency" not in c for c in facility.covenants)
    assert _row(facility) == before[0]
