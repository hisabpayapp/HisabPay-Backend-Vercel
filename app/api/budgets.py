from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from app.models.schemas import BudgetCreate, BudgetResponse
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/budgets", tags=["Monthly Budget Planner"])


@router.get("", response_model=List[BudgetResponse])
def list_budgets(
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2020, le=2035),
    current_user: dict = Depends(get_current_user),
):
    return db.get_budgets(current_user["uid"], month=month, year=year)


@router.post("", response_model=BudgetResponse)
def create_or_update_budget(
    payload: BudgetCreate,
    current_user: dict = Depends(get_current_user),
):
    if payload.monthly_limit <= 0:
        raise HTTPException(status_code=400, detail="Monthly limit must be greater than 0.")
    return db.create_or_update_budget(current_user["uid"], payload)


@router.delete("/{budget_id}")
def delete_budget(
    budget_id: str,
    current_user: dict = Depends(get_current_user),
):
    if not db.delete_budget(current_user["uid"], budget_id):
        raise HTTPException(status_code=404, detail="Budget not found.")
    return {"status": "deleted"}
