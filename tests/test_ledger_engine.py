import pytest
from datetime import datetime, timezone
from app.models.schemas import (
    ContactResponse,
    TransactionResponse,
    TransactionDirection,
    TransactionClassification,
    PaymentMethod,
    TransactionStatus,
    TransactionSource
)
from app.services.ledger_engine import LedgerCalculationEngine

@pytest.fixture
def sample_contact():
    now = datetime.now(timezone.utc)
    return ContactResponse(
        id="contact_rahul",
        user_id="user_123",
        name="Rahul Sharma",
        phone="+919876543210",
        created_at=now,
        updated_at=now
    )

def make_txn(
    txn_id: str,
    contact_id: str,
    amount: float,
    direction: TransactionDirection,
    classification: TransactionClassification,
    status: TransactionStatus = TransactionStatus.CONFIRMED,
    date: datetime = None
) -> TransactionResponse:
    now = date or datetime.now(timezone.utc)
    return TransactionResponse(
        id=txn_id,
        user_id="user_123",
        contact_id=contact_id,
        amount=amount,
        direction=direction,
        classification=classification,
        payment_method=PaymentMethod.GPAY,
        transaction_date=now,
        status=status,
        source=TransactionSource.MANUAL,
        confidence=1.0,
        created_at=now,
        updated_at=now
    )

def test_loan_given_and_partial_repayment(sample_contact):
    """Test scenario: User lends ₹2,000, friend returns ₹500. Balance should be ₹1,500 owed to user."""
    txns = [
        make_txn("t1", sample_contact.id, 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t2", sample_contact.id, 500.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.total_sent == 2000.0
    assert summary.total_received == 500.0
    assert summary.total_loans_given == 2000.0
    assert summary.repayments_received == 500.0
    assert summary.outstanding_receivable == 1500.0
    assert summary.outstanding_payable == 0.0
    assert summary.net_balance == 1500.0
    assert summary.contact.status == "pending"

def test_full_settlement(sample_contact):
    """Test scenario: Loan ₹1,000 fully returned via repayment or settlement."""
    txns = [
        make_txn("t1", sample_contact.id, 1000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t2", sample_contact.id, 1000.0, TransactionDirection.INCOMING, TransactionClassification.SETTLEMENT),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.outstanding_receivable == 0.0
    assert summary.outstanding_payable == 0.0
    assert summary.net_balance == 0.0
    assert summary.contact.status == "settled"

def test_borrowing_and_repaying(sample_contact):
    """Test scenario: User borrows ₹3,000 from friend, then repays ₹1,000. User owes ₹2,000."""
    txns = [
        make_txn("t1", sample_contact.id, 3000.0, TransactionDirection.INCOMING, TransactionClassification.BORROW),
        make_txn("t2", sample_contact.id, 1000.0, TransactionDirection.OUTGOING, TransactionClassification.REPAYMENT),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.total_sent == 1000.0
    assert summary.total_received == 3000.0
    assert summary.total_loans_borrowed == 3000.0
    assert summary.repayments_made == 1000.0
    assert summary.outstanding_receivable == 0.0
    assert summary.outstanding_payable == 2000.0
    assert summary.net_balance == -2000.0
    assert summary.contact.status == "pending"

def test_gifts_and_transfers_do_not_create_debt(sample_contact):
    """Test rule: Gifts and ordinary transfers must NEVER create receivable or payable balances."""
    txns = [
        make_txn("t1", sample_contact.id, 1500.0, TransactionDirection.OUTGOING, TransactionClassification.GIFT),
        make_txn("t2", sample_contact.id, 700.0, TransactionDirection.INCOMING, TransactionClassification.GIFT),
        make_txn("t3", sample_contact.id, 2500.0, TransactionDirection.OUTGOING, TransactionClassification.TRANSFER),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.total_sent == 4000.0
    assert summary.total_received == 700.0
    assert summary.outstanding_receivable == 0.0
    assert summary.outstanding_payable == 0.0
    assert summary.net_balance == 0.0
    assert summary.contact.status == "settled"

def test_shared_expenses(sample_contact):
    """Test scenario: User pays ₹800 shared expense for a friend."""
    txns = [
        make_txn("t1", sample_contact.id, 800.0, TransactionDirection.OUTGOING, TransactionClassification.SHARED_EXPENSE),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.outstanding_receivable == 800.0
    assert summary.outstanding_payable == 0.0
    assert summary.net_balance == 800.0

def test_bilateral_netting(sample_contact):
    """Test scenario: User lends ₹2,000, friend lends user ₹800. Net is ₹1,200 owed to user."""
    txns = [
        make_txn("t1", sample_contact.id, 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t2", sample_contact.id, 800.0, TransactionDirection.INCOMING, TransactionClassification.BORROW),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.outstanding_receivable == 1200.0
    assert summary.outstanding_payable == 0.0
    assert summary.net_balance == 1200.0

def test_unconfirmed_transactions_do_not_affect_ledger(sample_contact):
    """Test rule: Only CONFIRMED transactions mutate the ledger; pending_review or rejected do not."""
    txns = [
        make_txn("t1", sample_contact.id, 1000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, TransactionStatus.CONFIRMED),
        make_txn("t2", sample_contact.id, 5000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, TransactionStatus.PENDING_REVIEW),
        make_txn("t3", sample_contact.id, 3000.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT, TransactionStatus.REJECTED),
        make_txn("t4", sample_contact.id, 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, TransactionStatus.DUPLICATE),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)

    assert summary.outstanding_receivable == 1000.0
    assert summary.total_sent == 1000.0
    assert summary.total_received == 0.0
    assert summary.transaction_count == 1

def test_dashboard_kpis_aggregation():
    """Test overall user dashboard KPIs across multiple friends."""
    now = datetime.now(timezone.utc)
    c1 = ContactResponse(id="c1", user_id="u1", name="Rahul", created_at=now, updated_at=now)
    c2 = ContactResponse(id="c2", user_id="u1", name="Priya", created_at=now, updated_at=now)
    c3 = ContactResponse(id="c3", user_id="u1", name="Amit", created_at=now, updated_at=now)

    txns = [
        # c1 owes user 1,500
        make_txn("t1", "c1", 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t2", "c1", 500.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT),
        # user owes c2 1,000
        make_txn("t3", "c2", 1000.0, TransactionDirection.INCOMING, TransactionClassification.BORROW),
        # c3 settled
        make_txn("t4", "c3", 500.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t5", "c3", 500.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT),
    ]

    kpis = LedgerCalculationEngine.calculate_dashboard_kpis([c1, c2, c3], txns)

    assert kpis.total_sent == 2500.0        # t1(2000) + t4(500)
    assert kpis.total_received == 2000.0    # t2(500) + t3(1000) + t5(500)
    assert kpis.total_receivable == 1500.0  # Rahul owes 1500
    assert kpis.total_payable == 1000.0     # User owes Priya 1000
    assert kpis.total_outstanding == 2500.0 # 1500 + 1000
    assert kpis.people_tracked == 3
    assert len(kpis.friends_with_pending) == 2  # Rahul and Priya

def test_multi_currency_ledger_isolation(sample_contact):
    """Test that different currencies (INR, USD, EUR) are tracked in isolation without mixing."""
    now = datetime.now(timezone.utc)
    txns = [
        # INR transactions: Loan 2,000, Repay 500 -> Owed 1,500 INR
        make_txn("t1", sample_contact.id, 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        make_txn("t2", sample_contact.id, 500.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT),
        # USD transactions: Loan 100 USD -> Owed 100 USD
        TransactionResponse(
            id="t3",
            user_id="user_123",
            contact_id=sample_contact.id,
            amount=100.0,
            currency="USD",
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.LOAN,
            payment_method=PaymentMethod.BANK_TRANSFER,
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        )
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)
    
    assert "INR" in summary.balances_by_currency
    assert "USD" in summary.balances_by_currency
    assert summary.balances_by_currency["INR"]["receivable"] == 1500.0
    assert summary.balances_by_currency["USD"]["receivable"] == 100.0

def test_timeline_generation_and_running_balance(sample_contact):
    """Test that timeline items are generated with accurate running balances."""
    from datetime import timedelta
    t0 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(days=1)
    t2 = t0 + timedelta(days=2)

    txns = [
        make_txn("tx1", sample_contact.id, 1000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, date=t0),
        make_txn("tx2", sample_contact.id, 500.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, date=t1),
        make_txn("tx3", sample_contact.id, 300.0, TransactionDirection.INCOMING, TransactionClassification.REPAYMENT, date=t2),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)
    assert len(summary.timeline) == 3
    # Timeline is sorted reverse chronological (newest first)
    assert summary.timeline[0].id == "tx3"
    assert summary.timeline[0].running_balance_after == 1200.0  # 1000 + 500 - 300
    assert summary.timeline[1].id == "tx2"
    assert summary.timeline[1].running_balance_after == 1500.0
    assert summary.timeline[2].id == "tx1"
    assert summary.timeline[2].running_balance_after == 1000.0

def test_trust_metrics_calculation(sample_contact):
    """Test that trust & discipline metrics compute loans, partial repayments, and on-time rate."""
    now = datetime.now(timezone.utc)
    due = now
    txns = [
        make_txn("t1", sample_contact.id, 2000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN),
        TransactionResponse(
            id="t2",
            user_id="user_123",
            contact_id=sample_contact.id,
            amount=500.0,
            direction=TransactionDirection.INCOMING,
            classification=TransactionClassification.REPAYMENT,
            parent_loan_id="t1",
            due_date=due,
            payment_method=PaymentMethod.GPAY,
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        )
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)
    metrics = summary.contact.trust_metrics
    assert metrics is not None
    assert metrics.total_loans_given_count == 1
    assert metrics.partial_repayments_count == 1
    assert metrics.is_private_indicator is True

def test_disputed_transaction_isolation(sample_contact):
    """Test that transactions marked as DISPUTED do not mutate debt ledger balances."""
    txns = [
        make_txn("t1", sample_contact.id, 1000.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, TransactionStatus.CONFIRMED),
        make_txn("t2", sample_contact.id, 2500.0, TransactionDirection.OUTGOING, TransactionClassification.LOAN, TransactionStatus.DISPUTED),
    ]

    summary = LedgerCalculationEngine.calculate_contact_ledger(sample_contact, txns)
    # The 2500 disputed loan is ignored in debt calculation
    assert summary.outstanding_receivable == 1000.0
    assert summary.net_balance == 1000.0
