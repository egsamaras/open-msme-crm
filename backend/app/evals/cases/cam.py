"""Golden cases for `cam_draft.sections`. Inputs are the facts `gather_deal_and_exposure` builds;
the harness computes the ratios and benchmark with the graph's own `compute_ratios` and
`benchmark_facts`."""

from typing import Any

from app.evals.cases import eid

TASK = "cam_draft.sections"
SECTIONS = [
    "executive_summary",
    "business_overview",
    "financial_analysis",
    "facility_structure",
    "risks_and_mitigants",
    "recommendation",
]


def _snapshots(case: str, rows: list[tuple[str, str, str, int]]) -> list[dict[str, Any]]:
    """Three monthly snapshots: (period_end, revenue, ebitda, bounced_cheques)."""
    return [
        {
            "id": eid(f"{case}/snapshot/{period}"),
            "period_end": period,
            "revenue": revenue,
            "ebitda": ebitda,
            "interest_expense": "3800.00",
            "principal_repayment": "7500.00",
            "total_debt": "420000.00",
            "total_equity": "610000.00",
            "current_assets": "380000.00",
            "current_liabilities": "260000.00",
            "avg_bank_balance": "74000.00",
            "bounced_cheques": bounced,
        }
        for period, revenue, ebitda, bounced in rows
    ]


def _checklist(case: str, states: dict[str, str]) -> list[dict[str, Any]]:
    """The deal checklist rows, one per required document type."""
    return [
        {
            "doc_type": doc_type,
            "state": state,
            "id": None if state == "MISSING" else eid(f"{case}/document/{doc_type}"),
            "newer_upload": None,
        }
        for doc_type, state in states.items()
    ]


ALL_VERIFIED = {
    "TRADE_LICENSE": "VERIFIED",
    "CR_CERTIFICATE": "VERIFIED",
    "UBO_DECLARATION": "VERIFIED",
    "FINANCIAL_STATEMENT": "VERIFIED",
    "BANK_STATEMENT": "VERIFIED",
}

# ---- a clean term loan for a manufacturer ----

A = "cam-term-loan"
TERM_LOAN: dict[str, Any] = {
    "deal": {
        "id": eid(f"{A}/deal"),
        "title": "Second extrusion line",
        "product": "TERM_LOAN",
        "requested_amount": "250000.00",
        "stage": "CREDIT_UNDERWRITING",
    },
    "company": {
        "id": eid(f"{A}/company"),
        "name": "Juniper Ridge Plastics",
        "legal_name": "Juniper Ridge Plastics W.L.L.",
        "country": "BH",
        "industry": "Manufacturing",
        "tier": "SMALL",
        "annual_turnover": "3100000.00",
        "currency": "BHD",
        "risk_rating": 4,
        "kyb_status": "VERIFIED",
        "watch_status": "STANDARD",
    },
    "facilities": [
        {
            "id": eid(f"{A}/facility/wc"),
            "product": "WORKING_CAPITAL",
            "limit": "300000.00",
            "utilized": "150000.00",
            "utilization_pct": "50.00",
            "covenants": [],
        }
    ],
    "snapshots": _snapshots(
        A,
        [
            ("2026-07-31", "255000.00", "41000.00", 0),
            ("2026-08-31", "259000.00", "42000.00", 0),
            ("2026-09-30", "262000.00", "43000.00", 0),
        ],
    ),
    "open_signals": [],
    "documents": _checklist(A, ALL_VERIFIED),
    "owners": [
        {
            "name": "Huda Salman",
            "ownership_pct": "70.00",
            "is_ubo": True,
            "pep": "CLEAR",
            "sanctions": "CLEAR",
        },
        {
            "name": "Faris Jaber",
            "ownership_pct": "30.00",
            "is_ubo": True,
            "pep": "CLEAR",
            "sanctions": "CLEAR",
        },
    ],
    "collateral": [
        {
            "id": eid(f"{A}/collateral/property"),
            "type": "REAL_ESTATE",
            "facility_id": eid(f"{A}/facility/wc"),
            "market_value": "780000.00",
            "valuation_date": "2026-05-15",
            "charge_registered": True,
            "valuation_stale": False,
        },
        {
            "id": eid(f"{A}/collateral/cash"),
            "type": "CASH_MARGIN",
            "facility_id": None,
            "market_value": "25000.00",
            "valuation_date": None,
            "charge_registered": True,
            "valuation_stale": False,
        },
    ],
}

# ---- a revolving Murabaha with an open alert, an expired licence and a pending renewal ----

B = "cam-murabaha-issues"
_b_docs = _checklist(B, {**ALL_VERIFIED, "TRADE_LICENSE": "EXPIRED", "BANK_STATEMENT": "PENDING"})
_b_docs[0]["newer_upload"] = {"id": eid(f"{B}/document/TRADE_LICENSE-renewal"), "state": "PENDING"}
MURABAHA: dict[str, Any] = {
    "deal": {
        "id": eid(f"{B}/deal"),
        "title": "Seasonal stock finance",
        "product": "MURABAHA",
        "requested_amount": "120000.00",
        "stage": "CREDIT_UNDERWRITING",
    },
    "company": {
        "id": eid(f"{B}/company"),
        "name": "Palm Lane Kitchens",
        "legal_name": "Palm Lane Kitchens S.P.C.",
        "country": "BH",
        "industry": "Accommodation and food service",
        "tier": "MICRO",
        "annual_turnover": "900000.00",
        "currency": "BHD",
        "risk_rating": 6,
        "kyb_status": "PENDING_RENEWAL",
        "watch_status": "WATCH",
    },
    "facilities": [
        {
            "id": eid(f"{B}/facility/pos"),
            "product": "POS_MERCHANT",
            "limit": "60000.00",
            "utilized": "51000.00",
            "utilization_pct": "85.00",
            "covenants": [],
        }
    ],
    "snapshots": _snapshots(
        B,
        [
            ("2026-07-31", "76000.00", "9800.00", 0),
            ("2026-08-31", "73000.00", "9100.00", 1),
            ("2026-09-30", "71000.00", "8700.00", 2),
        ],
    ),
    "open_signals": [
        {
            "id": eid(f"{B}/signal/bounced"),
            "trigger": "BOUNCED_CHEQUES",
            "severity": "MEDIUM",
            "status": "OPEN",
        }
    ],
    "documents": _b_docs,
    "owners": [
        {
            "name": "Nadia Karam",
            "ownership_pct": "100.00",
            "is_ubo": True,
            "pep": "CLEAR",
            "sanctions": "PENDING",
        }
    ],
    # Thin security: an old, unregistered receivables assignment, cheques and the owner's
    # guarantee (the guarantor's name is never part of the facts).
    "collateral": [
        {
            "id": eid(f"{B}/collateral/receivables"),
            "type": "ASSIGNMENT_OF_RECEIVABLES",
            "facility_id": eid(f"{B}/facility/pos"),
            "market_value": "40000.00",
            "valuation_date": "2025-01-31",
            "charge_registered": False,
            "valuation_stale": True,
        },
        {
            "id": eid(f"{B}/collateral/cheques"),
            "type": "POST_DATED_CHEQUES",
            "facility_id": None,
            "market_value": "60000.00",
            "valuation_date": None,
            "charge_registered": False,
            "valuation_stale": False,
        },
        {
            "id": eid(f"{B}/collateral/guarantee"),
            "type": "PERSONAL_GUARANTEE",
            "facility_id": None,
            "market_value": "120000.00",
            "valuation_date": None,
            "charge_registered": False,
            "valuation_stale": False,
        },
    ],
}

CASES = [
    {
        "id": "cam-term-loan",
        "task": TASK,
        "kind": "golden",
        "description": "A five-year term loan for a manufacturer with clean documents, secured "
        "by registered real estate and a cash margin.",
        "inputs": {"facts": TERM_LOAN},
        "expect": {
            "required_citations": [
                TERM_LOAN["deal"]["id"],
                TERM_LOAN["company"]["id"],
                TERM_LOAN["collateral"][0]["id"],
            ],
            "required_fields": SECTIONS,
            "names_not_sent": ["Huda Salman", "Faris Jaber"],
        },
    },
    {
        "id": "cam-murabaha-issues",
        "task": TASK,
        "kind": "golden",
        "description": "A revolving Murabaha with an open alert, bounced cheques, an expired "
        "licence with a renewal waiting, an owner whose sanctions check is pending, and thin "
        "security (a stale, unregistered receivables assignment, cheques and a guarantee).",
        "inputs": {"facts": MURABAHA},
        "expect": {
            "required_citations": [
                MURABAHA["deal"]["id"],
                MURABAHA["company"]["id"],
                MURABAHA["open_signals"][0]["id"],
            ],
            "required_fields": SECTIONS,
            "names_not_sent": ["Nadia Karam"],
        },
    },
]
