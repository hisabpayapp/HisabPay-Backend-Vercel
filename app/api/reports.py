import io
import csv
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Response, Query
from app.services.data_store import db
from app.services.ledger_engine import LedgerCalculationEngine
from app.models.schemas import TransactionDirection, TransactionStatus, TransactionClassification
from app.api.deps import get_current_user

router = APIRouter(prefix="/reports", tags=["Reports & Analytics"])

@router.get("/monthly")
def get_monthly_analytics(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id, status=TransactionStatus.CONFIRMED)

    # Group by Year-Month
    monthly_data: Dict[str, Dict[str, float]] = {}
    payment_methods: Dict[str, float] = {}
    categories: Dict[str, float] = {}

    for t in transactions:
        m_key = t.transaction_date.strftime("%Y-%m")
        if m_key not in monthly_data:
            monthly_data[m_key] = {"sent": 0.0, "received": 0.0, "loans": 0.0, "repayments": 0.0}

        amt = float(t.amount)
        if t.direction == TransactionDirection.OUTGOING:
            monthly_data[m_key]["sent"] += amt
            if t.classification == TransactionClassification.LOAN:
                monthly_data[m_key]["loans"] += amt
        elif t.direction == TransactionDirection.INCOMING:
            monthly_data[m_key]["received"] += amt
            if t.classification == TransactionClassification.REPAYMENT:
                monthly_data[m_key]["repayments"] += amt

        # Payment methods distribution
        method_name = t.payment_method.value
        payment_methods[method_name] = payment_methods.get(method_name, 0.0) + amt

        # Category distribution
        cat_name = t.category or "General"
        categories[cat_name] = categories.get(cat_name, 0.0) + amt

    months_sorted = sorted(monthly_data.keys())
    chart_series = [
        {
            "month": m,
            "sent": round(monthly_data[m]["sent"], 2),
            "received": round(monthly_data[m]["received"], 2),
            "loans": round(monthly_data[m]["loans"], 2),
            "repayments": round(monthly_data[m]["repayments"], 2)
        }
        for m in months_sorted
    ]

    return {
        "monthly_trends": chart_series,
        "payment_method_distribution": payment_methods,
        "category_distribution": categories
    }

@router.get("/categories")
def get_category_breakdown(current_user: dict = Depends(get_current_user)):
    """Category-wise breakdown of expenses and lending."""
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id, status=TransactionStatus.CONFIRMED)

    cat_breakdown: Dict[str, Dict[str, Any]] = {}
    for t in transactions:
        cat = t.category or "General"
        if cat not in cat_breakdown:
            cat_breakdown[cat] = {"total_amount": 0.0, "count": 0, "outgoing": 0.0, "incoming": 0.0}
        
        amt = float(t.amount)
        cat_breakdown[cat]["total_amount"] += amt
        cat_breakdown[cat]["count"] += 1
        if t.direction == TransactionDirection.OUTGOING:
            cat_breakdown[cat]["outgoing"] += amt
        else:
            cat_breakdown[cat]["incoming"] += amt

    results = [
        {
            "category": k,
            "total_amount": round(v["total_amount"], 2),
            "count": v["count"],
            "outgoing": round(v["outgoing"], 2),
            "incoming": round(v["incoming"], 2)
        }
        for k, v in cat_breakdown.items()
    ]
    return sorted(results, key=lambda x: x["total_amount"], reverse=True)

@router.get("/annual")
def get_annual_report(
    year: int = Query(None, ge=2020, le=2030),
    current_user: dict = Depends(get_current_user)
):
    """Annual financial summary and comparison."""
    target_year = year or datetime.now(timezone.utc).year
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id, status=TransactionStatus.CONFIRMED)

    year_txns = [t for t in transactions if t.transaction_date.year == target_year]

    total_sent = sum(t.amount for t in year_txns if t.direction == TransactionDirection.OUTGOING)
    total_received = sum(t.amount for t in year_txns if t.direction == TransactionDirection.INCOMING)
    total_lent = sum(t.amount for t in year_txns if t.classification == TransactionClassification.LOAN)
    total_repaid = sum(t.amount for t in year_txns if t.classification == TransactionClassification.REPAYMENT)

    return {
        "year": target_year,
        "total_transactions": len(year_txns),
        "total_sent": round(total_sent, 2),
        "total_received": round(total_received, 2),
        "total_lent": round(total_lent, 2),
        "total_repaid": round(total_repaid, 2),
        "net_annual_position": round(total_received - total_sent, 2)
    }

@router.get("/friends")
def get_friends_report(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)

    friend_summaries = []
    for c in contacts:
        summary = LedgerCalculationEngine.calculate_contact_ledger(c, transactions)
        friend_summaries.append({
            "contact_id": c.id,
            "name": c.name,
            "phone": c.phone,
            "total_sent": summary.total_sent,
            "total_received": summary.total_received,
            "total_loans_given": summary.total_loans_given,
            "repayments_received": summary.repayments_received,
            "net_balance": summary.net_balance,
            "status": summary.contact.status,
            "trust_metrics": summary.contact.trust_metrics.model_dump() if summary.contact.trust_metrics else None
        })

    return sorted(friend_summaries, key=lambda x: abs(x["net_balance"]), reverse=True)

@router.get("/export")
def export_transactions_csv(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "Transaction ID", "Date", "Contact", "Amount", "Currency",
        "Direction", "Classification", "Category", "Payment Method", "Reference ID", "Status", "Description"
    ])

    for t in transactions:
        writer.writerow([
            t.id,
            t.transaction_date.strftime("%Y-%m-%d %H:%M"),
            t.contact_name or "Unknown",
            f"{t.amount:.2f}",
            t.currency,
            t.direction.value,
            t.classification.value,
            t.category or "General",
            t.payment_method.value,
            t.reference_id or "",
            t.status.value,
            t.description or ""
        ])

    csv_data = output.getvalue()
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=hisabpay_export_{datetime.now().strftime('%Y%m%d')}.csv"}
    )

@router.get("/overview")
def get_reports_overview(
    year: int = Query(None, ge=2020, le=2030),
    current_user: dict = Depends(get_current_user),
):
    """Combined analytics payload (monthly trends, friend stats, categories, annual) in one request."""
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions")):
        monthly = get_monthly_analytics(current_user=current_user)
        categories = get_category_breakdown(current_user=current_user)
        annual = get_annual_report(year=year, current_user=current_user)
        friends = get_friends_report(current_user=current_user)
    return {
        "monthly": monthly,
        "categories": categories,
        "annual": annual,
        "friends": friends,
    }
def get_monthly_wrapped(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    current_user: dict = Depends(get_current_user)
):
    """
    Feature 10: Monthly Money Wrapped recap.
    Computes shareable, privacy-safe metrics (Total lent, recovered, top partner, top category, trends).
    """
    user_id = current_user["uid"]
    transactions = db.get_transactions(user_id, status=TransactionStatus.CONFIRMED)
    now = datetime.now(timezone.utc)
    target_month = month or now.month
    target_year = year or now.year

    month_txns = [
        t for t in transactions
        if t.transaction_date.month == target_month and t.transaction_date.year == target_year
    ]

    total_sent = 0.0
    total_received = 0.0
    confirmed_lending = 0.0
    repayments_recovered = 0.0
    partner_counts: Dict[str, int] = {}
    category_totals: Dict[str, float] = {}

    for t in month_txns:
        amt = t.amount
        c_name = t.contact_name or "Friend"
        partner_counts[c_name] = partner_counts.get(c_name, 0) + 1
        cat = t.category or "General"
        category_totals[cat] = category_totals.get(cat, 0.0) + amt

        if t.direction == TransactionDirection.OUTGOING:
            total_sent += amt
            if t.classification == TransactionClassification.LOAN:
                confirmed_lending += amt
        elif t.direction == TransactionDirection.INCOMING:
            total_received += amt
            if t.classification == TransactionClassification.REPAYMENT:
                repayments_recovered += amt

    most_frequent_partner = max(partner_counts.items(), key=lambda x: x[1])[0] if partner_counts else "None"
    top_categories = sorted(
        [{"category": k, "amount": round(v, 2)} for k, v in category_totals.items()],
        key=lambda x: x["amount"],
        reverse=True
    )[:5]

    month_names = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
    m_name = month_names[target_month - 1]

    # Calculate discipline score
    discipline_score = "A+" if repayments_recovered >= confirmed_lending else ("A" if repayments_recovered > 0 else "B+")

    shareable_card_text = (
        f"🌟 My HisabPay Money Wrapped for {m_name} {target_year}:\n"
        f"• Tracked {len(month_txns)} personal financial exchanges\n"
        f"• Confirmed Lending: ₹{confirmed_lending:,.0f}\n"
        f"• Repayments Recovered: ₹{repayments_recovered:,.0f}\n"
        f"• Financial Discipline: {discipline_score}\n"
        f"Track your money. Know your people with HisabPay!"
    )

    return {
        "month_name": m_name,
        "year": target_year,
        "total_transactions": len(month_txns),
        "total_sent": round(total_sent, 2),
        "total_received": round(total_received, 2),
        "confirmed_lending": round(confirmed_lending, 2),
        "repayments_recovered": round(repayments_recovered, 2),
        "net_financial_flow": round(total_received - total_sent, 2),
        "most_frequent_partner": most_frequent_partner,
        "top_categories": top_categories,
        "discipline_score": discipline_score,
        "shareable_card_text": shareable_card_text
    }
