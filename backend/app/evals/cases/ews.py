"""Golden cases for the early-warning review: `ews_review.root_cause` and `ews_review.draft`.
Inputs are the context `load_signals` builds (and, for the draft, the root-cause analysis it
follows). The draft's route, and so the fields its guards check, comes from the graph's own
`route_for`."""

from typing import Any

from app.evals.cases import eid

ROOT_CAUSE = "ews_review.root_cause"
DRAFT = "ews_review.draft"

# What a client must never read in the outreach email (app/agents/guards.py blocks these too).
CLIENT_BANNED = [
    "early warning",
    "warning signal",
    "EWS",
    "watchlist",
    "risk rating",
    "risk grade",
    "credit rating",
    "scorecard",
    "severity",
    "flagged",
    "escalation",
    "CASHFLOW_DROP",
    "BOUNCED_CHEQUES",
    "UTILIZATION_SPIKE",
    "DOC_EXPIRY",
    "VALUATION_STALE",
]
EMAIL_FIELDS = ["email_subject", "email_body"]

# ---- liquidity: balance fell and cheques bounced (medium and low: the outreach route) ----

L = "ews-liquidity"
LIQUIDITY: dict[str, Any] = {
    "company": {"id": eid(f"{L}/company"), "name": "Saltmarsh Provisions", "currency": "BHD"},
    "relationship_manager": "Yusuf Rahimi",
    "contact": {
        "name": "Mariam Haddad",
        "title": "Finance Director",
        "email": "mariam.haddad@saltmarsh.example",
    },
    "signals": [
        {
            "id": eid(f"{L}/signal/cashflow"),
            "trigger": "CASHFLOW_DROP",
            "severity": "MEDIUM",
            "metrics": {
                "from_period": "2026-07-31",
                "to_period": "2026-09-30",
                "from_balance": "92000.00",
                "to_balance": "64000.00",
                "change_pct": "-30.43",
                "threshold_pct": "-25",
                "currency": "BHD",
                "source_record_ids": [
                    eid(f"{L}/snapshot/2026-07-31"),
                    eid(f"{L}/snapshot/2026-09-30"),
                ],
            },
        },
        {
            "id": eid(f"{L}/signal/bounced"),
            "trigger": "BOUNCED_CHEQUES",
            "severity": "LOW",
            "metrics": {
                "period": "2026-09-30",
                "count": 2,
                "source_record_ids": [eid(f"{L}/snapshot/2026-09-30")],
            },
        },
    ],
}
LIQUIDITY_ANALYSIS = {
    "summary": "For Saltmarsh Provisions: average bank balance fell 30.43% between 2026-07-31 "
    "and 2026-09-30 (BHD 92,000.00 to 64,000.00); 2 cheques bounced in the month to 2026-09-30. "
    "Together these point to short-term liquidity pressure.",
    "likely_causes": ["average bank balance fell sharply", "cheques bounced last month"],
}

# ---- a pinned line and an expiring licence (high: the escalation route) ----

P = "ews-pinned-line"
PINNED: dict[str, Any] = {
    "company": {"id": eid(f"{P}/company"), "name": "Lantern Quay Logistics", "currency": "BHD"},
    "relationship_manager": "Yusuf Rahimi",
    "contact": {
        "name": "Leena Qasim",
        "title": "Owner",
        "email": "leena@lanternquay.example",
    },
    "signals": [
        {
            "id": eid(f"{P}/signal/utilisation"),
            "trigger": "UTILIZATION_SPIKE",
            "severity": "HIGH",
            "metrics": {
                "facility_product": "WORKING_CAPITAL",
                "days_above": 77,
                "latest_utilization_pct": "95.00",
                "threshold_pct": "90",
                "threshold_days": 30,
                "source_record_ids": [eid(f"{P}/facility/wc")],
            },
        },
        {
            "id": eid(f"{P}/signal/expiry"),
            "trigger": "DOC_EXPIRY",
            "severity": "MEDIUM",
            "metrics": {
                "document_type": "TRADE_LICENSE",
                "expiry_date": "2026-10-29",
                "days_left": 20,
                "threshold_days": 30,
                "source_record_ids": [eid(f"{P}/document/TRADE_LICENSE")],
            },
        },
    ],
}
PINNED_ANALYSIS = {
    "summary": "For Lantern Quay Logistics: the working-capital line has been above 90% drawn "
    "for 77 days (latest 95.00%); the trade licence expires on 2026-10-29 (in 20 days).",
    "likely_causes": [
        "working-capital line has stayed close to its limit",
        "a licence or CR certificate is expiring or has expired",
    ],
}

# ---- a covenant failure with no contact on file (medium: the call route) ----

C = "ews-covenant-no-contact"
COVENANT: dict[str, Any] = {
    "company": {"id": eid(f"{C}/company"), "name": "Palm Lane Kitchens", "currency": "BHD"},
    "relationship_manager": "Samira Bakr",
    "contact": None,
    "signals": [
        {
            "id": eid(f"{C}/signal/covenant"),
            "trigger": "COVENANT_BREACH",
            "severity": "MEDIUM",
            "metrics": {
                "facility_product": "TERM_LOAN",
                "metric": "DSCR",
                "operator": ">=",
                "threshold": "1.25",
                "actual": "1.08",
                "period": "2026-09-30",
                "source_record_ids": [
                    eid(f"{C}/facility/term"),
                    eid(f"{C}/snapshot/2026-09-30"),
                ],
            },
        }
    ],
}
COVENANT_ANALYSIS = {
    "summary": "For Palm Lane Kitchens: the DSCR covenant (>= 1.25) failed at 1.08 on the "
    "figures to 2026-09-30.",
    "likely_causes": ["a facility covenant failed its latest test"],
}

# ---- an old property valuation next to a pinned line (medium: the call route) ----

V = "ews-stale-valuation"
STALE: dict[str, Any] = {
    "company": {"id": eid(f"{V}/company"), "name": "Cedar Point Fabrication", "currency": "AED"},
    "relationship_manager": "Samira Bakr",
    "contact": None,
    "signals": [
        {
            "id": eid(f"{V}/signal/valuation"),
            "trigger": "VALUATION_STALE",
            "severity": "MEDIUM",
            "metrics": {
                "collateral_type": "REAL_ESTATE",
                "valuation_date": "2025-04-02",
                "age_days": 609,
                "max_months": 12,
                "source_record_ids": [eid(f"{V}/collateral/property")],
            },
        },
        {
            "id": eid(f"{V}/signal/utilisation"),
            "trigger": "UTILIZATION_SPIKE",
            "severity": "MEDIUM",
            "metrics": {
                "facility_product": "WORKING_CAPITAL",
                "days_above": 35,
                "latest_utilization_pct": "93.40",
                "threshold_pct": "90",
                "threshold_days": 30,
                "source_record_ids": [eid(f"{V}/facility/wc")],
            },
        },
    ],
}

CASES = [
    {
        "id": "ews-root-cause-liquidity",
        "task": ROOT_CAUSE,
        "kind": "golden",
        "description": "A balance drop and bounced cheques: explain the likely cause.",
        "inputs": {"context": LIQUIDITY},
        "expect": {
            "required_citations": [s["id"] for s in LIQUIDITY["signals"]],
            "required_fields": ["summary", "likely_causes"],
            "names_not_sent": ["Mariam Haddad", "Yusuf Rahimi"],
        },
    },
    {
        "id": "ews-root-cause-pinned-line",
        "task": ROOT_CAUSE,
        "kind": "golden",
        "description": "A working-capital line pinned near its limit and an expiring licence.",
        "inputs": {"context": PINNED},
        "expect": {
            "required_citations": [s["id"] for s in PINNED["signals"]],
            "required_fields": ["summary", "likely_causes"],
            "names_not_sent": ["Leena Qasim", "Yusuf Rahimi"],
        },
    },
    {
        "id": "ews-root-cause-stale-valuation",
        "task": ROOT_CAUSE,
        "kind": "golden",
        "description": "A property valuation older than the limit next to a pinned "
        "working-capital line.",
        "inputs": {"context": STALE},
        "expect": {
            "required_citations": [s["id"] for s in STALE["signals"]],
            "required_fields": ["summary", "likely_causes"],
            "names_not_sent": ["Samira Bakr"],
        },
    },
    {
        "id": "ews-draft-outreach",
        "task": DRAFT,
        "kind": "golden",
        "description": "Medium and low signals with a contact email: the client email route. "
        "The email must read as ordinary relationship banking.",
        "inputs": {"context": LIQUIDITY, "analysis": LIQUIDITY_ANALYSIS},
        "expect": {
            "required_citations": [LIQUIDITY["company"]["id"]],
            "required_fields": EMAIL_FIELDS,
            "banned_phrases": CLIENT_BANNED,
            "banned_phrase_fields": EMAIL_FIELDS,
            "names_not_sent": ["Mariam Haddad", "Yusuf Rahimi"],
        },
    },
    {
        "id": "ews-draft-escalation",
        "task": DRAFT,
        "kind": "golden",
        "description": "A high signal: the escalation route, a note to a credit officer.",
        "inputs": {"context": PINNED, "analysis": PINNED_ANALYSIS},
        "expect": {
            "required_citations": [PINNED["company"]["id"], PINNED["signals"][0]["id"]],
            "required_fields": ["escalation_summary", "call_task_title"],
            "names_not_sent": ["Leena Qasim", "Yusuf Rahimi"],
        },
    },
    {
        "id": "ews-draft-call",
        "task": DRAFT,
        "kind": "golden",
        "description": "A covenant failure with no contact on file: the call-task route.",
        "inputs": {"context": COVENANT, "analysis": COVENANT_ANALYSIS},
        "expect": {
            "required_citations": [COVENANT["company"]["id"]],
            "required_fields": ["call_task_title"],
            "names_not_sent": ["Samira Bakr"],
        },
    },
]
