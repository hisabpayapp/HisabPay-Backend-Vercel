from typing import List
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import ContactResponse, ContactCreate, ContactUpdate, FriendLedgerSummary
from app.services.data_store import db
from app.services.ledger_engine import LedgerCalculationEngine
from app.api.deps import get_current_user

router = APIRouter(prefix="/contacts", tags=["Contacts / Friends"])

@router.get("", response_model=List[ContactResponse])
def get_contacts(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    # Compute live ledger balance for each contact
    updated_contacts = []
    for c in contacts:
        summary = LedgerCalculationEngine.calculate_contact_ledger(c, transactions)
        updated_contacts.append(summary.contact)

    return sorted(updated_contacts, key=lambda x: x.name)

@router.post("", response_model=ContactResponse, status_code=status.HTTP_201_CREATED)
def create_contact(contact_in: ContactCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    contact = db.create_contact(user_id, contact_in)
    return contact

@router.get("/{contact_id}", response_model=FriendLedgerSummary)
def get_contact_ledger(contact_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    contact = db.get_contact(user_id, contact_id)
    if not contact:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Friend not found.")
    
    transactions = db.get_transactions(user_id, contact_id=contact_id)
    summary = LedgerCalculationEngine.calculate_contact_ledger(contact, transactions)
    return summary

@router.put("/{contact_id}", response_model=ContactResponse)
def update_contact(contact_id: str, contact_in: ContactUpdate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    updated = db.update_contact(user_id, contact_id, contact_in)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Friend not found.")
    
    transactions = db.get_transactions(user_id, contact_id=contact_id)
    summary = LedgerCalculationEngine.calculate_contact_ledger(updated, transactions)
    return summary.contact

@router.delete("/{contact_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_contact(contact_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    success = db.delete_contact(user_id, contact_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Friend not found.")
    return None
