from typing import List
from datetime import datetime, timezone
from fastapi import APIRouter, Depends
from app.models.schemas import (
    CalendarScheduleResponse,
    RepaymentCalendarItem,
    TransactionClassification,
    TransactionDirection,
    TransactionStatus
)
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/calendar", tags=["Payment Deadline Tracker & Calendar"])

@router.get("/repayments", response_model=CalendarScheduleResponse)
def get_repayment_schedule(current_user: dict = Depends(get_current_user)):
    """
    Returns upcoming and overdue loan repayment deadlines for calendar schedule view.
    """
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id)
    contacts = db.get_contacts(user_id)
    contacts_map = {c.id: c.name for c in contacts}

    now = datetime.now(timezone.utc)
    upcoming: List[RepaymentCalendarItem] = []
    overdue: List[RepaymentCalendarItem] = []
    total_overdue = 0.0
    total_upcoming = 0.0

    for t in transactions:
        # Check active loans with due dates
        if (
            t.classification == TransactionClassification.LOAN and
            t.direction == TransactionDirection.OUTGOING and
            t.due_date and
            t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
        ):
            c_name = t.contact_name or contacts_map.get(t.contact_id, "Friend")
            is_overdue = t.due_date < now
            days_diff = (t.due_date - now).days

            item = RepaymentCalendarItem(
                loan_id=t.id,
                contact_id=t.contact_id,
                contact_name=c_name,
                amount=t.amount,
                due_date=t.due_date,
                is_overdue=is_overdue,
                days_left=days_diff,
                status="overdue" if is_overdue else "upcoming"
            )

            if is_overdue:
                overdue.append(item)
                total_overdue += t.amount
            else:
                upcoming.append(item)
                total_upcoming += t.amount

    # Sort upcoming by nearest due date, overdue by oldest
    upcoming.sort(key=lambda x: x.due_date)
    overdue.sort(key=lambda x: x.due_date)

    return CalendarScheduleResponse(
        upcoming=upcoming,
        overdue=overdue,
        total_overdue_amount=round(total_overdue, 2),
        total_upcoming_amount=round(total_upcoming, 2)
    )
