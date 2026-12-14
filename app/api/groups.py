import urllib.parse
from typing import List, Dict, Any
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import GroupCreate, GroupExpenseCreate, GroupResponse, GroupSettlementItem
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/groups", tags=["Group Expenses & Bill Splitting"])

def simplify_debts(
    balances: Dict[str, float],
    contact_names: Dict[str, str],
    currency: str = "INR"
) -> List[GroupSettlementItem]:
    """
    Min-Cash-Flow Debt Simplification Algorithm.
    Reduces N*(N-1) bilateral debts to at most N-1 transactions.
    """
    debtors: List[List[Any]] = []    # [amount, contact_id]
    creditors: List[List[Any]] = []  # [amount, contact_id]

    for cid, bal in balances.items():
        rounded = round(bal, 2)
        if rounded < -0.01:
            debtors.append([-rounded, cid])
        elif rounded > 0.01:
            creditors.append([rounded, cid])

    debtors.sort(key=lambda x: x[0], reverse=True)
    creditors.sort(key=lambda x: x[0], reverse=True)

    settlements: List[GroupSettlementItem] = []
    i = 0
    j = 0

    while i < len(debtors) and j < len(creditors):
        debtor_amt, debtor_id = debtors[i]
        creditor_amt, creditor_id = creditors[j]
        settled_amt = round(min(debtor_amt, creditor_amt), 2)

        if settled_amt > 0:
            settlements.append(GroupSettlementItem(
                from_contact_id=debtor_id,
                from_name=contact_names.get(debtor_id, "Member"),
                to_contact_id=creditor_id,
                to_name=contact_names.get(creditor_id, "Member"),
                amount=settled_amt,
                currency=currency
            ))

        debtors[i][0] -= settled_amt
        creditors[j][0] -= settled_amt

        if debtors[i][0] < 0.01:
            i += 1
        if creditors[j][0] < 0.01:
            j += 1

    return settlements

@router.get("", response_model=List[GroupResponse])
def get_groups(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_groups(user_id)

@router.post("", response_model=GroupResponse, status_code=status.HTTP_201_CREATED)
def create_group(payload: GroupCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.create_group(user_id, payload)

@router.post("/{group_id}/expenses")
def add_group_expense(group_id: str, payload: GroupExpenseCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    total_amount = float(payload.amount)
    if total_amount <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Expense amount must be greater than 0.")

    try:
        result = db.add_group_expense(
            user_id=user_id,
            group_id=group_id,
            total_amount=total_amount,
            payer_id=payload.paid_by_contact_id,
            split_type=payload.split_type,
            shares=payload.shares,
            settlements_fn=simplify_debts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")

    return {
        "status": "success",
        "title": payload.title,
        "total_amount": total_amount,
        "currency": payload.currency or "INR",
        "settlements": result["settlements"],
    }

@router.get("/{group_id}/share-summary")
def get_group_share_summary(group_id: str, current_user: dict = Depends(get_current_user)):
    """Generate a formatted WhatsApp shareable summary card for the group or trip."""
    user_id = current_user["uid"]
    groups = db.get_groups(user_id)
    target_group = next((g for g in groups if g.id == group_id), None)
    if not target_group:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Group not found.")

    sym = "₹" if target_group.currency == "INR" else f"{target_group.currency} "
    lines = [
        f"📊 *HisabPay Settlement Summary: {target_group.name}*",
        f"Total Group Spend: {sym}{target_group.total_expense:,.2f}"
    ]
    if target_group.is_trip_mode and target_group.budget:
        rem = max(0.0, target_group.budget - target_group.total_expense)
        lines.append(f"Trip Budget: {sym}{target_group.budget:,.2f} (Remaining: {sym}{rem:,.2f})")

    lines.append("\n*Simplified Settlements:*")
    if not target_group.settlements:
        lines.append("✅ All group expenses are fully settled!")
    else:
        for s in target_group.settlements:
            lines.append(f"• {s.from_name} pays {s.to_name}: {sym}{s.amount:,.2f}")

    lines.append("\n_Calculated accurately via HisabPay App_")
    text = "\n".join(lines)
    encoded = urllib.parse.quote(text)
    return {
        "group_id": group_id,
        "group_name": target_group.name,
        "summary_text": text,
        "whatsapp_share_url": f"https://wa.me/?text={encoded}"
    }
