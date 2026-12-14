from typing import List
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import (
    RepaymentSuggestion,
    RepaymentConfirmRequest,
    TransactionClassification,
    TransactionUpdate
)
from app.services.data_store import db
from app.services.repayment_detector import RepaymentDetector
from app.api.deps import get_current_user

router = APIRouter(prefix="/repayments", tags=["Smart Repayment Detection"])

@router.get("/suggestions", response_model=List[RepaymentSuggestion])
def get_repayment_suggestions(current_user: dict = Depends(get_current_user)):
    """Scan transactions for incoming payments from friends with outstanding loan balances."""
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    suggestions = RepaymentDetector.find_all_pending_repayment_opportunities(contacts, transactions)
    return suggestions

@router.post("/confirm")
def confirm_repayment(payload: RepaymentConfirmRequest, current_user: dict = Depends(get_current_user)):
    """
    Confirm an incoming transaction as repayment of a prior loan.
    Updates classification to REPAYMENT and links to loan ID.
    """
    user_id = current_user["uid"]
    txn = db.get_transaction(user_id, payload.transaction_id)
    if not txn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found.")

    if payload.confirmed:
        updated = db.update_transaction(user_id, payload.transaction_id, TransactionUpdate(
            classification=TransactionClassification.REPAYMENT,
            repayment_for_id=payload.repayment_for_id
        ))
        return {
            "status": "success",
            "message": "Repayment confirmed. Contact ledger and outstanding balances updated.",
            "transaction": updated
        }
    else:
        # Mark as confirmed transfer (not a debt repayment)
        updated = db.update_transaction(user_id, payload.transaction_id, TransactionUpdate(
            classification=TransactionClassification.TRANSFER
        ))
        return {
            "status": "success",
            "message": "Transaction marked as ordinary transfer. Ledger debt balances unchanged.",
            "transaction": updated
        }
