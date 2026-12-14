from typing import List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, status, Depends, Query, Body
from app.models.schemas import (
    TransactionResponse,
    TransactionCreate,
    TransactionUpdate,
    TransactionStatus,
    TransactionDirection,
    TransactionClassification,
    TransactionSource,
    NotificationParseRequest,
    NotificationParseResponse,
    ScreenshotParseRequest,
    ScreenshotParseResponse,
    ReconciliationCandidate,
    ReconcileApplyRequest,
    ReconcileApplyResponse
)
from app.services.data_store import db
from app.services.statement_parser import StatementParser
from app.api.deps import get_current_user

router = APIRouter(prefix="/transactions", tags=["Transactions"])

@router.get("", response_model=List[TransactionResponse])
def get_transactions(
    contact_id: Optional[str] = Query(None),
    status: Optional[TransactionStatus] = Query(None),
    direction: Optional[TransactionDirection] = Query(None),
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["uid"]
    txns = db.get_transactions(
        user_id=user_id,
        contact_id=contact_id,
        status=status,
        direction=direction
    )
    return txns

@router.post("/parse-notification", response_model=NotificationParseResponse)
def parse_payment_notification(payload: NotificationParseRequest, current_user: dict = Depends(get_current_user)):
    """
    Parse an Android payment notification (Google Pay, PhonePe, Paytm, BHIM, Bank SMS).
    Identifies amount, direction, UTR/ref, source app, and matches contact.
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    parsed = StatementParser.parse_notification(
        title=payload.title,
        body=payload.body,
        package_name=payload.package_name,
        contacts=contacts
    )
    return parsed

@router.post("/parse-screenshot", response_model=ScreenshotParseResponse)
def parse_payment_screenshot(payload: ScreenshotParseRequest, current_user: dict = Depends(get_current_user)):
    """
    Parse OCR extracted text from a payment confirmation screenshot.
    Identifies app, amount, direction, reference, and matches contact.
    Marks record as UNVERIFIED until user confirms.
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    parsed = StatementParser.parse_screenshot_ocr(
        ocr_text=payload.ocr_text,
        contacts=contacts
    )
    return parsed

@router.get("/pending", response_model=List[TransactionResponse])
def get_pending_review_transactions(current_user: dict = Depends(get_current_user)):
    """Retrieve all transactions queued for user review/confirmation (from imports or notifications)."""
    user_id = current_user["uid"]
    return db.get_transactions(user_id=user_id, status=TransactionStatus.PENDING_REVIEW)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@router.get("/reconcile/candidates", response_model=List[ReconciliationCandidate])
def get_reconciliation_candidates(current_user: dict = Depends(get_current_user)):
    """
    Detect matching transactions across bank SMS, UPI notifications,
    statement imports, and manual records for user-confirmed reconciliation.
    """
    user_id = current_user["uid"]
    excluded = {TransactionStatus.REJECTED, TransactionStatus.REVERSED, TransactionStatus.DUPLICATE}
    txns = [t for t in db.get_transactions(user_id=user_id) if t.status not in excluded]

    candidates: List[ReconciliationCandidate] = []
    seen_pairs = set()

    def _source_rank(t: TransactionResponse) -> tuple:
        status_rank = 0 if t.status == TransactionStatus.CONFIRMED else (1 if t.status == TransactionStatus.RESOLVED else 2)
        src_order = {
            TransactionSource.STATEMENT_IMPORT: 0,
            TransactionSource.MANUAL: 1,
            TransactionSource.VOICE: 2,
            TransactionSource.NOTIFICATION: 3,
            TransactionSource.SYSTEM: 4,
        }
        return (status_rank, src_order.get(t.source, 5))

    for i in range(len(txns)):
        for j in range(i + 1, len(txns)):
            a, b = txns[i], txns[j]
            if a.direction != b.direction or a.currency != b.currency:
                continue
            tolerance = max(1.0, a.amount * 0.01)
            if abs(a.amount - b.amount) > tolerance:
                continue

            pair_key = tuple(sorted([a.id, b.id]))
            if pair_key in seen_pairs:
                continue

            ref_a = (a.reference_id or "").strip().lower()
            ref_b = (b.reference_id or "").strip().lower()
            delta_seconds = abs((_to_utc(a.transaction_date) - _to_utc(b.transaction_date)).total_seconds())

            reason = None
            confidence = 0.0
            if ref_a and ref_b and ref_a == ref_b:
                confidence = 0.98
                reason = f"Matching UTR / Ref ({a.reference_id.strip()}) across {a.source.value} and {b.source.value}"
            elif a.source != b.source and delta_seconds <= 48 * 3600:
                confidence = 0.89
                reason = f"Cross-source match ({a.source.value} vs {b.source.value}) for {a.currency} {a.amount:,.2f} within 48h"
            elif a.contact_id == b.contact_id and delta_seconds <= 6 * 3600:
                confidence = 0.81
                reason = f"Possible duplicate within 6h for {a.contact_name or 'contact'}"

            if reason:
                seen_pairs.add(pair_key)
                if _source_rank(a) <= _source_rank(b):
                    primary, matched = a, b
                else:
                    primary, matched = b, a
                candidates.append(
                    ReconciliationCandidate(
                        candidate_id=f"{primary.id}__{matched.id}",
                        primary_transaction=primary,
                        matched_transaction=matched,
                        match_reason=reason,
                        confidence=confidence,
                    )
                )

    candidates.sort(key=lambda item: item.confidence, reverse=True)
    return candidates[:25]


@router.post("/reconcile/merge", response_model=ReconcileApplyResponse)
def apply_reconciliation(
    payload: ReconcileApplyRequest,
    current_user: dict = Depends(get_current_user),
):
    """Apply user-confirmed reconciliation: mark duplicate or link as repayment."""
    user_id = current_user["uid"]
    if payload.primary_transaction_id == payload.duplicate_transaction_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cannot reconcile a transaction with itself.")

    primary = db.get_transaction(user_id, payload.primary_transaction_id)
    dup = db.get_transaction(user_id, payload.duplicate_transaction_id)
    if not primary or not dup:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="One or both transactions were not found.")

    if payload.action == "link_repayment":
        db.update_transaction(
            user_id,
            dup.id,
            TransactionUpdate(
                status=TransactionStatus.CONFIRMED,
                classification=TransactionClassification.REPAYMENT,
                repayment_for_id=primary.id,
                parent_loan_id=primary.id,
                notes=f"Reconciled as repayment linked to {primary.id}",
            ),
        )
        return ReconcileApplyResponse(
            status="reconciled",
            primary_transaction_id=primary.id,
            duplicate_transaction_id=dup.id,
            action="link_repayment",
            message="Linked matched transaction as repayment and updated ledger.",
        )

    if dup.reference_id and not primary.reference_id:
        db.update_transaction(
            user_id,
            primary.id,
            TransactionUpdate(reference_id=dup.reference_id),
        )

    db.update_transaction(
        user_id,
        dup.id,
        TransactionUpdate(
            status=TransactionStatus.DUPLICATE,
            notes=f"Reconciled as duplicate of {primary.id} ({primary.source.value})",
        ),
    )
    return ReconcileApplyResponse(
        status="reconciled",
        primary_transaction_id=primary.id,
        duplicate_transaction_id=dup.id,
        action="mark_duplicate",
        message="Marked matching record as duplicate; kept primary entry active.",
    )

@router.post("", response_model=TransactionResponse, status_code=status.HTTP_201_CREATED)
def create_transaction(txn_in: TransactionCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    # Verify contact exists
    contact = db.get_contact(user_id, txn_in.contact_id)
    if not contact:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Specified contact not found.")

    txn = db.create_transaction(user_id, txn_in)
    return txn

@router.get("/{transaction_id}", response_model=TransactionResponse)
def get_transaction(transaction_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    txn = db.get_transaction(user_id, transaction_id)
    if not txn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return txn

@router.put("/{transaction_id}", response_model=TransactionResponse)
def update_transaction(transaction_id: str, txn_in: TransactionUpdate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    updated = db.update_transaction(user_id, transaction_id, txn_in)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.post("/{transaction_id}/confirm", response_model=TransactionResponse)
def confirm_pending_transaction(transaction_id: str, current_user: dict = Depends(get_current_user)):
    """Confirm a pending-review transaction and apply it to the debt ledger."""
    user_id = current_user["uid"]
    existing = db.get_transaction(user_id, transaction_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    if existing.status == TransactionStatus.CONFIRMED:
        return existing
    if existing.status != TransactionStatus.PENDING_REVIEW:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Only pending-review transactions can be confirmed (current status: {existing.status.value}).")
    updated = db.update_transaction(user_id, transaction_id, TransactionUpdate(status=TransactionStatus.CONFIRMED))
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.post("/{transaction_id}/reject", response_model=TransactionResponse)
def reject_pending_transaction(transaction_id: str, current_user: dict = Depends(get_current_user)):
    """Reject a pending transaction while retaining it in transaction history."""
    user_id = current_user["uid"]
    existing = db.get_transaction(user_id, transaction_id)
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    if existing.status == TransactionStatus.REJECTED:
        return existing
    if existing.status != TransactionStatus.PENDING_REVIEW:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=f"Only pending-review transactions can be rejected (current status: {existing.status.value}).")
    updated = db.update_transaction(user_id, transaction_id, TransactionUpdate(status=TransactionStatus.REJECTED))
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.post("/{transaction_id}/dispute", response_model=TransactionResponse)
def dispute_transaction(
    transaction_id: str,
    reason: str = Body(..., embed=True),
    current_user: dict = Depends(get_current_user)
):
    """
    Mark a transaction as DISPUTED with an audit reason.
    Disputed transactions are immediately excluded from active debt calculations until resolved.
    """
    user_id = current_user["uid"]
    update = TransactionUpdate(
        status=TransactionStatus.DISPUTED,
        is_disputed=True,
        dispute_reason=reason
    )
    updated = db.update_transaction(user_id, transaction_id, update)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.post("/{transaction_id}/resolve-dispute", response_model=TransactionResponse)
def resolve_disputed_transaction(
    transaction_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Resolve a disputed transaction and restore it to CONFIRMED status."""
    user_id = current_user["uid"]
    update = TransactionUpdate(
        status=TransactionStatus.CONFIRMED,
        is_disputed=False
    )
    updated = db.update_transaction(user_id, transaction_id, update)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.post("/{transaction_id}/reverse", response_model=TransactionResponse)
def reverse_transaction(
    transaction_id: str,
    reason: Optional[str] = Body(None, embed=True),
    current_user: dict = Depends(get_current_user)
):
    """
    Mark a failed, reversed, or refunded payment as REVERSED.
    Zeroes its balance impact in the ledger.
    """
    user_id = current_user["uid"]
    update = TransactionUpdate(
        status=TransactionStatus.REVERSED,
        notes=f"Reversed: {reason}" if reason else "Payment reversed by bank"
    )
    updated = db.update_transaction(user_id, transaction_id, update)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return updated

@router.delete("/{transaction_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transaction(transaction_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    success = db.delete_transaction(user_id, transaction_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")
    return None
