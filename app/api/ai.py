from fastapi import APIRouter, Depends, Query
from datetime import datetime, timezone
from app.models.schemas import (
    AIQueryRequest,
    AIQueryResponse,
    VoiceParseRequest,
    VoiceParseResponse,
    NLSearchRequest,
    NLSearchResponse,
    AnomalyReportResponse,
    AIMonthlySummaryResponse,
    AIPredictionResponse,
    CategoryPrediction,
)
from app.services.data_store import db
from app.services.ai_service import HisabPayAIService
from app.api.deps import get_current_user

router = APIRouter(prefix="/ai", tags=["HisabPay AI Assistant"])

@router.post("/query", response_model=AIQueryResponse)
def query_ai_assistant(
    payload: AIQueryRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Query the HisabPay AI Assistant with natural language queries about the user's ledger.
    Strictly grounds answers in the user's actual confirmed transactions and contact ledgers.
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)
    budgets = db.get_budgets(user_id)
    emis = db.get_emis(user_id)

    return HisabPayAIService.query_ledger(
        user_query=payload.query,
        contacts=contacts,
        transactions=transactions,
        budgets=budgets,
        emis=emis,
    )

@router.post("/voice-parse", response_model=VoiceParseResponse)
def parse_voice_transaction(
    payload: VoiceParseRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Extract structured financial transaction parameters from spoken voice transcript or text.
    Identifies contact name, amount, direction, classification, and payment source.
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)

    return HisabPayAIService.parse_voice_transaction(
        raw_transcript=payload.raw_transcript,
        contacts=contacts
    )

@router.post("/search", response_model=NLSearchResponse)
def search_transactions_natural_language(
    payload: NLSearchRequest,
    current_user: dict = Depends(get_current_user)
):
    """
    Semantic natural language search across transactions (by contact, amount ranges, categories, and dates).
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    return HisabPayAIService.search_transactions_nl(
        query=payload.query,
        contacts=contacts,
        transactions=transactions,
        limit=payload.limit
    )

@router.get("/anomalies", response_model=AnomalyReportResponse)
def detect_transaction_anomalies(
    current_user: dict = Depends(get_current_user)
):
    """
    Analyze user transactions for anomalies: accidental rapid duplicates, outlier amounts, and overdue debts.
    """
    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    return HisabPayAIService.detect_anomalies(
        contacts=contacts,
        transactions=transactions
    )

@router.get("/monthly-summary", response_model=AIMonthlySummaryResponse)
def get_ai_monthly_summary(
    month: int = Query(None, ge=1, le=12),
    year: int = Query(None, ge=2020, le=2030),
    current_user: dict = Depends(get_current_user)
):
    """
    Generate an AI-driven monthly financial health and discipline report with actionable insights.
    """
    now = datetime.now(timezone.utc)
    target_month = month or now.month
    target_year = year or now.year

    user_id = current_user["uid"]
    contacts = db.get_contacts(user_id)
    transactions = db.get_transactions(user_id)

    return HisabPayAIService.generate_monthly_summary(
        month=target_month,
        year=target_year,
        contacts=contacts,
        transactions=transactions
    )


@router.get("/predictions", response_model=AIPredictionResponse)
def get_spending_predictions(current_user: dict = Depends(get_current_user)):
    """
    Predict upcoming monthly expenses from historical transactions, active subscriptions, and EMIs,
    and generate personalized saving suggestions.
    """
    user_id = current_user["uid"]
    now = datetime.now(timezone.utc)
    txns = db.get_transactions(user_id)
    budgets = db.get_budgets(user_id, month=now.month, year=now.year)
    subs = db.get_subscriptions(user_id)
    emis = db.get_emis(user_id)

    curr_by_cat = {}
    prev_by_cat = {}
    curr_total = 0.0
    prev_total = 0.0

    for t in txns:
        if t.direction.value != "outgoing" or t.status.value in {"reversed", "duplicate", "rejected"}:
            continue
        cat = t.category or "General"
        dt = t.transaction_date
        if dt.month == now.month and dt.year == now.year:
            curr_by_cat[cat] = curr_by_cat.get(cat, 0.0) + t.amount
            curr_total += t.amount
        else:
            prev_by_cat[cat] = prev_by_cat.get(cat, 0.0) + t.amount
            prev_total += t.amount

    active_subs_monthly = sum(
        (s.amount * 4.33 if s.billing_cycle == "weekly" else (s.amount / 12.0 if s.billing_cycle == "yearly" else s.amount))
        for s in subs if s.status == "active"
    )
    active_emis_monthly = sum(e.emi_amount for e in emis if e.status == "active" and e.direction == "payable")
    recurring_total = round(active_subs_monthly + active_emis_monthly, 2)

    all_cats = set(curr_by_cat.keys()) | set(prev_by_cat.keys())
    cat_preds = []
    predicted_variable = 0.0
    for cat in sorted(all_cats):
        c_val = curr_by_cat.get(cat, 0.0)
        p_val = prev_by_cat.get(cat, 0.0)
        pred_val = round((c_val * 0.65 + p_val * 0.35) if p_val > 0 else c_val, 2)
        predicted_variable += pred_val
        trend = "up" if c_val > p_val * 1.1 else ("down" if p_val > 0 and c_val < p_val * 0.9 else "stable")
        cat_preds.append(CategoryPrediction(
            category=cat,
            current_month_spend=round(c_val, 2),
            predicted_next_month=pred_val,
            trend=trend,
        ))

    cat_preds.sort(key=lambda x: x.predicted_next_month, reverse=True)
    next_month_pred = round(predicted_variable + recurring_total, 2)

    suggestions = []
    for b in budgets:
        if b.is_over_budget:
            suggestions.append(
                f"You exceeded your {b.category} budget by ₹{abs(b.remaining_amount):,.0f}. Cap discretionary {b.category} spends next week."
            )
        elif b.progress_percentage >= 80:
            suggestions.append(
                f"{b.category} is at {b.progress_percentage:.0f}% of its monthly limit (₹{b.remaining_amount:,.0f} left)."
            )
    if active_subs_monthly > 0:
        suggestions.append(
            f"Active subscriptions cost ₹{active_subs_monthly:,.0f}/month. Review unused plans in Subscriptions to save instantly."
        )
    if active_emis_monthly > 0:
        suggestions.append(
            f"You have ₹{active_emis_monthly:,.0f}/month in active EMIs. Keep this reserved before discretionary spending."
        )
    if cat_preds and cat_preds[0].predicted_next_month > 0:
        top_c = cat_preds[0]
        save_10 = round(top_c.predicted_next_month * 0.1, 0)
        suggestions.append(
            f"Trimming 10% from your top category ({top_c.category}) could save ~₹{save_10:,.0f} next month."
        )
    if not suggestions:
        suggestions.append("Add transactions, budgets, or subscriptions to unlock tailored saving recommendations.")

    return AIPredictionResponse(
        next_month_predicted_spend=next_month_pred,
        current_month_spend=round(curr_total, 2),
        recurring_commitments_total=recurring_total,
        confidence=0.84 if len(txns) >= 5 else 0.55,
        category_predictions=cat_preds[:6],
        saving_suggestions=suggestions[:5],
    )
