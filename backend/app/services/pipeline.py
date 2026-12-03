"""Deal pipeline rules: document checklist and who may move a deal where."""

from collections.abc import Iterable
from datetime import date
from typing import Literal

from app.models import Document
from app.models.enums import DealStage, DocumentType, Role, VerificationStatus
from app.schemas.crm import ChecklistItem, ChecklistState, NewerUpload
from app.services.ews_rules import documents_in_force

REQUIRED_DOCUMENTS: tuple[DocumentType, ...] = (
    DocumentType.TRADE_LICENSE,
    DocumentType.CR_CERTIFICATE,
    DocumentType.UBO_DECLARATION,
    DocumentType.FINANCIAL_STATEMENT,
    DocumentType.BANK_STATEMENT,
)

OPEN_STAGES = (
    DealStage.LEAD,
    DealStage.QUALIFICATION,
    DealStage.DOC_COLLECTION,
    DealStage.CREDIT_UNDERWRITING,
)

# APPROVAL is reached only by submitting a credit memo through the four-eyes approval flow
# (SPEC 4.2, graph 4). Out of APPROVAL a credit officer records the decision (a decline moves the
# deal to LOST) and DISBURSED is reached only by booking the facility (app/services/credit.py).
CREDIT_ROLES = frozenset({Role.CREDIT_OFFICER, Role.ADMIN})


def _doc_state(doc: Document, today: date) -> ChecklistState:
    if doc.expiry_date is not None and doc.expiry_date < today:
        return "EXPIRED"
    return doc.verification_status.value


def _newer_upload(docs: list[Document], held: Document) -> NewerUpload | None:
    """The newest pending or rejected upload added after `held`, the document in force."""
    newer = [
        d
        for d in docs
        if d.doc_type == held.doc_type
        and d.created_at > held.created_at
        and d.verification_status in (VerificationStatus.PENDING, VerificationStatus.REJECTED)
    ]
    if not newer:
        return None
    latest = max(newer, key=lambda d: d.created_at)
    state: Literal["PENDING", "REJECTED"] = (
        "PENDING" if latest.verification_status == VerificationStatus.PENDING else "REJECTED"
    )
    return NewerUpload(document_id=latest.id, state=state)


def build_checklist(documents: Iterable[Document], today: date) -> list[ChecklistItem]:
    """One row per required document type.

    The trade licence and CR certificate show the document in force (`documents_in_force`), so a
    newer pending, rejected or lapsed copy doesn't hide a valid verified one; a pending or rejected
    upload after it is noted as `newer_upload`. With nothing in force, and for the other types,
    the row shows the newest document of that type, whatever its status.
    """
    docs = list(documents)
    in_force = documents_in_force(docs)
    newest: dict[DocumentType, Document] = {}
    for doc in docs:
        current = newest.get(doc.doc_type)
        if current is None or doc.created_at > current.created_at:
            newest[doc.doc_type] = doc
    items = []
    for doc_type in REQUIRED_DOCUMENTS:
        if doc_type in in_force:
            expiry, held = in_force[doc_type]
            items.append(
                ChecklistItem(
                    doc_type=doc_type,
                    state="EXPIRED" if expiry < today else "VERIFIED",
                    document_id=held.id,
                    expiry_date=expiry,
                    newer_upload=_newer_upload(docs, held),
                )
            )
            continue
        found = newest.get(doc_type)
        items.append(
            ChecklistItem(
                doc_type=doc_type,
                state=_doc_state(found, today) if found else "MISSING",
                document_id=found.id if found else None,
                expiry_date=found.expiry_date if found else None,
                newer_upload=None,
            )
        )
    return items


def checklist_complete(items: Iterable[ChecklistItem]) -> bool:
    return all(i.state == VerificationStatus.VERIFIED.value for i in items)


def allowed_stages(current: DealStage, role: Role, *, decided: bool = False) -> list[DealStage]:
    """Stages this role may move a deal to by hand from `current`.

    RMs work the open stages. Credit officers act only once a deal is in APPROVAL, and only to
    LOST once the credit decision is recorded (the client walked away from an approval); never to
    DISBURSED, which only booking the facility reaches. Compliance can't move deals. Admin can do
    both.
    """
    if current in (DealStage.DISBURSED, DealStage.LOST):
        return []
    if current == DealStage.APPROVAL:
        return [DealStage.LOST] if role in CREDIT_ROLES and decided else []
    if role in (Role.RM, Role.ADMIN):
        return [s for s in (*OPEN_STAGES, DealStage.LOST) if s != current]
    return []
