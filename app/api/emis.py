from typing import List
from fastapi import APIRouter, Depends, HTTPException
from app.models.schemas import EMICreate, EMIResponse
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/emis", tags=["Loan & EMI Manager"])


@router.get("", response_model=List[EMIResponse])
def list_emis(current_user: dict = Depends(get_current_user)):
    return db.get_emis(current_user["uid"])


@router.post("", response_model=EMIResponse)
def create_emi(
    payload: EMICreate,
    current_user: dict = Depends(get_current_user),
):
    if payload.emi_amount <= 0 or payload.total_installments <= 0:
        raise HTTPException(status_code=400, detail="EMI amount and installments must be greater than 0.")
    return db.create_emi(current_user["uid"], payload)


@router.post("/{emi_id}/pay", response_model=EMIResponse)
def record_emi_payment(
    emi_id: str,
    current_user: dict = Depends(get_current_user),
):
    res = db.record_emi_payment(current_user["uid"], emi_id)
    if not res:
        raise HTTPException(status_code=404, detail="EMI record not found.")
    return res


@router.delete("/{emi_id}")
def delete_emi(
    emi_id: str,
    current_user: dict = Depends(get_current_user),
):
    if not db.delete_emi(current_user["uid"], emi_id):
        raise HTTPException(status_code=404, detail="EMI record not found.")
    return {"status": "deleted"}
