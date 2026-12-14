from datetime import datetime, timezone

from app.models.schemas import (
    ContactCreate, TransactionCreate, TransactionDirection,
    TransactionClassification, PaymentMethod, TransactionSource, TransactionStatus,
)
from app.services.data_store import DataStore


def test_notification_event_id_is_idempotent():
    store = DataStore()
    user_id = "notification-idempotency-test"
    contact = store.create_contact(user_id, ContactCreate(name="Rahul", upi_id="rahul@upi"))
    payload = TransactionCreate(
        contact_id=contact.id,
        amount=10.0,
        currency="INR",
        direction=TransactionDirection.OUTGOING,
        classification=TransactionClassification.TRANSFER,
        payment_method=PaymentMethod.GPAY,
        transaction_date=datetime.now(timezone.utc),
        source=TransactionSource.NOTIFICATION,
        source_event_id="android-event-123",
        reference_id="UTR-123456",
        status=TransactionStatus.PENDING_REVIEW,
    )
    first = store.create_transaction(user_id, payload)
    same_event_retry = store.create_transaction(user_id, payload)
    reposted_notification = payload.model_copy(update={"source_event_id": "android-event-reposted"})
    same_payment = store.create_transaction(user_id, reposted_notification)

    assert first.id == same_event_retry.id
    assert first.id == same_payment.id
    assert len(store.get_transactions(user_id)) == 1
    assert same_payment.status == TransactionStatus.PENDING_REVIEW
