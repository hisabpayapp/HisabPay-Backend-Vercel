from typing import List
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import MoneyGoalResponse, MoneyGoalCreate, MoneyGoalUpdate
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/goals", tags=["Personal Money Goals"])

@router.get("", response_model=List[MoneyGoalResponse])
def get_money_goals(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_money_goals(user_id)

@router.post("", response_model=MoneyGoalResponse, status_code=status.HTTP_201_CREATED)
def create_money_goal(payload: MoneyGoalCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.create_money_goal(user_id, payload)

@router.put("/{goal_id}", response_model=MoneyGoalResponse)
def update_money_goal(goal_id: str, payload: MoneyGoalUpdate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    updated = db.update_money_goal(user_id, goal_id, payload)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Money goal not found.")
    return updated

@router.delete("/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_money_goal(goal_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    success = db.delete_money_goal(user_id, goal_id)
    if not success:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Money goal not found.")
    return None
