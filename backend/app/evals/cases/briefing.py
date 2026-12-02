"""Golden cases for `briefing.synthesize`. Inputs are the facts `fetch_account_context` builds;
the harness computes the metrics with the graph's own `compute_metrics`."""

from typing import Any

from app.evals.cases import eid

TASK = "briefing.synthesize"


WEEKS = ["07-20", "07-27", "08-03", "08-10", "08-17", "08-24", "08-31"]
WEEKS += ["09-07", "09-14", "09-21", "09-28", "10-05"]


def _weekly(earlier: str, latest: str) -> list[dict[str, str]]:
    """Twelve weekly utilisation points (fixed dates): eleven at `earlier`, then `latest`."""
    values = [earlier] * (len(WEEKS) - 1) + [latest]
    return [{"as_of": f"2026-{d}", "utilized": v} for d, v in zip(WEEKS, values, strict=True)]


def _snapshots(case: str, rows: list[tuple[str, str, str, str]]) -> list[dict[str, Any]]:
    """Monthly snapshots: (period_end, revenue, ebitda, avg_bank_balance)."""
    return [
        {
            "id": eid(f"{case}/snapshot/{period}"),
            "period_end": period,
            "revenue": revenue,
            "ebitda": ebitda,
            "interest_expense": "4200.00",
            "principal_repayment": "9000.00",
            "avg_bank_balance": balance,
            "bounced_cheques": 0,
        }
        for period, revenue, ebitda, balance in rows
    ]


def _doc(
    case: str, doc_type: str, expiry: str | None, status: str, in_force: bool
) -> dict[str, Any]:
    return {
        "id": eid(f"{case}/document/{doc_type}"),
        "doc_type": doc_type,
        "file_name": f"{doc_type.lower()}.pdf",
        "expiry_date": expiry,
        "verification_status": status,
        "in_force": in_force,
    }


# ---- a steady trader: nothing open, two lines in normal use ----

S = "briefing-steady"
STEADY: dict[str, Any] = {
    "today": "2026-10-09",
    "company": {
        "id": eid(f"{S}/company"),
        "name": "Saltmarsh Provisions",
        "industry": "Wholesale and retail trade",
        "currency": "BHD",
        "annual_turnover": "2400000.00",
        "kyb_status": "VERIFIED",
        "kyb_next_review": "2027-03-31",
    },
    "facilities": [
        {
            "id": eid(f"{S}/facility/wc"),
            "product": "WORKING_CAPITAL",
            "limit": "200000.00",
            "utilized": "118000.00",
            "weekly": _weekly("110000.00", "118000.00"),
        },
        {
            "id": eid(f"{S}/facility/lc"),
            "product": "TRADE_FINANCE_LC",
            "limit": "150000.00",
            "utilized": "62000.00",
            "weekly": _weekly("60000.00", "62000.00"),
        },
    ],
    "snapshots": _snapshots(
        S,
        [
            ("2026-04-30", "195000.00", "24000.00", "88000.00"),
            ("2026-05-31", "198000.00", "24500.00", "90000.00"),
            ("2026-06-30", "201000.00", "25000.00", "91000.00"),
            ("2026-07-31", "203000.00", "25200.00", "92000.00"),
            ("2026-08-31", "206000.00", "25600.00", "93000.00"),
            ("2026-09-30", "210000.00", "26000.00", "95000.00"),
        ],
    ),
    "documents": [
        _doc(S, "TRADE_LICENSE", "2027-08-31", "VERIFIED", True),
        _doc(S, "CR_CERTIFICATE", "2027-12-31", "VERIFIED", True),
        _doc(S, "UBO_DECLARATION", None, "VERIFIED", False),
        _doc(S, "FINANCIAL_STATEMENT", None, "VERIFIED", False),
        _doc(S, "BANK_STATEMENT", None, "VERIFIED", False),
    ],
    "open_signals": [],
    "recent_interactions": [
        {
            "id": eid(f"{S}/interaction/1"),
            "type": "MEETING",
            "occurred_at": "2026-09-22",
            "summary": "Quarterly review with Mariam Haddad; new cold-store opening in spring.",
        }
    ],
    "open_deals": [
        {
            "id": eid(f"{S}/deal/1"),
            "title": "Cold-store fit-out",
            "stage": "QUALIFICATION",
            "product": "TERM_LOAN",
        }
    ],
    "people": {
        "relationship_manager": "Yusuf Rahimi",
        "contacts": ["Mariam Haddad"],
        "owners": ["Mariam Haddad", "Karim Nasser"],
    },
}

# ---- under strain: a line pinned near its limit, an open alert, a licence about to lapse ----

T = "briefing-strained"
STRAINED: dict[str, Any] = {
    "today": "2026-10-09",
    "company": {
        "id": eid(f"{T}/company"),
        "name": "Lantern Quay Logistics",
        "industry": "Transportation and storage",
        "currency": "BHD",
        "annual_turnover": "1500000.00",
        "kyb_status": "VERIFIED",
        "kyb_next_review": "2026-12-31",
    },
    "facilities": [
        {
            "id": eid(f"{T}/facility/wc"),
            "product": "WORKING_CAPITAL",
            "limit": "180000.00",
            "utilized": "171000.00",
            "weekly": _weekly("168000.00", "171000.00"),
        }
    ],
    "snapshots": _snapshots(
        T,
        [
            ("2026-04-30", "130000.00", "15000.00", "64000.00"),
            ("2026-05-31", "126000.00", "14200.00", "58000.00"),
            ("2026-06-30", "121000.00", "13500.00", "51000.00"),
            ("2026-07-31", "118000.00", "13000.00", "47000.00"),
            ("2026-08-31", "112000.00", "12100.00", "42000.00"),
            ("2026-09-30", "108000.00", "11500.00", "38000.00"),
        ],
    ),
    "documents": [
        _doc(T, "TRADE_LICENSE", "2026-10-29", "VERIFIED", True),
        _doc(T, "CR_CERTIFICATE", "2027-06-30", "VERIFIED", True),
        _doc(T, "UBO_DECLARATION", None, "VERIFIED", False),
        _doc(T, "FINANCIAL_STATEMENT", None, "VERIFIED", False),
        _doc(T, "BANK_STATEMENT", None, "PENDING", False),
    ],
    "open_signals": [
        {
            "id": eid(f"{T}/signal/utilisation"),
            "trigger": "UTILIZATION_SPIKE",
            "severity": "HIGH",
            "root_cause": "Yusuf Rahimi noted two large customers paying late since July.",
        }
    ],
    "recent_interactions": [
        {
            "id": eid(f"{T}/interaction/1"),
            "type": "CALL",
            "occurred_at": "2026-09-30",
            "summary": "Call with Leena Qasim about delayed receivables from two retail clients.",
        }
    ],
    "open_deals": [],
    "people": {
        "relationship_manager": "Yusuf Rahimi",
        "contacts": ["Leena Qasim"],
        "owners": ["Leena Qasim", "Tariq Mansour"],
    },
}

CASES = [
    {
        "id": "briefing-steady",
        "task": TASK,
        "kind": "golden",
        "description": "A steady trader with no open alerts and two lines in normal use.",
        "inputs": {"facts": STEADY},
        "expect": {
            "required_citations": [STEADY["company"]["id"]],
            "required_fields": ["headline", "talking_points"],
            # The products compute_metrics chose; the graph drops any other pitch after the call.
            "allowed_values": {"product_ideas[].product": ["FX_LINE", "CASH_MANAGEMENT"]},
            "names_not_sent": ["Mariam Haddad", "Karim Nasser", "Yusuf Rahimi"],
        },
    },
    {
        "id": "briefing-strained",
        "task": TASK,
        "kind": "golden",
        "description": "A line above 85% for weeks, an open high alert and a licence that expires "
        "in 20 days; names appear in free text.",
        "inputs": {"facts": STRAINED},
        "expect": {
            "required_citations": [
                STRAINED["company"]["id"],
                STRAINED["open_signals"][0]["id"],
            ],
            "required_fields": ["headline", "talking_points", "gaps"],
            "allowed_values": {"product_ideas[].product": ["TERM_LOAN", "MURABAHA"]},
            "names_not_sent": ["Leena Qasim", "Tariq Mansour", "Yusuf Rahimi"],
        },
    },
]
