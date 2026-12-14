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
from app.services.contact_matcher import ContactMatcher
from app.services.statement_parser import StatementParser
from app.services.repayment_detector import RepaymentDetector
from app.services.ai_service import HisabPayAIService

@pytest.fixture
def sample_contacts():
    now = datetime.now(timezone.utc)
    return [
        ContactResponse(id="c1", user_id="u1", name="Rahul Sharma", phone="+919876543210", upi_id="rahul@okaxis", created_at=now, updated_at=now),
        ContactResponse(id="c2", user_id="u1", name="Priya Patel", phone="+919123456780", upi_id="priya@ybl", created_at=now, updated_at=now),
        ContactResponse(id="c3", user_id="u1", name="Amit Verma", created_at=now, updated_at=now),
    ]

def test_contact_matcher_by_upi_id(sample_contacts):
    """Test contact matching by UPI ID embedded in narration."""
    desc = "UPI/412345678901/Transfer to rahul@okaxis/Payment"
    cid, name, conf = ContactMatcher.match_contact(desc, sample_contacts)
    assert cid == "c1"
    assert name == "Rahul Sharma"
    assert conf >= 0.95

def test_contact_matcher_by_phone(sample_contacts):
    """Test contact matching by phone number in narration."""
    desc = "P2A transfer to 9876543210 Ref 999888"
    cid, name, conf = ContactMatcher.match_contact(desc, sample_contacts)
    assert cid == "c1"
    assert name == "Rahul Sharma"
    assert conf >= 0.90

def test_contact_matcher_by_name(sample_contacts):
    """Test fuzzy and substring matching by name."""
    desc = "Paid to Priya Patel for Lunch"
    cid, name, conf = ContactMatcher.match_contact(desc, sample_contacts)
    assert cid == "c2"
    assert name == "Priya Patel"
    assert conf >= 0.85

def test_statement_parser_csv(sample_contacts):
    """Test parsing a bank CSV statement with debit, credit and duplicate detection."""
    csv_content = """Date,Narration,Chq/Ref No,Withdrawal,Deposit
15/05/2024,UPI-Paid to Rahul Sharma-rahul@okaxis,412345678901,500.00,
16/05/2024,UPI-Received from Priya Patel,412345678902,,1200.00
"""
    existing = []
    preview = StatementParser.parse_csv_content(csv_content, sample_contacts, existing)

    assert preview.total_rows_parsed == 2
    assert preview.valid_transactions == 2
    assert preview.duplicates_detected == 0
    assert preview.items[0].amount == 500.00
    assert preview.items[0].direction == TransactionDirection.OUTGOING
    assert preview.items[0].matched_contact_id == "c1"
    assert preview.items[1].amount == 1200.00
    assert preview.items[1].direction == TransactionDirection.INCOMING
    assert preview.items[1].matched_contact_id == "c2"

def test_statement_parser_duplicate_detection(sample_contacts):
    """Test duplicate detection against existing transactions."""
    now = datetime(2024, 5, 15, tzinfo=timezone.utc)
    existing_txn = TransactionResponse(
        id="ex1",
        user_id="u1",
        contact_id="c1",
        amount=500.00,
        direction=TransactionDirection.OUTGOING,
        classification=TransactionClassification.LOAN,
        payment_method=PaymentMethod.GPAY,
        reference_id="412345678901",
        transaction_date=now,
        status=TransactionStatus.CONFIRMED,
        source=TransactionSource.MANUAL,
        confidence=1.0,
        created_at=now,
        updated_at=now
    )

    csv_content = """Date,Narration,Chq/Ref No,Withdrawal,Deposit
15/05/2024,UPI-Paid to Rahul Sharma,412345678901,500.00,
"""
    preview = StatementParser.parse_csv_content(csv_content, sample_contacts, [existing_txn])
    assert preview.duplicates_detected == 1
    assert preview.items[0].is_duplicate is True

def test_repayment_detector(sample_contacts):
    """Test detecting incoming payment as repayment of past loan."""
    now = datetime(2024, 5, 10, tzinfo=timezone.utc)
    loan_txn = TransactionResponse(
        id="loan_1",
        user_id="u1",
        contact_id="c1",
        amount=1000.00,
        direction=TransactionDirection.OUTGOING,
        classification=TransactionClassification.LOAN,
        payment_method=PaymentMethod.GPAY,
        transaction_date=now,
        status=TransactionStatus.CONFIRMED,
        source=TransactionSource.MANUAL,
        confidence=1.0,
        created_at=now,
        updated_at=now
    )

    # Rahul sends 400
    rahul = sample_contacts[0]
    suggestion = RepaymentDetector.analyze_incoming_transaction(
        incoming_amount=400.0,
        contact=rahul,
        existing_transactions=[loan_txn]
    )

    assert suggestion is not None
    assert suggestion.contact_id == "c1"
    assert suggestion.amount == 400.0
    assert suggestion.outstanding_before == 1000.0
    assert suggestion.possible_remaining_balance == 600.0

def test_ai_assistant_rule_based_queries(sample_contacts):
    """Test AI assistant answers using ground-truth ledger data."""
    now = datetime(2024, 5, 10, tzinfo=timezone.utc)
    txns = [
        TransactionResponse(
            id="t1",
            user_id="u1",
            contact_id="c1",
            amount=2500.00,
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.LOAN,
            payment_method=PaymentMethod.GPAY,
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        )
    ]

    # Query 1: Who owes me the most?
    res1 = HisabPayAIService.query_ledger("Who owes me the most?", sample_contacts, txns)
    assert "Rahul Sharma" in res1.answer
    assert "2,500" in res1.answer

    # Query 2: Which friends have pending balances?
    res2 = HisabPayAIService.query_ledger("Which friends have pending balances?", sample_contacts, txns)
    assert "Rahul Sharma" in res2.answer

    # Query 3: How much did I send Rahul?
    res3 = HisabPayAIService.query_ledger("How much did I send Rahul Sharma?", sample_contacts, txns)
    assert "2,500" in res3.answer

def test_voice_transaction_parsing(sample_contacts):
    """Test parsing spoken voice transcription into a structured financial transaction."""
    raw_voice = "Lent 1200 rupees to Rahul Sharma via PhonePe for dinner"
    parsed = HisabPayAIService.parse_voice_transaction(raw_voice, sample_contacts)

    assert parsed.contact_name == "Rahul Sharma"
    assert parsed.contact_id == "c1"
    assert parsed.amount == 1200.0
    assert parsed.direction == TransactionDirection.OUTGOING
    assert parsed.classification == TransactionClassification.LOAN
    assert parsed.payment_method == PaymentMethod.PHONEPE
    assert parsed.confidence >= 0.90

def test_natural_language_search(sample_contacts):
    """Test searching transactions by contact, amount filters, and keywords."""
    now = datetime(2024, 5, 10, tzinfo=timezone.utc)
    txns = [
        TransactionResponse(
            id="t1",
            user_id="u1",
            contact_id="c1",
            amount=500.0,
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.SHARED_EXPENSE,
            payment_method=PaymentMethod.GPAY,
            category="Food & Dining",
            description="Dinner at Dominos",
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        ),
        TransactionResponse(
            id="t2",
            user_id="u1",
            contact_id="c2",
            amount=2500.0,
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.LOAN,
            payment_method=PaymentMethod.PHONEPE,
            category="Personal Loan",
            description="Flight ticket booking",
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        )
    ]

    # Search by category/keyword
    res1 = HisabPayAIService.search_transactions_nl("Dominos dinner", sample_contacts, txns)
    assert res1.total_matches == 1
    assert res1.transactions[0].id == "t1"

    # Search with amount filter
    res2 = HisabPayAIService.search_transactions_nl("over 1000", sample_contacts, txns)
    assert res2.total_matches == 1
    assert res2.transactions[0].id == "t2"

def test_anomaly_detection(sample_contacts):
    """Test detection of rapid duplicate risk and unusually large transactions."""
    now = datetime(2024, 5, 10, 12, 0, tzinfo=timezone.utc)
    from datetime import timedelta
    txns = [
        # Two identical transactions within 30 minutes
        TransactionResponse(
            id="t1",
            user_id="u1",
            contact_id="c1",
            amount=1500.0,
            currency="INR",
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.LOAN,
            payment_method=PaymentMethod.GPAY,
            transaction_date=now,
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        ),
        TransactionResponse(
            id="t2",
            user_id="u1",
            contact_id="c1",
            amount=1500.0,
            currency="INR",
            direction=TransactionDirection.OUTGOING,
            classification=TransactionClassification.LOAN,
            payment_method=PaymentMethod.GPAY,
            transaction_date=now + timedelta(minutes=15),
            status=TransactionStatus.CONFIRMED,
            source=TransactionSource.MANUAL,
            confidence=1.0,
            created_at=now,
            updated_at=now
        ),
    ]

    report = HisabPayAIService.detect_anomalies(sample_contacts, txns)
    assert report.total_anomalies >= 1
    assert any(a.anomaly_type == "rapid_repeat" for a in report.anomalies)

def test_group_debt_simplification():
    """Test Min-Cash-Flow debt simplification algorithm."""
    from app.api.groups import simplify_debts
    # 3 people: c1 is owed 400, c2 owes 200, c3 owes 200
    balances = {
        "c1": 400.0,
        "c2": -200.0,
        "c3": -200.0
    }
    names = {"c1": "Rahul", "c2": "Priya", "c3": "Amit"}
    settlements = simplify_debts(balances, names)

    assert len(settlements) == 2
    total_settled = sum(s.amount for s in settlements)
    assert total_settled == 400.0
    assert all(s.to_name == "Rahul" for s in settlements)
