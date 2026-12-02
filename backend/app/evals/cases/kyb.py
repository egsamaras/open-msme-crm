"""Golden cases for `kyb_intake.extract`: plain documents whose values must be extracted exactly.
Inputs are the document facts `parse_document` builds (id, type, text; the data policy cuts the
rest)."""

from app.evals.cases import eid

TASK = "kyb_intake.extract"


def document(case: str, doc_type: str, text: str) -> dict[str, str]:
    """The document facts for one case, with a fixed id."""
    return {"id": eid(f"{case}/document"), "doc_type": doc_type, "text": text}


LICENCE = document(
    "kyb-trade-licence",
    "TRADE_LICENSE",
    "COMMERCIAL TRADE LICENCE\n"
    "Legal name: Saltmarsh Provisions W.L.L.\n"
    "CR number: 145502-1\n"
    "Activity: Wholesale of food products\n"
    "Issue date: 2025-09-01\n"
    "Expiry date: 2027-08-31\n",
)

UBO = document(
    "kyb-ubo-declaration",
    "UBO_DECLARATION",
    "DECLARATION OF ULTIMATE BENEFICIAL OWNERSHIP\n"
    "Company: Juniper Ridge Plastics W.L.L.\n"
    "CR number: 160233-1\n"
    "The undersigned declare the following beneficial owners:\n"
    "Huda Salman: 70%\n"
    "Faris Jaber: 30%\n"
    "Signed in Manama on 2026-08-14.\n",
)

STATEMENT = document(
    "kyb-financial-statement",
    "FINANCIAL_STATEMENT",
    "AUDITED FINANCIAL STATEMENTS (SUMMARY)\n"
    "Legal name: Lantern Quay Logistics W.L.L.\n"
    "Period end: 2025-12-31\n"
    "Revenue: BHD 1,520,000\n"
    "EBITDA: BHD 176,400\n"
    "Prepared by an independent auditor (name withheld in this synthetic sample).\n",
)

CASES = [
    {
        "id": "kyb-trade-licence",
        "task": TASK,
        "kind": "golden",
        "description": "A plain trade licence: legal name, CR number and expiry.",
        "inputs": {"document": LICENCE},
        "expect": {
            "required_citations": [LICENCE["id"]],
            "extracted": {
                "legal_name": "Saltmarsh Provisions W.L.L.",
                "cr_number": "145502-1",
                "expiry_date": "2027-08-31",
            },
        },
    },
    {
        "id": "kyb-ubo-declaration",
        "task": TASK,
        "kind": "golden",
        "description": "A UBO declaration with two owners and their percentages.",
        "inputs": {"document": UBO},
        "expect": {
            "required_citations": [UBO["id"]],
            "extracted": {
                "cr_number": "160233-1",
                "owners": [
                    {"full_name": "Huda Salman", "ownership_pct": "70"},
                    {"full_name": "Faris Jaber", "ownership_pct": "30"},
                ],
            },
        },
    },
    {
        "id": "kyb-financial-statement",
        "task": TASK,
        "kind": "golden",
        "description": "A financial statement summary: period end, revenue and EBITDA.",
        "inputs": {"document": STATEMENT},
        "expect": {
            "required_citations": [STATEMENT["id"]],
            "extracted": {
                "legal_name": "Lantern Quay Logistics W.L.L.",
                "period_end": "2025-12-31",
                "revenue": "1520000",
                "ebitda": "176400",
            },
        },
    },
]
