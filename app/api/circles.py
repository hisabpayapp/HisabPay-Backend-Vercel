from typing import List
from fastapi import APIRouter, HTTPException, status, Depends, Body
from app.models.schemas import (
    CircleResponse,
    CircleCreate,
    CircleTransactionCreate,
    CircleTransactionResponse
)
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/circles", tags=["HisabPay Circles (Shared Ledgers)"])

@router.get("", response_model=List[CircleResponse])
def get_circles(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_circles(user_id)

@router.post("", response_model=CircleResponse, status_code=status.HTTP_201_CREATED)
def create_circle(payload: CircleCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.create_circle(user_id, payload)

@router.get("/{circle_id}", response_model=CircleResponse)
def get_circle(circle_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    circle = db.get_circle(user_id, circle_id)
    if not circle:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Circle not found.")
    return circle

@router.post("/{circle_id}/transactions", response_model=CircleTransactionResponse, status_code=status.HTTP_201_CREATED)
def add_circle_transaction(circle_id: str, payload: CircleTransactionCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    txn = db.create_circle_transaction(user_id, circle_id, payload)
    if not txn:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Circle not found.")
    return txn

@router.post("/{circle_id}/transactions/{txn_id}/confirm")
def confirm_circle_transaction(circle_id: str, txn_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    success = db.confirm_circle_transaction(user_id, circle_id, txn_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Circle transaction not found.")
    return {"status": "success", "message": "Transaction mutually confirmed in circle."}

@router.post("/{circle_id}/transactions/{txn_id}/dispute")
def dispute_circle_transaction(
    circle_id: str,
    txn_id: str,
    reason: str = Body(..., embed=True),
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["uid"]
    success = db.dispute_circle_transaction(user_id, circle_id, txn_id, reason)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Circle transaction not found.")
    return {"status": "success", "message": "Dispute logged with audit reason."}
