import re
from datetime import datetime, timedelta, timezone
from typing import List, Dict
from fastapi import APIRouter, Depends, HTTPException
from app.models.schemas import (
    SubscriptionCreate,
    SubscriptionResponse,
    DetectedSubscriptionItem,
    TransactionDirection,
    TransactionStatus,
)
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/subscriptions", tags=["Subscriptions & Recurring Payments"])


@router.get("", response_model=List[SubscriptionResponse])
def list_subscriptions(current_user: dict = Depends(get_current_user)):
    return db.get_subscriptions(current_user["uid"])


@router.get("/detect", response_model=List[DetectedSubscriptionItem])
def detect_possible_subscriptions(current_user: dict = Depends(get_current_user)):
    """
    Scan outgoing transactions to identify repeating payments and common recurring
    services/utilities that are not yet tracked in Subscriptions.
    """
    user_id = current_user["uid"]
    txns = db.get_transactions(user_id)
    existing_subs = db.get_subscriptions(user_id)
    existing_names = {s.name.strip().lower() for s in existing_subs}

    recurring_keywords = [
        "netflix", "spotify", "prime", "hotstar", "youtube", "icloud", "google one",
        "chatgpt", "openai", "jio", "airtel", "vi ", "vodafone", "broadband", "wifi",
        "fiber", "electricity", "water", "gas", "gym", "cult", "insurance", "sip",
    ]

    groups: Dict[str, List] = {}
    for t in txns:
        if t.direction != TransactionDirection.OUTGOING:
            continue
        if t.status not in {TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED}:
            continue
        raw_label = (t.description or t.contact_name or "").strip()
        if not raw_label:
            continue
        norm = re.sub(r"[^a-z\s]", " ", raw_label.lower())
        norm = re.sub(r"\s+", " ", norm).strip()
        if len(norm) < 3:
            continue
        groups.setdefault(norm, []).append(t)

    detected: List[DetectedSubscriptionItem] = []
    def _as_utc(dt: datetime) -> datetime:
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

    for norm_key, grp in groups.items():
        grp_sorted = sorted(grp, key=lambda x: _as_utc(x.transaction_date))
        is_keyword_match = any(k in norm_key for k in recurring_keywords)
        if len(grp_sorted) < 2 and not is_keyword_match:
            continue

        avg_amt = sum(x.amount for x in grp_sorted) / len(grp_sorted)
        if len(grp_sorted) >= 2:
            # Skip wildly inconsistent amounts unless recurring keyword
            max_dev = max(abs(x.amount - avg_amt) for x in grp_sorted)
            if not is_keyword_match and avg_amt > 0 and (max_dev / avg_amt) > 0.20:
                continue

        freq = "monthly"
        delta_days = 30
        if len(grp_sorted) >= 2:
            span_days = max(
                1,
                int((_as_utc(grp_sorted[-1].transaction_date) - _as_utc(grp_sorted[0].transaction_date)).total_seconds() // 86400),
            )
            avg_gap = span_days / max(1, len(grp_sorted) - 1)
            if avg_gap <= 10:
                freq = "weekly"
                delta_days = 7
            elif avg_gap >= 300:
                freq = "yearly"
                delta_days = 365

        last_dt = grp_sorted[-1].transaction_date
        if last_dt.tzinfo is None:
            last_dt = last_dt.replace(tzinfo=timezone.utc)
        next_dt = last_dt + timedelta(days=delta_days)

        display_name = (grp_sorted[-1].description or grp_sorted[-1].contact_name or norm_key).strip()[:40]
        tracked = any(norm_key in ex or ex in norm_key for ex in existing_names)
        category = grp_sorted[-1].category or "Subscriptions"
        if category == "General":
            category = "Subscriptions"

        detected.append(
            DetectedSubscriptionItem(
                merchant=display_name.title() if display_name.islower() else display_name,
                average_amount=round(avg_amt, 2),
                frequency=freq,
                occurrences=len(grp_sorted),
                last_paid_date=last_dt.isoformat(),
                next_due_estimate=next_dt.isoformat(),
                category=category,
                already_tracked=tracked,
                sample_transaction_ids=[x.id for x in grp_sorted[-3:]],
            )
        )

    detected.sort(key=lambda d: (d.already_tracked, -d.occurrences, -d.average_amount))
    return detected


@router.post("", response_model=SubscriptionResponse)
def create_subscription(
    payload: SubscriptionCreate,
    current_user: dict = Depends(get_current_user),
):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Subscription amount must be greater than 0.")
    return db.create_subscription(current_user["uid"], payload)


@router.post("/{sub_id}/pay", response_model=SubscriptionResponse)
def mark_subscription_paid(
    sub_id: str,
    current_user: dict = Depends(get_current_user),
):
    res = db.mark_subscription_paid(current_user["uid"], sub_id)
    if not res:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    return res


@router.post("/{sub_id}/toggle", response_model=SubscriptionResponse)
def toggle_subscription_status(
    sub_id: str,
    current_user: dict = Depends(get_current_user),
):
    res = db.toggle_subscription_status(current_user["uid"], sub_id)
    if not res:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    return res


@router.delete("/{sub_id}")
def delete_subscription(
    sub_id: str,
    current_user: dict = Depends(get_current_user),
):
    if not db.delete_subscription(current_user["uid"], sub_id):
        raise HTTPException(status_code=404, detail="Subscription not found.")
    return {"status": "deleted"}
