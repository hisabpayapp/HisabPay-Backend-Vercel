from datetime import datetime, timezone
import pytest
from fastapi.testclient import TestClient

from main import app
from app.api.deps import get_current_user
from app.models.detection_schemas import DetectionProcessingStatus
from app.services.detection_store import detection_store, _firestore_safe
from app.services.data_store import db as main_db
from app.services.notification_detection_service import extract_amount_paise


@pytest.fixture()
def client_factory():
    """Creates an isolated FastAPI TestClient per synthetic test user UID."""
    def _make(uid: str):
        app.dependency_overrides[get_current_user] = lambda: {
            "uid": uid,
            "email": f"{uid}@test.hisabpay.local",
        }
        return TestClient(app)

    yield _make
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def reset_test_memory_state(monkeypatch):
    """Clean isolated in-memory test UIDs between cases (never touches live Firestore)."""
    monkeypatch.setattr("app.services.data_store.get_firestore_client", lambda: None)
    monkeypatch.setattr("app.services.detection_store.get_firestore_client", lambda: None)
    for test_uid in ("test_user_alpha", "test_user_beta"):
        detection_store._events.pop(test_uid, None)
        detection_store._settings.pop(test_uid, None)
        detection_store._fingerprints.pop(test_uid, None)
        main_db._transactions.pop(test_uid, None)
        main_db._contacts.pop(test_uid, None)
    yield
    app.dependency_overrides.clear()


def test_amount_paise_precision_formats():
    assert extract_amount_paise("Paid Rs. 500 to Cafe") == 50000
    assert extract_amount_paise("Sent Rs 1,500.00 via GPay") == 150000
    assert extract_amount_paise("INR 2,500 debited from A/c") == 250000
    assert extract_amount_paise("Received ₹750 from Friend") == 75000
    assert extract_amount_paise("₹1,25,000 credited to your A/c") == 12500000
    assert extract_amount_paise("Debited 500.00 INR Avl Bal INR 50,000.00") == 50000


def test_auth_required_for_detection_endpoints():
    app.dependency_overrides.clear()
    unauth_client = TestClient(app)
    res = unauth_client.get("/api/v1/detection/status")
    assert res.status_code in (401, 403)


def test_end_to_end_upi_debit_credit_and_no_auto_repayment(client_factory):
    client = client_factory("test_user_alpha")

    # 1. Google Pay outgoing payment -> high confidence auto-saves
    r1 = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_gpay_debit_1",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Paid ₹250.50 to Zomato",
            "raw_text": "Paid ₹250.50 to Zomato via Google Pay UPI Ref 412345678901",
            "original_notification_time_ms": 1700000000000,
        },
    )
    assert r1.status_code == 201
    d1 = r1.json()
    assert d1["amount_paise"] == 25050
    assert d1["transaction_type"] == "DEBIT"
    assert d1["transaction_status"] == "SUCCESS"
    assert d1["confidence_score"] >= 90
    assert d1["processing_status"] == "SYNCED"
    assert d1["transaction_id"] is not None

    # 2. PhonePe incoming payment -> must NOT auto-classify as loan repayment
    r2 = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_phonepe_credit_1",
            "package_name": "com.phonepe.app",
            "raw_title": "Received Rs. 1,250.00 from Priya Sharma",
            "raw_text": "Received Rs. 1,250.00 from Priya Sharma UTR 987654321012",
            "original_notification_time_ms": 1700000010000,
        },
    )
    assert r2.status_code == 201
    d2 = r2.json()
    assert d2["amount_paise"] == 125000
    assert d2["transaction_type"] == "CREDIT"
    assert d2["processing_status"] == "SYNCED"

    # Verify stored transaction is 'transfer', never silently marked 'repayment'
    txns = client.get("/api/transactions").json()
    credit_txn = next(t for t in txns if t["id"] == d2["transaction_id"])
    assert credit_txn["classification"] == "transfer"


def test_filter_blocks_otp_promos_reminders_personal_sms_and_failed_pending(client_factory):
    client = client_factory("test_user_alpha")

    # OTP
    r_otp = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_otp_1",
            "package_name": "com.google.android.apps.messaging",
            "is_messaging_app": True,
            "raw_title": "AD-HDFCBK",
            "raw_text": "OTP is 123456 for transaction of Rs. 5,000.00. Do not share.",
        },
    )
    assert r_otp.status_code == 201
    assert r_otp.json()["classification"] == "OTP_SECURITY"
    assert r_otp.json()["processing_status"] == "REJECTED"
    assert r_otp.json()["transaction_id"] is None

    # Promotional cashback ad
    r_promo = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_promo_1",
            "package_name": "net.one97.paytm",
            "raw_title": "Scratch Card Offer",
            "raw_text": "Win up to ₹1,000 cashback when you pay bills! Apply now.",
        },
    )
    assert r_promo.status_code == 201
    assert r_promo.json()["classification"] == "PROMOTIONAL"
    assert r_promo.json()["processing_status"] == "REJECTED"

    # Personal SMS on Google Messages
    r_sms = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_personal_sms_1",
            "package_name": "com.google.android.apps.messaging",
            "is_messaging_app": True,
            "raw_title": "Rahul",
            "raw_text": "Hey bring Rs 500 tomorrow",
        },
    )
    assert r_sms.status_code == 201
    assert r_sms.json()["processing_status"] == "REJECTED"
    assert r_sms.json()["transaction_id"] is None

    # Failed payment -> never saved as completed txn
    r_fail = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_fail_1",
            "package_name": "com.phonepe.app",
            "raw_title": "Payment Failed",
            "raw_text": "Payment of ₹900 to Uber failed due to insufficient funds Ref 111222333444",
        },
    )
    assert r_fail.status_code == 201
    assert r_fail.json()["transaction_status"] == "FAILED"
    assert r_fail.json()["processing_status"] == "NEEDS_REVIEW"
    assert r_fail.json()["transaction_id"] is None

    # Pending payment -> never saved as completed txn
    r_pend = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_pend_1",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Payment Processing",
            "raw_text": "Payment of ₹800 to Jio is pending confirmation",
        },
    )
    assert r_pend.status_code == 201
    assert r_pend.json()["transaction_status"] == "PENDING"
    assert r_pend.json()["transaction_id"] is None


def test_cross_source_duplicate_linking_and_separate_identical_amounts(client_factory):
    client = client_factory("test_user_alpha")

    # First: Google Pay notification
    r1 = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_dup_gpay",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Paid ₹500 to Swiggy",
            "raw_text": "Paid ₹500 to Swiggy UTR 700000000001",
            "original_notification_time_ms": 1700000100000,
        },
    )
    assert r1.status_code == 201
    assert r1.json()["processing_status"] == "SYNCED"
    txn1_id = r1.json()["transaction_id"]

    # Second: Delayed Bank SMS for exact same UTR -> DUPLICATE_LINKED, same txn_id!
    r2 = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_dup_sms",
            "package_name": "com.google.android.apps.messaging",
            "is_messaging_app": True,
            "raw_title": "VM-HDFCBK",
            "raw_text": "INR 500.00 debited from A/c XX1234 on 10-12-2026 to VPA swiggy@axis UTR 700000000001 Avl Bal INR 10,000",
            "original_notification_time_ms": 1700000115000,
        },
    )
    assert r2.status_code == 201
    assert r2.json()["processing_status"] == "DUPLICATE_LINKED"
    assert r2.json()["transaction_id"] == txn1_id

    # Third: Separate identical ₹500 purchase with a different UTR -> MUST NOT merge!
    r3 = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_sep_gpay",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Paid ₹500 to BookMyShow",
            "raw_text": "Paid ₹500 to BookMyShow UTR 700000000999",
            "original_notification_time_ms": 1700000200000,
        },
    )
    assert r3.status_code == 201
    assert r3.json()["processing_status"] == "SYNCED"
    assert r3.json()["transaction_id"] != txn1_id


def test_review_flow_pagination_and_user_isolation(client_factory):
    client_a = client_factory("test_user_alpha")

    # Generic unknown app -> routed to NEEDS_REVIEW
    r_gen = client_a.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_generic_1",
            "package_name": "com.custom.bank.app",
            "source_application": "Custom Bank",
            "raw_title": "Debit Alert",
            "raw_text": "Rs. 650.00 debited from your A/c XX8899 at Fuel Station",
        },
    )
    assert r_gen.status_code == 201
    assert r_gen.json()["processing_status"] == "NEEDS_REVIEW"
    assert r_gen.json()["transaction_id"] is None

    # Switch to User B -> User B MUST NOT see or review User A's events
    client_b = client_factory("test_user_beta")
    b_list = client_b.get("/api/v1/detection/events").json()
    assert b_list["total"] == 0
    b_rev = client_b.post("/api/v1/detection/events/evt_generic_1/review", json={"action": "confirm"})
    assert b_rev.status_code == 404

    # Switch back to User A -> Edit & confirm creates canonical txn cleanly
    client_a = client_factory("test_user_alpha")
    rev = client_a.post(
        "/api/v1/detection/events/evt_generic_1/review",
        json={
            "action": "edit",
            "amount_paise": 65000,
            "transaction_type": "DEBIT",
            "merchant": "IndianOil Fuel",
        },
    )
    assert rev.status_code == 200
    assert rev.json()["processing_status"] == "SYNCED"
    assert rev.json()["transaction_id"] is not None

    status_resp = client_a.get("/api/v1/detection/status").json()
    assert status_resp["transactions_created"] == 1
    assert status_resp["total_detected"] == 1


def test_nbsp_currency_gpay_promo_combo_dlt_sms_and_unknown_capture_preservation(client_factory):
    client = client_factory("test_user_alpha")

    # 1. Non-breaking space currency from Google Pay / bank strings
    assert extract_amount_paise("Paid ₹\u00A0500.00 to Zomato") == 50000

    # 2. Google Pay payment with scratch-card promo suffix must NOT be dropped as PROMOTIONAL
    r_gpay_promo = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_gpay_scratch_combo",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Paid ₹200 to Zomato",
            "raw_text": "Paid ₹200 to Zomato • You earned a scratch card!",
            "original_notification_time_ms": 1700000300000,
        },
    )
    assert r_gpay_promo.status_code == 201
    d_promo = r_gpay_promo.json()
    assert d_promo["amount_paise"] == 20000
    assert d_promo["classification"] == "PAYMENT_SENT"
    assert d_promo["processing_status"] == "SYNCED"

    # 3. TRAI DLT header (-S) via Google Messages
    r_dlt = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_dlt_hdfc_s",
            "package_name": "com.google.android.apps.messaging",
            "is_messaging_app": True,
            "raw_title": "VM-HDFCBK-S",
            "raw_text": "INR 1,200.00 spent on Card ending 4321 at Swiggy Ref 888777666555",
            "original_notification_time_ms": 1700000310000,
        },
    )
    assert r_dlt.status_code == 201
    d_dlt = r_dlt.json()
    assert d_dlt["amount_paise"] == 120000
    assert d_dlt["classification"] == "BANK_DEBIT"
    assert d_dlt["processing_status"] == "SYNCED"

    # 4. Unparsed Google Pay capture without amount must stay reviewable (NEEDS_REVIEW), not REJECTED
    r_unknown = client.post(
        "/api/v1/detection/events",
        json={
            "event_id": "evt_gpay_unparsed_capture",
            "package_name": "com.google.android.apps.nbu.paisa.user",
            "raw_title": "Payment update",
            "raw_text": "Tap to open activity in Google Pay",
            "original_notification_time_ms": 1700000320000,
        },
    )
    assert r_unknown.status_code == 201
    d_unk = r_unknown.json()
    assert d_unk["classification"] == "UNKNOWN"
    assert d_unk["processing_status"] == "NEEDS_REVIEW"


def test_firestore_safe_unwraps_enums_preserving_datetime():
    dt = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    payload = {
        "processing_status": DetectionProcessingStatus.SYNCED,
        "items": [DetectionProcessingStatus.NEEDS_REVIEW, {"nested": DetectionProcessingStatus.REJECTED}],
        "created_at": dt,
    }
    safe = _firestore_safe(payload)
    assert type(safe["processing_status"]) is str
    assert safe["processing_status"] == "SYNCED"
    assert safe["items"] == ["NEEDS_REVIEW", {"nested": "REJECTED"}]
    assert safe["created_at"] is dt
