from typing import List
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import ReminderCreate, ReminderResponse
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/reminders", tags=["Payment Reminders"])

@router.get("", response_model=List[ReminderResponse])
def get_reminders(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_reminders(user_id)

@router.post("", response_model=ReminderResponse, status_code=status.HTTP_201_CREATED)
def create_reminder(payload: ReminderCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    contact = db.get_contact(user_id, payload.contact_id)
    if not contact:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Contact not found.")

    reminder = db.create_reminder(user_id, payload)
    return reminder

@router.put("/{reminder_id}/settle", response_model=ReminderResponse)
def settle_reminder(reminder_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    settled = db.settle_reminder(user_id, reminder_id)
    if not settled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found.")
    return settled

@router.post("/{reminder_id}/snooze", response_model=ReminderResponse)
def snooze_reminder(reminder_id: str, days: int = 3, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    snoozed = db.snooze_reminder(user_id, reminder_id, days=days)
    if not snoozed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found.")
    return snoozed

@router.delete("/{reminder_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_reminder(reminder_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    success = db.cancel_reminder(user_id, reminder_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Reminder not found.")
    return None
