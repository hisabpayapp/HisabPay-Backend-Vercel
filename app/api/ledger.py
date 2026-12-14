from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Query
from app.models.schemas import (
    DashboardKPISummary,
    ContactResponse,
    WhoOwesMeResponse,
    FinancialHealthResponse,
    FinancialHealthComponent,
    TimelineFeedItem,
    TransactionStatus,
    TransactionDirection,
)
from app.services.data_store import db
from app.services.ledger_engine import LedgerCalculationEngine
from app.services.repayment_detector import RepaymentDetector
from app.api.deps import get_current_user

router = APIRouter(prefix="/ledger", tags=["Ledger Calculations & KPIs"])

@router.get("/bootstrap")
def get_ledger_bootstrap(current_user: dict = Depends(get_current_user)):
    """Single-request bootstrap payload combining dashboard KPIs, contacts, txns, groups, reminders, and repayment suggestions."""
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions", "_groups", "_reminders")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)
        groups = db.get_groups(user_id)
        reminders = db.get_reminders(user_id)

    computed_contacts = sorted(
        (LedgerCalculationEngine.calculate_contact_ledger(c, transactions).contact for c in contacts),
        key=lambda x: x.name,
    )
    summary = LedgerCalculationEngine.calculate_dashboard_kpis(contacts, transactions)
    pending_transactions = [t for t in transactions if t.status == TransactionStatus.PENDING_REVIEW]
    repayment_suggestions = RepaymentDetector.find_all_pending_repayment_opportunities(contacts, transactions)
    return {
        "summary": summary,
        "contacts": computed_contacts,
        "transactions": transactions,
        "pending_transactions": pending_transactions,
        "groups": groups,
        "repayment_suggestions": repayment_suggestions,
        "reminders": reminders,
    }

@router.get("/summary", response_model=DashboardKPISummary)
def get_ledger_summary(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)

    kpis = LedgerCalculationEngine.calculate_dashboard_kpis(contacts, transactions)
    return kpis

@router.get("/who-owes-me", response_model=WhoOwesMeResponse)
def get_who_owes_me(
    timeframe: str = Query("all", pattern="^(all|today|week|month|year|custom)$"),
    start_date: Optional[datetime] = Query(None),
    end_date: Optional[datetime] = Query(None),
    current_user: dict = Depends(get_current_user)
):
    """
    Dedicated Who Owes Me analytics engine.
    Computes top debtors, creditors, overdue loans, and recently settled accounts.
    """
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)

    res = LedgerCalculationEngine.calculate_who_owes_me(
        contacts=contacts,
        transactions=transactions,
        timeframe=timeframe,
        start_date=start_date,
        end_date=end_date
    )
    return res

@router.get("/outstanding")
def get_outstanding_ledger(current_user: dict = Depends(get_current_user)):
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)

    kpis = LedgerCalculationEngine.calculate_dashboard_kpis(contacts, transactions)

    receivables = [c for c in kpis.friends_with_pending if c.amount_owed_to_user > 0]
    payables = [c for c in kpis.friends_with_pending if c.amount_owed_by_user > 0]

    return {
        "total_receivable": kpis.total_receivable,
        "total_payable": kpis.total_payable,
        "net_balance": round(kpis.total_receivable - kpis.total_payable, 2),
        "receivables": receivables,
        "payables": payables
    }


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


@router.get("/health", response_model=FinancialHealthResponse)
def get_financial_health(current_user: dict = Depends(get_current_user)):
    """
    Compute composite financial health combining savings rate, debt exposure,
    recurring obligations, budget adherence, and emergency/savings goals progress.
    """
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions", "_budgets", "_subscriptions", "_emis", "_money_goals")):
        contacts = db.get_contacts(user_id)
        transactions = db.get_transactions(user_id)
        budgets = db.get_budgets(user_id)
        subscriptions = [s for s in db.get_subscriptions(user_id) if s.status == "active"]
        emis = [e for e in db.get_emis(user_id) if e.status == "active"]
        goals = db.get_money_goals(user_id)

    kpis = LedgerCalculationEngine.calculate_dashboard_kpis(contacts, transactions)
    active_txns = [
        t for t in transactions
        if t.status in {TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED}
    ]
    total_inflow = sum(t.amount for t in active_txns if t.direction == TransactionDirection.INCOMING)
    total_outflow = sum(t.amount for t in active_txns if t.direction == TransactionDirection.OUTGOING)

    # 1. Savings Rate (25 pts)
    if total_inflow > 0:
        savings_rate_pct = max(-100.0, min(100.0, ((total_inflow - total_outflow) / total_inflow) * 100.0))
        savings_score = max(0, min(25, round((max(0.0, savings_rate_pct) / 30.0) * 25)))
    else:
        savings_rate_pct = 0.0
        savings_score = 10

    # 2. Debt Exposure (25 pts)
    payable_emi_remaining = sum(e.remaining_amount for e in emis if e.direction == "payable")
    total_debt = kpis.total_payable + payable_emi_remaining
    baseline_flow = max(total_inflow, total_outflow, 1.0)
    debt_ratio = (total_debt / baseline_flow) * 100.0 if active_txns or total_debt > 0 else 0.0
    if total_debt == 0:
        debt_score = 25
    elif debt_ratio <= 20:
        debt_score = 22
    elif debt_ratio <= 50:
        debt_score = 16
    elif debt_ratio <= 90:
        debt_score = 10
    else:
        debt_score = 5

    # 3. Recurring Burden (20 pts)
    sub_monthly = 0.0
    for s in subscriptions:
        if s.billing_cycle == "yearly":
            sub_monthly += s.amount / 12.0
        elif s.billing_cycle == "weekly":
            sub_monthly += s.amount * 4.33
        else:
            sub_monthly += s.amount
    emi_monthly = sum(e.emi_amount for e in emis if e.direction == "payable")
    recurring_burden = round(sub_monthly + emi_monthly, 2)
    recurring_ratio = (recurring_burden / max(total_inflow, total_outflow, 10000.0)) * 100.0
    if recurring_burden == 0:
        recurring_score = 20
    elif recurring_ratio <= 25:
        recurring_score = 18
    elif recurring_ratio <= 45:
        recurring_score = 13
    else:
        recurring_score = 7

    # 4. Budget Adherence (15 pts)
    if budgets:
        within_budget = sum(1 for b in budgets if not b.is_over_budget)
        budget_adherence_pct = round((within_budget / len(budgets)) * 100.0, 1)
        budget_score = round((budget_adherence_pct / 100.0) * 15)
    else:
        budget_adherence_pct = 100.0
        budget_score = 10

    # 5. Savings & Emergency Goal Progress (15 pts)
    if goals:
        avg_goal_pct = sum(min(100.0, g.progress_percentage) for g in goals) / len(goals)
        goals_progress_pct = round(avg_goal_pct, 1)
        goals_score = max(4, round((avg_goal_pct / 100.0) * 15))
    else:
        goals_progress_pct = 0.0
        goals_score = 6

    overall_score = max(0, min(100, savings_score + debt_score + recurring_score + budget_score + goals_score))
    grade = (
        "Excellent" if overall_score >= 80
        else "Good" if overall_score >= 65
        else "Fair" if overall_score >= 45
        else "Needs Attention"
    )
    net_worth_ledger = round(
        (kpis.total_receivable - kpis.total_payable)
        + sum(g.current_amount for g in goals)
        - payable_emi_remaining,
        2,
    )

    components = [
        FinancialHealthComponent(
            key="savings_rate",
            label="Savings Rate",
            score=savings_score,
            max_score=25,
            metric_value=f"{savings_rate_pct:.1f}%",
            status="strong" if savings_score >= 19 else "moderate" if savings_score >= 12 else "attention",
        ),
        FinancialHealthComponent(
            key="debt_exposure",
            label="Debt Exposure",
            score=debt_score,
            max_score=25,
            metric_value=f"₹{total_debt:,.0f}",
            status="strong" if debt_score >= 20 else "moderate" if debt_score >= 13 else "attention",
        ),
        FinancialHealthComponent(
            key="recurring_burden",
            label="Monthly Recurring Load",
            score=recurring_score,
            max_score=20,
            metric_value=f"₹{recurring_burden:,.0f}/mo",
            status="strong" if recurring_score >= 16 else "moderate" if recurring_score >= 11 else "attention",
        ),
        FinancialHealthComponent(
            key="budget_adherence",
            label="Budget Discipline",
            score=budget_score,
            max_score=15,
            metric_value=f"{budget_adherence_pct:.0f}% on track" if budgets else "No budgets set",
            status="strong" if budget_score >= 12 else "moderate" if budget_score >= 8 else "attention",
        ),
        FinancialHealthComponent(
            key="goals_progress",
            label="Goals & Emergency Fund",
            score=goals_score,
            max_score=15,
            metric_value=f"{goals_progress_pct:.0f}% avg" if goals else "No goals set",
            status="strong" if goals_score >= 12 else "moderate" if goals_score >= 8 else "attention",
        ),
    ]

    recommendations: List[str] = []
    if total_inflow > 0 and savings_rate_pct < 15:
        recommendations.append("Aim to retain at least 20% of monthly inflows after discretionary outflows.")
    if kpis.total_receivable > 0:
        recommendations.append(f"Follow up on ₹{kpis.total_receivable:,.0f} in pending friend receivables using Reminders.")
    if budgets and budget_adherence_pct < 100:
        recommendations.append("Review over-limit categories in Monthly Budgets to trim variable spending.")
    elif not budgets:
        recommendations.append("Create monthly category budgets so HisabPay can alert you before overspending.")
    if not goals:
        recommendations.append("Set up an Emergency Fund goal under Savings Goals to strengthen resilience.")
    if not recommendations:
        recommendations.append("Healthy cashflow discipline! Keep recording incoming repayments and recurring bills.")

    return FinancialHealthResponse(
        overall_score=overall_score,
        grade=grade,
        savings_rate_pct=round(savings_rate_pct, 1),
        debt_to_outflow_ratio=round(debt_ratio, 1),
        recurring_monthly_burden=recurring_burden,
        budget_adherence_pct=budget_adherence_pct,
        goals_progress_pct=goals_progress_pct,
        net_worth_ledger=net_worth_ledger,
        components=components,
        recommendations=recommendations,
    )


@router.get("/timeline", response_model=List[TimelineFeedItem])
def get_unified_financial_timeline(
    item_type: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """
    Chronological financial timeline combining transactions, friend payments,
    upcoming subscriptions & EMIs, savings milestones, and budget alerts.
    """
    user_id = current_user["uid"]
    with db.user_read_scope(user_id, ("_contacts", "_transactions", "_subscriptions", "_emis", "_money_goals", "_budgets")):
        txns = db.get_transactions(user_id)
        subs = [s for s in db.get_subscriptions(user_id) if s.status == "active"]
        emis = [e for e in db.get_emis(user_id) if e.status == "active"]
        goals = db.get_money_goals(user_id)
        budgets = db.get_budgets(user_id)

    feed: List[TimelineFeedItem] = []

    for t in txns:
        if t.status in {TransactionStatus.REJECTED, TransactionStatus.DUPLICATE}:
            continue
        cls_label = t.classification.value.replace("_", " ").title()
        person = t.contact_name or "Contact"
        feed.append(
            TimelineFeedItem(
                id=f"txn_{t.id}",
                item_type="transaction",
                title=f"{person} • {cls_label}",
                subtitle=t.description or f"{t.payment_method.value} ({t.source.value})",
                amount=t.amount,
                currency=t.currency,
                direction=t.direction.value,
                timestamp=_utc_iso(t.transaction_date),
                badge=cls_label,
                status=t.status.value,
                contact_id=t.contact_id,
                source=t.source.value,
            )
        )

    for s in subs:
        feed.append(
            TimelineFeedItem(
                id=f"sub_{s.id}",
                item_type="bill_due",
                title=f"Recurring Bill: {s.name}",
                subtitle=f"{s.billing_cycle.title()} • {s.payment_method}",
                amount=s.amount,
                currency=s.currency,
                direction="outgoing",
                timestamp=_utc_iso(s.next_billing_date),
                badge=f"{s.billing_cycle.title()} Sub",
                status=s.status,
                source="subscription",
            )
        )

    for e in emis:
        feed.append(
            TimelineFeedItem(
                id=f"emi_{e.id}",
                item_type="emi_due",
                title=f"EMI Due: {e.title}",
                subtitle=f"{e.lender_or_person} • {e.paid_installments}/{e.total_installments} paid",
                amount=e.emi_amount,
                currency=e.currency,
                direction="outgoing" if e.direction == "payable" else "incoming",
                timestamp=_utc_iso(e.next_due_date),
                badge="EMI",
                status=e.status,
                source="emi",
            )
        )

    for g in goals:
        feed.append(
            TimelineFeedItem(
                id=f"goal_{g.id}",
                item_type="goal_milestone",
                title=f"Goal {'Completed' if g.is_completed else 'Milestone'}: {g.title}",
                subtitle=f"Saved ₹{g.current_amount:,.0f} of ₹{g.target_amount:,.0f} ({g.progress_percentage:.0f}%)",
                amount=g.current_amount,
                currency="INR",
                direction="incoming",
                timestamp=_utc_iso(g.created_at),
                badge="Goal",
                status="completed" if g.is_completed else "active",
                source="goal",
            )
        )

    for b in budgets:
        if b.is_over_budget or b.progress_percentage >= 85:
            feed.append(
                TimelineFeedItem(
                    id=f"budget_{b.id}",
                    item_type="budget_alert",
                    title=f"Budget Alert: {b.category}",
                    subtitle=f"Spent ₹{b.spent_amount:,.0f} of ₹{b.monthly_limit:,.0f} ({b.progress_percentage:.0f}%)",
                    amount=b.spent_amount,
                    currency=b.currency,
                    direction="outgoing",
                    timestamp=_utc_iso(b.created_at),
                    badge="Over Budget" if b.is_over_budget else "Near Limit",
                    status="over_budget" if b.is_over_budget else "warning",
                    source="budget",
                )
            )

    if item_type and item_type != "all":
        feed = [f for f in feed if f.item_type == item_type]

    feed.sort(key=lambda x: x.timestamp, reverse=True)
    return feed[:100]
