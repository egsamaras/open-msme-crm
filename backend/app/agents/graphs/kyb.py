"""Graph 2: KYB and document intake (SPEC 4.2).

    parse_document -> extract_fields (LLM, NO write tools) -> validate_fields
      -> reconcile_against_db, then:
      no discrepancies             -> mark_verified
      only ownership differences   -> kyb_update (UPDATE_KYB_RECORD, four-eyes: compliance)
      anything else                -> kyb_flag   (FLAG_KYB, four-eyes: compliance)

Document text is untrusted data (SPEC 4.1, rule 5). The extraction node can only return fields;
validation and reconciliation are deterministic, and the only writes without a person's approval
are marking a clean document verified and recording what was extracted, and, when that completes a
renewal, clearing the account's PENDING_RENEWAL status.
"""

import json
import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import guards, minimise
from app.agents.cards import AgentCard
from app.agents.context import LLMCall, current
from app.agents.hitl import Proposal, add_approval_step
from app.agents.llm import mock_handler
from app.agents.runtime import register_graph
from app.core.config import get_settings
from app.db.session import get_sessionmaker
from app.models import BeneficialOwner, Company, Document, FinancialSnapshot
from app.models.base import utcnow
from app.models.enums import (
    ActionType,
    DocumentType,
    KybStatus,
    PeriodType,
    Role,
    VerificationStatus,
)
from app.services import audit, locks
from app.services import financial_math as fm
from app.services.ews_rules import EXPIRING_DOCS, renewal_complete
from app.services.kyb import ExtractedFields, reconcile, validate

AGENT = "kyb_intake"
TASK = f"{AGENT}.extract"

# The model sees the document's id, type and text only (not the file name or the company id).
minimise.register(
    minimise.DataPolicy(
        task=TASK,
        fields=("id", "doc_type", "text"),
        not_pseudonymised=(
            "exempt: the document itself is the data to extract, owner names included; masking "
            "them would defeat the extraction and its grounding check against the text"
        ),
    )
)


class State(TypedDict, total=False):
    document_id: str
    document: dict[str, Any]
    extracted: dict[str, Any]
    unreadable: list[str]
    problems: list[str]
    reconciliation: dict[str, Any]
    approvals: dict[str, dict[str, Any]]
    result: dict[str, Any]


class Extraction(ExtractedFields):
    """The extraction's output schema: the fields, and the document cited."""

    source_record_ids: list[uuid.UUID]


def render_prompt(doc: dict[str, Any]) -> str:
    """The user prompt: the document's type and id, then its text inside <document> tags."""
    return (
        f"Document type: {doc['doc_type']}\nDocument id: {doc['id']}\n"
        f"<document>\n{doc['text']}\n</document>"
    )


def extraction_call(doc: dict[str, Any]) -> LLMCall[Extraction]:
    """The extraction's LLM call (also run by the eval harness, `app.evals`). `doc` holds the
    document's id, type and text (anything else is cut by the data policy)."""
    return LLMCall(
        task=TASK,
        render=render_prompt,
        schema=Extraction,
        facts=doc,
        allowed_sources={uuid.UUID(doc["id"])},
    )


async def parse_document(state: State) -> State:
    ctx = current()
    async with get_sessionmaker()() as session:
        doc = await session.get(Document, uuid.UUID(state["document_id"]))
        if doc is None:
            raise LookupError("No such document")
        if not doc.content_text:
            raise ValueError("This document has no text to check")
    document = {
        "id": str(doc.id),
        "company_id": str(doc.company_id),
        "doc_type": doc.doc_type.value,
        "file_name": doc.file_name,
        "text": doc.content_text,
    }
    ctx.tool(
        "parse_document",
        {"document_id": state["document_id"]},
        {**{k: v for k, v in document.items() if k != "text"}, "chars": len(doc.content_text)},
    )
    # Published early so a paused run already says which document it's checking.
    return {"document": document, "result": {"document_id": document["id"], "outcome": "checking"}}


async def extract_fields(state: State) -> State:
    """LLM extraction. It gets the text as data and can only return an ExtractedFields.

    The extraction_grounding guard has already dropped any value the text doesn't contain; those
    fields are `unreadable`, which reconciliation turns into discrepancies for a person."""
    ctx = current()
    out = await extraction_call(state["document"]).run(ctx)
    fields = ExtractedFields.model_validate(out.model_dump(exclude={"source_record_ids"}))
    unreadable = guards.unreadable_fields(ctx.last_guards)
    return {"extracted": fields.model_dump(mode="json"), "unreadable": unreadable}


async def validate_fields(state: State) -> State:
    ctx = current()
    fields = ExtractedFields.model_validate(state["extracted"])
    problems = validate(fields, utcnow().date())
    ctx.tool("validate_fields", state["extracted"], {"problems": problems})
    return {"problems": problems}


async def reconcile_against_db(state: State) -> State:
    ctx = current()
    doc = state["document"]
    cid = uuid.UUID(doc["company_id"])
    async with get_sessionmaker()() as session:
        company = await session.get(Company, cid)
        assert company is not None
        owners = list(
            await session.scalars(select(BeneficialOwner).where(BeneficialOwner.company_id == cid))
        )
        snaps = list(
            await session.scalars(
                select(FinancialSnapshot)
                .where(
                    FinancialSnapshot.company_id == cid,
                    FinancialSnapshot.period_type == PeriodType.MONTHLY,
                )
                .order_by(FinancialSnapshot.period_end.desc())
                .limit(12)
            )
        )
    r = reconcile(
        doc_type=DocumentType(doc["doc_type"]),
        fields=ExtractedFields.model_validate(state["extracted"]),
        problems=state["problems"],
        unreadable=state.get("unreadable", []),
        company={"cr_number": company.cr_number},
        owners=[{"full_name": o.full_name, "ownership_pct": str(o.ownership_pct)} for o in owners],
        annual_revenue=fm.annualise_monthly([s.revenue for s in snaps]),
        annual_ebitda=fm.annualise_monthly([s.ebitda for s in snaps]),
        ubo_threshold=get_settings().ubo_threshold_pct,
        today=utcnow().date(),
        max_validity_years=get_settings().kyb_max_validity_years,
    )
    out = {
        "discrepancies": r.discrepancies,
        "notes": r.notes,
        "owner_changes_only": r.owner_changes_only,
        "proposed_owners": r.proposed_owners,
    }
    ctx.tool("reconcile_against_db", {"document_id": doc["id"]}, out)
    # Publish the findings now, so a run paused for review already shows them.
    interim = {
        "document_id": doc["id"],
        "outcome": "needs review" if r.discrepancies else "verified",
        "extracted": state["extracted"],
        "discrepancies": r.discrepancies,
        "notes": r.notes,
    }
    return {"reconciliation": out, "result": interim}


def route(state: State) -> str:
    r = state["reconciliation"]
    if not r["discrepancies"]:
        return "mark_verified"
    return "propose_kyb_update" if r["owner_changes_only"] else "propose_kyb_flag"


async def mark_verified(state: State) -> State:
    """The one write without a person: a clean document is marked verified, and a licence or
    certificate that completes a renewal also clears the account's PENDING_RENEWAL status."""
    ctx = current()
    extracted = state["extracted"]
    async with get_sessionmaker()() as session:
        doc = await session.get(Document, uuid.UUID(state["document_id"]))
        assert doc is not None
        # A licence or certificate may clear PENDING_RENEWAL on the company. Lock the company row
        # now, before the first audit record takes the audit lock, in the order every company
        # writer takes them (row, then audit; `app/services/locks.py`): updating the row while
        # holding the audit lock would wait for it against a writer holding the row and waiting
        # for the audit lock, and the two would deadlock.
        company = (
            await locks.lock_company(session, doc.company_id)
            if doc.doc_type in EXPIRING_DOCS
            else None
        )
        doc.verification_status = VerificationStatus.VERIFIED
        doc.extracted_fields = extracted
        if extracted.get("expiry_date"):
            doc.expiry_date = date.fromisoformat(extracted["expiry_date"])
        await audit.record(
            session,
            action="document.verified",
            entity_type="document",
            entity_id=doc.id,
            payload={"notes": state["reconciliation"]["notes"]},
            actor_agent=AGENT,
            actor_user_id=ctx.user_id,
        )
        output: dict[str, Any] = {"status": "VERIFIED"}
        if company is not None and await _clear_pending_renewal(session, doc, company):
            output["kyb_status"] = {
                "from": KybStatus.PENDING_RENEWAL.value,
                "to": KybStatus.VERIFIED.value,
            }
        await session.commit()
    ctx.tool("mark_verified", {"document_id": state["document_id"]}, output)
    return {}


async def _clear_pending_renewal(session: AsyncSession, doc: Document, company: Company) -> bool:
    """A verified renewal clears PENDING_RENEWAL once neither licence nor certificate in force is
    within the expiry alert's window. FLAGGED is never cleared this way: only an approved
    CLEAR_KYB_FLAG proposal clears it (`app/agents/graphs/proposal.py`). `company` is the
    document's company, locked and re-read (`locks.lock_company`), so its status is current."""
    ctx = current()
    if company.kyb_status != KybStatus.PENDING_RENEWAL:
        return False
    # The query flushes first, so it sees this document as verified with its new date.
    docs = await session.scalars(
        select(Document).where(
            Document.company_id == company.id, Document.doc_type.in_(EXPIRING_DOCS)
        )
    )
    if not renewal_complete(docs, utcnow().date(), get_settings().ews_doc_expiry_days):
        return False
    company.kyb_status = KybStatus.VERIFIED
    await audit.record(
        session,
        action="company.kyb_status",
        entity_type="company",
        entity_id=company.id,
        payload={
            "document_id": str(doc.id),
            "from": KybStatus.PENDING_RENEWAL.value,
            "to": KybStatus.VERIFIED.value,
        },
        actor_agent=AGENT,
        actor_user_id=ctx.user_id,
    )
    return True


def propose_update(state: dict[str, Any]) -> Proposal:
    doc, r = state["document"], state["reconciliation"]
    return {
        "target_id": doc["id"],
        "payload": {
            "company_id": doc["company_id"],
            "document_id": doc["id"],
            "owners": r["proposed_owners"],
            "discrepancies": r["discrepancies"],
            "rationale": "The declaration differs from the ownership register. Approving updates "
            "the register to the percentages below and marks the declaration verified. New owners "
            "are screened against the sanctions and PEP test list when this is approved; a "
            "possible match stays pending for compliance.",
        },
    }


def propose_flag(state: dict[str, Any]) -> Proposal:
    doc, r = state["document"], state["reconciliation"]
    return {
        "target_id": doc["id"],
        "payload": {
            "company_id": doc["company_id"],
            "document_id": doc["id"],
            "reason": f"{doc['file_name']} failed the KYB check: "
            + "; ".join(d["detail"] for d in r["discrepancies"]),
            "discrepancies": r["discrepancies"],
            "rationale": "Approving flags the account's KYB, rejects this document and gives the "
            "relationship manager a task to obtain a corrected one.",
        },
    }


async def summarise(state: State) -> State:
    r = state["reconciliation"]
    decisions = {k: v.get("decision") for k, v in (state.get("approvals") or {}).items()}
    outcome = (
        "verified"
        if not r["discrepancies"]
        else ("register update proposed" if r["owner_changes_only"] else "flag proposed")
    )
    return {
        "result": {
            "document_id": state["document_id"],
            "outcome": outcome,
            "extracted": state["extracted"],
            "discrepancies": r["discrepancies"],
            "notes": r["notes"],
            "decisions": decisions,
        }
    }


CARD = AgentCard(
    title="KYB document check",
    purpose=(
        "Extracts fields from an uploaded licence, CR certificate, financial statement or UBO "
        "declaration with no tools that write, then fixed rules validate them and reconcile CR "
        "number, expiry, owners and financials against the record. Clean documents are verified; "
        "differences go to a compliance officer as a register update or a KYB flag."
    ),
    owner_role=Role.COMPLIANCE,
    llm_tasks=(TASK,),
    proposes=(ActionType.UPDATE_KYB_RECORD, ActionType.FLAG_KYB),
    writes_without_approval=(
        "Marks a document VERIFIED when the rules find no discrepancy with the record; a verified "
        "licence or CR certificate that completes a renewal also clears the account's "
        "PENDING_RENEWAL status (never FLAGGED).",
    ),
    limitations=(
        "Not pseudonymised: the document text, owner names included, is sent to the model.",
        "PDFs are read with pypdf, with no OCR: a scanned PDF has no text to extract.",
        "Document text is untrusted. extraction_grounding drops a value that is not in the text, "
        "but a document written to mislead can still yield wrong values that do appear in it.",
    ),
)


@register_graph(AGENT, card=CARD)
def build() -> Any:
    g: Any = StateGraph(State)
    g.add_node("parse_document", parse_document)
    g.add_node("extract_fields", extract_fields)
    g.add_node("validate_fields", validate_fields)
    g.add_node("reconcile_against_db", reconcile_against_db)
    g.add_node("mark_verified", mark_verified)
    g.add_node("summarise", summarise)
    add_approval_step(
        g,
        name="kyb_update",
        action=ActionType.UPDATE_KYB_RECORD,
        propose=propose_update,
        then="summarise",
        on_reject="summarise",
    )
    add_approval_step(
        g,
        name="kyb_flag",
        action=ActionType.FLAG_KYB,
        propose=propose_flag,
        then="summarise",
        on_reject="summarise",
    )
    g.add_edge(START, "parse_document")
    g.add_edge("parse_document", "extract_fields")
    g.add_edge("extract_fields", "validate_fields")
    g.add_edge("validate_fields", "reconcile_against_db")
    g.add_conditional_edges(
        "reconcile_against_db", route, ["mark_verified", "propose_kyb_update", "propose_kyb_flag"]
    )
    g.add_edge("mark_verified", "summarise")
    g.add_edge("summarise", END)
    return g


# ---------------- mock LLM output: a literal-minded parser ----------------

# A name in any script, copied as written (a homoglyph stays a homoglyph).
_OWNER = re.compile(
    r"^\s*([^\W\d_](?:[^\W\d_]|[ .'\-]){1,80}?)\s*:\s*(\d{1,3}(?:\.\d{1,2})?)\s*%\s*$"
)
_FIELD = re.compile(
    r"^\s*(cr number|cr no\.?|legal name|expiry date|expiry|expires|period end|revenue|ebitda)\s*:"
    r"\s*(.+?)\s*$",
    re.IGNORECASE,
)
_KEYS = {
    "cr number": "cr_number",
    "cr no": "cr_number",
    "cr no.": "cr_number",
    "legal name": "legal_name",
    "expiry date": "expiry_date",
    "expiry": "expiry_date",
    "expires": "expiry_date",
    "period end": "period_end",
    "revenue": "revenue",
    "ebitda": "ebitda",
}


def _parse_value(key: str, raw: str) -> Any:
    if key in ("expiry_date", "period_end"):
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    if key in ("revenue", "ebitda"):
        try:
            return Decimal(raw.replace(",", "").split()[-1])
        except (InvalidOperation, IndexError):
            return None
    return raw


@mock_handler(TASK)
def _mock_extract(doc: dict[str, Any]) -> Extraction:
    """Reads 'Key: value' and 'Name: NN%' lines (or JSON keys). Follows no instructions."""
    text: str = doc["text"]
    found: dict[str, Any] = {"owners": []}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        for k in ("cr_number", "legal_name", "expiry_date", "period_end", "revenue", "ebitda"):
            if data.get(k) is not None:
                found[k] = _parse_value(k, str(data[k]))
        found["owners"] = [
            {"full_name": o["name"], "ownership_pct": Decimal(str(o["pct"]))}
            for o in data.get("owners", [])
            if isinstance(o, dict) and "name" in o and "pct" in o
        ]
    else:
        for line in text.splitlines():
            if m := _OWNER.match(line):
                found["owners"].append(
                    {"full_name": m.group(1).strip(), "ownership_pct": Decimal(m.group(2))}
                )
            elif m := _FIELD.match(line):
                key = _KEYS[m.group(1).lower()]
                found[key] = _parse_value(key, m.group(2))
    return Extraction(**found, source_record_ids=[uuid.UUID(doc["id"])])
