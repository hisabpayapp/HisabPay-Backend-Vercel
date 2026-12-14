from typing import List, Optional
from datetime import datetime, timezone
from app.models.schemas import (
    TransactionResponse,
    ContactResponse,
    TransactionClassification,
    TransactionDirection,
    TransactionStatus,
    RepaymentSuggestion
)
from app.services.ledger_engine import LedgerCalculationEngine

class RepaymentDetector:
    """
    Intelligent Repayment Detection Engine.
    
    Identifies incoming transactions from contacts who currently have outstanding loans,
    and constructs user-confirmable repayment suggestions without automated silent debt erasure.
    """

    @classmethod
    def analyze_incoming_transaction(
        cls,
        incoming_amount: float,
        contact: ContactResponse,
        existing_transactions: List[TransactionResponse],
        incoming_txn_id: Optional[str] = None
    ) -> Optional[RepaymentSuggestion]:
        """
        Check if an incoming amount from a contact could be a partial or full repayment.
        """
        if incoming_amount <= 0:
            return None

        # 1. Calculate current ledger for contact
        summary = LedgerCalculationEngine.calculate_contact_ledger(contact, existing_transactions)
        
        # If the contact has no outstanding debt owed to user, it is not a repayment
        if summary.outstanding_receivable <= 0:
            return None

        # 2. Find prior outstanding loans given to this contact
        contact_loans = [
            t for t in existing_transactions
            if t.contact_id == contact.id
            and t.direction == TransactionDirection.OUTGOING
            and t.classification in [TransactionClassification.LOAN, TransactionClassification.SHARED_EXPENSE]
            and t.status == TransactionStatus.CONFIRMED
        ]

        if not contact_loans:
            return None

        # Sort loans by date (oldest first or nearest amount)
        # Check if an exact amount match exists
        exact_match = next((t for t in contact_loans if t.amount == incoming_amount), None)
        target_loan = exact_match or sorted(contact_loans, key=lambda t: t.transaction_date)[0]

        possible_remaining = max(0.0, round(summary.outstanding_receivable - incoming_amount, 2))

        msg = (
            f"Possible repayment detected from {contact.name}: received ₹{incoming_amount:,.2f}. "
            f"Current outstanding was ₹{summary.outstanding_receivable:,.2f}."
        )

        return RepaymentSuggestion(
            incoming_transaction_id=incoming_txn_id,
            amount=incoming_amount,
            contact_id=contact.id,
            contact_name=contact.name,
            previous_loan_id=target_loan.id,
            previous_loan_amount=target_loan.amount,
            previous_loan_date=target_loan.transaction_date,
            outstanding_before=summary.outstanding_receivable,
            possible_remaining_balance=possible_remaining,
            message=msg
        )

    @classmethod
    def find_all_pending_repayment_opportunities(
        cls,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse]
    ) -> List[RepaymentSuggestion]:
        """Scan transactions for incoming unlinked transfers that might be repayments."""
        suggestions: List[RepaymentSuggestion] = []
        contact_map = {c.id: c for c in contacts}

        # Look for recent incoming transfers that are classified as TRANSFER (not yet marked REPAYMENT)
        incoming_transfers = [
            t for t in transactions
            if t.direction == TransactionDirection.INCOMING
            and t.classification == TransactionClassification.TRANSFER
            and t.status == TransactionStatus.CONFIRMED
            and t.repayment_for_id is None
        ]

        for txn in incoming_transfers:
            contact = contact_map.get(txn.contact_id)
            if not contact:
                continue
            sug = cls.analyze_incoming_transaction(
                incoming_amount=txn.amount,
                contact=contact,
                existing_transactions=transactions,
                incoming_txn_id=txn.id
            )
            if sug:
                suggestions.append(sug)

        return suggestions
