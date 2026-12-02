"""Golden cases for `demo_followup.draft`. Inputs are the facts `fetch_context` builds."""

from typing import Any

from app.evals.cases import eid

TASK = "demo_followup.draft"

BUSY: dict[str, Any] = {
    "company": {"id": eid("demo-busy-line/company"), "name": "Saltmarsh Provisions"},
    "facilities": [
        {
            "id": eid("demo-busy-line/facility/wc"),
            "product": "WORKING_CAPITAL",
            "utilization_pct": "88.50",
        },
        {
            "id": eid("demo-busy-line/facility/lc"),
            "product": "TRADE_FINANCE_LC",
            "utilization_pct": "41.33",
        },
    ],
    "latest_snapshot": {
        "id": eid("demo-busy-line/snapshot/2026-09-30"),
        "period_end": "2026-09-30",
        "dscr": "1.62",
        "bounced_cheques": 0,
    },
}

NO_SNAPSHOT: dict[str, Any] = {
    "company": {"id": eid("demo-no-snapshot/company"), "name": "Orchid Lane Florists"},
    "facilities": [
        {
            "id": eid("demo-no-snapshot/facility/pos"),
            "product": "POS_MERCHANT",
            "utilization_pct": "63.00",
        }
    ],
}

CASES = [
    {
        "id": "demo-busy-line",
        "task": TASK,
        "kind": "golden",
        "description": "Two facilities, one heavily drawn, and a recent snapshot.",
        "inputs": {"facts": BUSY},
        "expect": {
            "required_citations": [BUSY["company"]["id"], BUSY["facilities"][0]["id"]],
            "required_fields": ["title", "rationale"],
        },
    },
    {
        "id": "demo-no-snapshot",
        "task": TASK,
        "kind": "golden",
        "description": "One facility and no financial snapshot on file.",
        "inputs": {"facts": NO_SNAPSHOT},
        "expect": {
            "required_citations": [NO_SNAPSHOT["company"]["id"]],
            "required_fields": ["title", "rationale"],
        },
    },
]
