from typing import List, Dict
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import (
    DataSourceItem,
    DataSourceCreate,
    SourcesSummaryResponse,
    PaymentRailSummary,
    TransactionStatus,
    TransactionDirection,
    PaymentMethod,
)
from app.services.data_store import db
from app.api.deps import get_current_user

router = APIRouter(prefix="/sources", tags=["Multi-Account Financial Data Sources"])

@router.get("", response_model=List[DataSourceItem])
def get_data_sources(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.get_data_sources(user_id)


@router.get("/summary", response_model=SourcesSummaryResponse)
def get_sources_summary(current_user: dict = Depends(get_current_user)):
    """
    Aggregate inflows and outflows per UPI/bank/cash payment rail from tracked
    ledger records, paired with the user's declared accounts/sources.
    """
    user_id = current_user["uid"]
    sources = db.get_data_sources(user_id)
    active_statuses = {TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED}
    txns = [t for t in db.get_transactions(user_id) if t.status in active_statuses]

    rail_map: Dict[str, Dict[str, float]] = {}
    for method in PaymentMethod:
        rail_map[method.value] = {"count": 0, "inflow": 0.0, "outflow": 0.0}

    total_inflow = 0.0
    total_outflow = 0.0
    for t in txns:
        key = t.payment_method.value if hasattr(t.payment_method, "value") else str(t.payment_method)
        if key not in rail_map:
            rail_map[key] = {"count": 0, "inflow": 0.0, "outflow": 0.0}
        rail_map[key]["count"] += 1
        if t.direction == TransactionDirection.INCOMING:
            rail_map[key]["inflow"] += t.amount
            total_inflow += t.amount
        else:
            rail_map[key]["outflow"] += t.amount
            total_outflow += t.amount

    rails = [
        PaymentRailSummary(
            method=k,
            label=k,
            transaction_count=int(v["count"]),
            total_inflow=round(v["inflow"], 2),
            total_outflow=round(v["outflow"], 2),
            net_flow=round(v["inflow"] - v["outflow"], 2),
        )
        for k, v in rail_map.items()
    ]
    rails.sort(key=lambda r: (r.transaction_count, r.total_inflow + r.total_outflow), reverse=True)

    return SourcesSummaryResponse(
        sources=sources,
        rails=rails,
        total_tracked_inflow=round(total_inflow, 2),
        total_tracked_outflow=round(total_outflow, 2),
        note=(
            "Figures reflect confirmed transactions logged via manual entries, notifications, "
            "and imported statements. HisabPay never stores banking passwords or connects directly to bank APIs."
        ),
    )

@router.post("", response_model=DataSourceItem, status_code=status.HTTP_201_CREATED)
def add_data_source(payload: DataSourceCreate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    return db.create_data_source(user_id, payload)

@router.post("/{source_id}/sync", response_model=DataSourceItem)
def sync_data_source(source_id: str, current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    synced = db.sync_data_source(user_id, source_id)
    if not synced:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Data source not found.")
    return synced
