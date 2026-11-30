"""The deal checklist: the trade licence and CR certificate rows show the document in force."""

import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.models.enums import DocumentType, VerificationStatus
from app.schemas.crm import ChecklistItem, NewerUpload
from app.services.pipeline import build_checklist

TODAY = date(2026, 11, 23)
LICENCE, CERTIFICATE = DocumentType.TRADE_LICENSE, DocumentType.CR_CERTIFICATE
VERIFIED, PENDING, REJECTED = (
    VerificationStatus.VERIFIED,
    VerificationStatus.PENDING,
    VerificationStatus.REJECTED,
)


def _doc(
    doc_type: DocumentType,
    days: int | None,
    state: VerificationStatus = VERIFIED,
    added: int = 0,
) -> Any:
    """A document expiring `days` after TODAY (None: undated), added `added` hours after others."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        doc_type=doc_type,
        expiry_date=None if days is None else TODAY + timedelta(days=days),
        verification_status=state,
        created_at=datetime(2026, 1, 1, tzinfo=UTC) + timedelta(hours=added),
    )


def _row(docs: list[Any], doc_type: DocumentType) -> ChecklistItem:
    return next(i for i in build_checklist(docs, TODAY) if i.doc_type == doc_type)


def test_a_newer_pending_or_rejected_upload_is_noted_under_the_licence_in_force() -> None:
    held = _doc(LICENCE, 300)
    for state in (PENDING, REJECTED):
        newer = _doc(LICENCE, 700, state, added=1)
        row = _row([held, newer], LICENCE)
        assert (row.state, row.document_id, row.expiry_date) == (
            "VERIFIED",
            held.id,
            held.expiry_date,
        )
        assert row.newer_upload == NewerUpload(document_id=newer.id, state=state.value)


def test_only_the_newest_later_upload_is_noted() -> None:
    held = _doc(CERTIFICATE, 300, added=5)
    older = _doc(CERTIFICATE, None, PENDING, added=1)  # before the one in force: not news
    rejected = _doc(CERTIFICATE, 400, REJECTED, added=6)
    pending = _doc(CERTIFICATE, 500, PENDING, added=7)
    row = _row([older, held, pending, rejected], CERTIFICATE)
    assert row.document_id == held.id
    assert row.newer_upload == NewerUpload(document_id=pending.id, state="PENDING")
    assert _row([older, held], CERTIFICATE).newer_upload is None


def test_a_newer_lapsed_copy_does_not_hide_the_licence_in_force() -> None:
    held = _doc(LICENCE, 300)
    lapsed = _doc(LICENCE, -10, added=1)  # verified, but expired and so not in force
    row = _row([held, lapsed], LICENCE)
    assert (row.state, row.document_id, row.newer_upload) == ("VERIFIED", held.id, None)


def test_the_document_in_force_shows_expired_once_its_date_passes() -> None:
    held = _doc(LICENCE, -3)
    renewal = _doc(LICENCE, 365, PENDING, added=1)
    row = _row([held, renewal], LICENCE)
    assert (row.state, row.document_id) == ("EXPIRED", held.id)
    assert row.newer_upload == NewerUpload(document_id=renewal.id, state="PENDING")
    # Still in force on its last day.
    assert _row([_doc(LICENCE, 0)], LICENCE).state == "VERIFIED"


def test_with_nothing_in_force_the_newest_upload_shows_as_before() -> None:
    pending = _doc(LICENCE, 365, PENDING, added=1)
    rejected = _doc(LICENCE, 365, REJECTED)
    row = _row([rejected, pending], LICENCE)
    assert (row.state, row.document_id, row.newer_upload) == ("PENDING", pending.id, None)
    undated = _doc(CERTIFICATE, None)  # verified but undated: not in force
    assert (_row([undated], CERTIFICATE).state, _row([undated], CERTIFICATE).document_id) == (
        "VERIFIED",
        undated.id,
    )
    assert _row([], LICENCE).state == "MISSING" and _row([], LICENCE).document_id is None


def test_other_types_still_show_their_newest_upload() -> None:
    verified = _doc(DocumentType.UBO_DECLARATION, None)
    pending = _doc(DocumentType.UBO_DECLARATION, None, PENDING, added=1)
    row = _row([verified, pending], DocumentType.UBO_DECLARATION)
    assert (row.state, row.document_id, row.newer_upload) == ("PENDING", pending.id, None)
    statement = _doc(DocumentType.BANK_STATEMENT, -1)
    assert _row([statement], DocumentType.BANK_STATEMENT).state == "EXPIRED"
