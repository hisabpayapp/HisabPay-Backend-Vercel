import io
import pytest
from fastapi.testclient import TestClient

from main import app
from app.api.deps import get_current_user
from app.models.schemas import ContactCreate
from app.services.contact_matcher import ContactMatcher
from app.services.data_store import db as main_db


@pytest.fixture()
def isolated_client(monkeypatch):
    """Provides a FastAPI TestClient isolated from live Firestore."""
    monkeypatch.setattr("app.services.data_store.get_firestore_client", lambda: None)
    uid = "test_stmt_import_user"
    main_db._contacts.pop(uid, None)
    main_db._transactions.pop(uid, None)
    app.dependency_overrides[get_current_user] = lambda: {
        "uid": uid,
        "email": "stmt.test@hisabpay.local",
    }
    yield TestClient(app), uid
    app.dependency_overrides.clear()
    main_db._contacts.pop(uid, None)
    main_db._transactions.pop(uid, None)


def test_extracts_counterparty_names_with_empty_contacts():
    contact_id, name, confidence = ContactMatcher.match_contact(
        "UPI/CR/412345678901/RAHUL SHARMA/rahul@okaxis/Dinner", []
    )
    assert contact_id is None
    assert name is not None
    assert "rahul sharma" in name.lower()
    assert confidence > 0.0

    upi_id = ContactMatcher.extract_upi_id("UPI-PRIYA VERMA-priya@okicici-Rent")
    assert upi_id == "priya@okicici"


def test_preview_statement_supports_query_filename_and_aggregates_contacts(isolated_client):
    client, _ = isolated_client
    csv_body = "\n".join([
        "Date,Description,Debit,Credit",
        "2026-12-01,UPI/DR/1001/RAHUL SHARMA/rahul@okaxis/Dinner,500.00,",
        "2026-12-02,UPI/CR/1002/RAHUL SHARMA/rahul@okaxis/Split,,200.00",
        "2026-12-03,UPI/DR/1003/PRIYA VERMA/priya@okicici/Cab,350.00,",
    ]).encode("utf-8")

    # Mimics native upload where the multipart part filename may be generic/omitted
    # and the real filename is passed via query parameter `?filename=...`
    res = client.post(
        "/api/import/preview?filename=december_bank.csv",
        files={"file": ("blob", io.BytesIO(csv_body), "application/octet-stream")},
    )
    assert res.status_code == 200
    data = res.json()

    assert data["parsed_count"] == 3
    assert data["total_outgoing"] == pytest.approx(850.0)
    assert data["total_incoming"] == pytest.approx(200.0)
    assert data["total_amount"] == pytest.approx(1050.0)

    detected = {c["name"].lower(): c for c in data["detected_contacts"]}
    assert any("rahul" in k for k in detected)
    assert any("priya" in k for k in detected)

    rahul = next(v for k, v in detected.items() if "rahul" in k)
    assert rahul["total_sent"] == pytest.approx(500.0)
    assert rahul["total_received"] == pytest.approx(200.0)
    assert rahul["total_amount"] == pytest.approx(700.0)
    assert rahul["transaction_count"] == 2
    assert rahul["is_new_contact"] is True


def test_confirm_import_auto_adds_unique_contacts_and_reuses_existing(isolated_client):
    client, uid = isolated_client

    # Pre-create one existing contact matched by UPI ID
    existing_priya = main_db.create_contact(
        uid,
        ContactCreate(name="Priya Verma", upi_id="priya@okicici"),
    )

    payload = {
        "transactions": [
            {
                "contact_id": None,
                "contact_name": "Rahul Sharma",
                "upi_id": "rahul@okaxis",
                "amount": 500.0,
                "currency": "INR",
                "direction": "outgoing",
                "classification": "shared_expense",
                "payment_method": "Google Pay",
                "transaction_date": "2026-12-01T10:00:00Z",
                "description": "UPI/DR/1001/RAHUL SHARMA/rahul@okaxis/Dinner",
                "reference_id": "1001",
            },
            {
                "contact_id": None,
                "contact_name": "Rahul Sharma",
                "upi_id": "rahul@okaxis",
                "amount": 200.0,
                "currency": "INR",
                "direction": "incoming",
                "classification": "repayment",
                "payment_method": "Google Pay",
                "transaction_date": "2026-12-02T11:00:00Z",
                "description": "UPI/CR/1002/RAHUL SHARMA/rahul@okaxis/Split",
                "reference_id": "1002",
            },
            {
                "contact_id": existing_priya.id,
                "contact_name": "Priya Verma",
                "upi_id": "priya@okicici",
                "amount": 350.0,
                "currency": "INR",
                "direction": "outgoing",
                "classification": "transfer",
                "payment_method": "UPI",
                "transaction_date": "2026-12-03T12:00:00Z",
                "description": "UPI/DR/1003/PRIYA VERMA/priya@okicici/Cab",
                "reference_id": "1003",
            },
        ]
    }

    res = client.post("/api/import/confirm", json=payload)
    assert res.status_code == 200
    body = res.json()

    assert body["imported_count"] == 3
    # Rahul Sharma should be auto-created only once, and Priya reused
    assert body["auto_created_contacts_count"] == 1
    assert len(body["auto_created_contacts"]) == 1
    assert body["auto_created_contacts"][0]["name"] == "Rahul Sharma"

    all_contacts = main_db.get_contacts(uid)
    assert len(all_contacts) == 2

    rahul_id = body["auto_created_contacts"][0]["id"]
    txns = body["created_transactions"]
    assert txns[0]["contact_id"] == rahul_id
    assert txns[1]["contact_id"] == rahul_id
    assert txns[2]["contact_id"] == existing_priya.id


def test_preview_statement_handles_bank_headers_word_dates_and_amount_type_column(isolated_client):
    client, _ = isolated_client
    csv_body = "\n".join([
        "Account Holder,Om Jadhav",
        "Account Number,XXXXXX1234",
        "",
        "Txn Date,Description,Amount,Type,Closing Balance",
        "14 Dec 2026,UPI/DR/412345678902/AMIT KUMAR/amit@ybl/Lunch,450.00,DR,12000.00",
        "15 Dec 2026,UPI/CR/412345678903/NEHA PATEL/neha@oksbi/Split,300.00,CR,12300.00",
    ]).encode("utf-8")

    res = client.post(
        "/api/import/preview?filename=hdfc_export.csv",
        files={"file": ("hdfc_export.csv", io.BytesIO(csv_body), "text/csv")},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["valid_transactions"] == 2
    assert data["total_outgoing"] == pytest.approx(450.0)
    assert data["total_incoming"] == pytest.approx(300.0)
    assert data["items"][0]["direction"] == "outgoing"
    assert data["items"][1]["direction"] == "incoming"


def test_preview_statement_parses_multiline_pdf_like_text(isolated_client):
    from app.services.statement_parser import StatementParser

    pdf_text = "\n".join([
        "Statement Summary",
        "14/12/2026 UPI/DR/111122223333/ROHAN DESHMUKH",
        "rohan@okaxis/Dinner 650.00 0.00 18500.00",
        "15 Dec 2026 Paid to Priya Verma",
        "DEBIT ₹400.00",
    ])
    preview = StatementParser.parse_statement_text(pdf_text, [], [])
    assert preview.valid_transactions >= 1
    assert preview.total_outgoing >= 650.0
