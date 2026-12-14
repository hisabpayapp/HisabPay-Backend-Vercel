from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
from app.models.schemas import (
    TransactionResponse,
    TransactionClassification,
    TransactionDirection,
    TransactionStatus,
    ContactResponse,
    FriendLedgerSummary,
    DashboardKPISummary,
    TimelineItem,
    TrustMetrics,
    WhoOwesMeResponse
)

class LedgerCalculationEngine:
    """
    Auditable Financial Ledger Calculation Engine for HisabPay.
    
    Principles:
    1. Auditable: Balances are strictly derived from confirmed transactions.
    2. Strict Classification:
       - LOAN (outgoing): Creates a receivable (friend owes user).
       - BORROW (incoming): Creates a payable (user owes friend).
       - REPAYMENT (incoming): Reduces receivable (friend paying back user).
       - REPAYMENT (outgoing): Reduces payable (user paying back friend).
       - SHARED_EXPENSE (outgoing): User paid bill on behalf of friend -> increases receivable.
       - SHARED_EXPENSE (incoming): Friend paid bill on behalf of user -> increases payable.
       - SETTLEMENT (incoming/outgoing): Directly reconciles outstanding balances.
       - GROUP_EXPENSE: Portioned split bill.
       - GIFT & TRANSFER: Do NOT impact loan receivables or payables.
    3. Status Filtering:
       - Only CONFIRMED and RESOLVED transactions mutate balances.
       - DISPUTED, PENDING_REVIEW, REVERSED, DUPLICATE, and REJECTED do not mutate debt balances.
    4. Multi-Currency Support:
       - Computes balances separately per currency (INR, USD, EUR, etc.) to prevent mixing.
    5. Private Trust Metrics:
       - Computes private repayment discipline indicators (on-time %, loan counts).
    """

    @staticmethod
    def _dt_utc(dt: datetime) -> datetime:
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @classmethod
    def calculate_contact_ledger(
        cls,
        contact: ContactResponse,
        transactions: List[TransactionResponse]
    ) -> FriendLedgerSummary:
        """Calculate detailed multi-currency ledger summary and timeline for a specific friend."""
        # Filter transactions belonging to this contact
        contact_txns = [t for t in transactions if t.contact_id == contact.id]
        
        # Sort chronologically for timeline & running balance calculation
        sorted_txns = sorted(contact_txns, key=lambda x: cls._dt_utc(x.transaction_date))

        # Multi-currency trackers: { "INR": { "sent": 0.0, "received": 0.0, "receivable": 0.0, "payable": 0.0 } }
        currencies: Dict[str, Dict[str, float]] = {}
        
        total_sent = 0.0
        total_received = 0.0

        loans_given = 0.0
        repayments_received = 0.0
        shared_expense_receivable = 0.0

        loans_borrowed = 0.0
        repayments_made = 0.0
        shared_expense_payable = 0.0

        settlements_received = 0.0
        settlements_paid = 0.0

        # Trust metric counters
        loans_given_count = 0
        loans_settled_count = 0
        partial_repayments_count = 0
        loans_with_due_dates = 0
        on_time_loans_count = 0
        disputes_count = 0

        # Running balance tracker for primary currency (INR or contact preferred)
        running_net_balance = 0.0
        timeline_items: List[TimelineItem] = []

        primary_curr = contact.preferred_currency or "INR"

        for txn in sorted_txns:
            amt = float(txn.amount)
            curr = txn.currency or primary_curr
            
            if curr not in currencies:
                currencies[curr] = {
                    "sent": 0.0,
                    "received": 0.0,
                    "loans_given": 0.0,
                    "repayments_received": 0.0,
                    "loans_borrowed": 0.0,
                    "repayments_made": 0.0,
                    "net_balance": 0.0,
                    "receivable": 0.0,
                    "payable": 0.0
                }

            # Trust metrics scanning
            if txn.classification == TransactionClassification.LOAN:
                loans_given_count += 1
                if txn.due_date:
                    loans_with_due_dates += 1
            elif txn.classification == TransactionClassification.REPAYMENT:
                if txn.parent_loan_id or txn.repayment_for_id:
                    partial_repayments_count += 1
            if txn.status == TransactionStatus.DISPUTED or txn.is_disputed:
                disputes_count += 1

            # Only CONFIRMED and RESOLVED mutate ledger balances
            is_active = txn.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]

            if is_active:
                if txn.direction == TransactionDirection.OUTGOING:
                    total_sent += amt
                    currencies[curr]["sent"] += amt
                    if txn.classification == TransactionClassification.LOAN:
                        loans_given += amt
                        currencies[curr]["loans_given"] += amt
                        running_net_balance += amt
                    elif txn.classification == TransactionClassification.REPAYMENT:
                        repayments_made += amt
                        currencies[curr]["repayments_made"] += amt
                        running_net_balance += amt
                    elif txn.classification in [TransactionClassification.SHARED_EXPENSE, TransactionClassification.GROUP_EXPENSE]:
                        shared_expense_receivable += amt
                        currencies[curr]["loans_given"] += amt
                        running_net_balance += amt
                    elif txn.classification == TransactionClassification.SETTLEMENT:
                        settlements_paid += amt
                        running_net_balance += amt
                elif txn.direction == TransactionDirection.INCOMING:
                    total_received += amt
                    currencies[curr]["received"] += amt
                    if txn.classification == TransactionClassification.BORROW:
                        loans_borrowed += amt
                        currencies[curr]["loans_borrowed"] += amt
                        running_net_balance -= amt
                    elif txn.classification == TransactionClassification.REPAYMENT:
                        repayments_received += amt
                        currencies[curr]["repayments_received"] += amt
                        running_net_balance -= amt
                        # Check on-time settlement if linked to loan
                        if txn.due_date and cls._dt_utc(txn.transaction_date) <= cls._dt_utc(txn.due_date):
                            on_time_loans_count += 1
                    elif txn.classification in [TransactionClassification.SHARED_EXPENSE, TransactionClassification.GROUP_EXPENSE]:
                        shared_expense_payable += amt
                        currencies[curr]["loans_borrowed"] += amt
                        running_net_balance -= amt
                    elif txn.classification == TransactionClassification.SETTLEMENT:
                        settlements_received += amt
                        running_net_balance -= amt

            # Build timeline event
            event_type = f"{txn.classification.value}_{txn.direction.value}"
            title = f"{txn.classification.value.replace('_', ' ').capitalize()} ({txn.payment_method.value})"
            if txn.is_disputed or txn.status == TransactionStatus.DISPUTED:
                title += " [DISPUTED]"

            timeline_items.append(TimelineItem(
                id=txn.id,
                date=txn.transaction_date,
                event_type=event_type,
                amount=amt,
                currency=curr,
                direction=txn.direction,
                classification=txn.classification,
                title=title,
                description=txn.description or txn.notes,
                running_balance_after=round(running_net_balance, 2),
                status=txn.status,
                parent_loan_id=txn.parent_loan_id or txn.repayment_for_id
            ))

        # Calculate per-currency bilateral positions
        balances_by_currency: Dict[str, Dict[str, float]] = {}
        for c, data in currencies.items():
            c_receivable = round(max(0.0, data["loans_given"] - data["repayments_received"]), 2)
            c_payable = round(max(0.0, data["loans_borrowed"] - data["repayments_made"]), 2)
            c_net = round(c_receivable - c_payable, 2)
            balances_by_currency[c] = {
                "receivable": c_receivable,
                "payable": c_payable,
                "net_balance": c_net,
                "sent": round(data["sent"], 2),
                "received": round(data["received"], 2)
            }

        # Primary currency net position calculation
        gross_receivable = (loans_given + shared_expense_receivable) - (repayments_received + settlements_received)
        gross_payable = (loans_borrowed + shared_expense_payable) - (repayments_made + settlements_paid)
        net_balance = round(gross_receivable - gross_payable, 2)
        
        if net_balance > 0:
            outstanding_receivable = net_balance
            outstanding_payable = 0.0
            status = "pending"
        elif net_balance < 0:
            outstanding_receivable = 0.0
            outstanding_payable = abs(net_balance)
            status = "pending"
        else:
            outstanding_receivable = 0.0
            outstanding_payable = 0.0
            status = "settled"

        # Trust Metrics calculation
        loans_settled_count = loans_given_count if status == "settled" and loans_given_count > 0 else max(0, loans_given_count - 1)
        on_time_rate = 100.0
        if loans_with_due_dates > 0:
            on_time_rate = round((on_time_loans_count / loans_with_due_dates) * 100.0, 1)

        trust_metrics = TrustMetrics(
            total_loans_given_count=loans_given_count,
            total_loans_settled_count=loans_settled_count,
            partial_repayments_count=partial_repayments_count,
            on_time_settlement_rate=on_time_rate,
            disputes_count=disputes_count,
            is_private_indicator=True,
            notice="Private personal repayment history. Never shared publicly or used as a credit rating."
        )

        updated_contact = contact.model_copy(update={
            "total_sent": round(total_sent, 2),
            "total_received": round(total_received, 2),
            "total_returned": round(repayments_received + settlements_received, 2),
            "amount_owed_to_user": outstanding_receivable,
            "amount_owed_by_user": outstanding_payable,
            "net_balance": net_balance,
            "status": status,
            "trust_metrics": trust_metrics
        })

        active_contact_txns = [t for t in contact_txns if t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]]

        return FriendLedgerSummary(
            contact=updated_contact,
            total_sent=round(total_sent, 2),
            total_received=round(total_received, 2),
            total_loans_given=round(loans_given, 2),
            repayments_received=round(repayments_received, 2),
            total_loans_borrowed=round(loans_borrowed, 2),
            repayments_made=round(repayments_made, 2),
            outstanding_receivable=outstanding_receivable,
            outstanding_payable=outstanding_payable,
            net_balance=net_balance,
            transaction_count=len(active_contact_txns),
            transactions=sorted(active_contact_txns, key=lambda x: cls._dt_utc(x.transaction_date), reverse=True),
            timeline=sorted(timeline_items, key=lambda x: cls._dt_utc(x.date), reverse=True),
            balances_by_currency=balances_by_currency
        )

    @classmethod
    def calculate_dashboard_kpis(
        cls,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse]
    ) -> DashboardKPISummary:
        """Calculate overall user financial dashboard KPIs including multi-currency and reviews."""
        confirmed_txns = [
            t for t in transactions 
            if t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
        ]
        
        total_sent = 0.0
        total_received = 0.0
        now = datetime.now(timezone.utc)
        monthly_count = 0
        pending_reviews_count = 0
        disputed_count = 0
        active_currencies = set(["INR"])

        for txn in transactions:
            if txn.currency:
                active_currencies.add(txn.currency)
            if txn.status == TransactionStatus.PENDING_REVIEW:
                pending_reviews_count += 1
            if txn.status == TransactionStatus.DISPUTED or txn.is_disputed:
                disputed_count += 1

        for txn in confirmed_txns:
            amt = float(txn.amount)
            if txn.direction == TransactionDirection.OUTGOING:
                total_sent += amt
            elif txn.direction == TransactionDirection.INCOMING:
                total_received += amt

            t_date = txn.transaction_date
            if t_date.tzinfo is None:
                t_date = t_date.replace(tzinfo=timezone.utc)
            if t_date.year == now.year and t_date.month == now.month:
                monthly_count += 1

        total_receivable = 0.0
        total_payable = 0.0
        updated_contacts: List[ContactResponse] = []
        friends_with_pending: List[ContactResponse] = []

        for contact in contacts:
            summary = cls.calculate_contact_ledger(contact, transactions)
            updated_contact = summary.contact
            updated_contacts.append(updated_contact)

            if updated_contact.amount_owed_to_user > 0:
                total_receivable += updated_contact.amount_owed_to_user
            if updated_contact.amount_owed_by_user > 0:
                total_payable += updated_contact.amount_owed_by_user

            if updated_contact.status == "pending":
                friends_with_pending.append(updated_contact)

        # Sort friends with pending balances by highest absolute net balance
        friends_with_pending.sort(key=lambda c: abs(c.net_balance), reverse=True)

        sorted_recent = sorted(transactions, key=lambda x: cls._dt_utc(x.transaction_date), reverse=True)[:10]

        return DashboardKPISummary(
            total_sent=round(total_sent, 2),
            total_received=round(total_received, 2),
            total_outstanding=round(total_receivable + total_payable, 2),
            total_receivable=round(total_receivable, 2),
            total_payable=round(total_payable, 2),
            people_tracked=len(contacts),
            monthly_transaction_count=monthly_count,
            recent_transactions=sorted_recent,
            friends_with_pending=friends_with_pending,
            pending_reviews_count=pending_reviews_count,
            disputed_count=disputed_count,
            primary_currency="INR",
            currencies_active=sorted(list(active_currencies))
        )

    @classmethod
    def calculate_who_owes_me(
        cls,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse],
        timeframe: str = "all",
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None
    ) -> WhoOwesMeResponse:
        """
        Calculates dedicated Who Owes Me analytics across contacts and time filters.
        """
        now = datetime.now(timezone.utc)
        filtered_txns = transactions

        if timeframe == "today":
            filtered_txns = [t for t in transactions if cls._dt_utc(t.transaction_date).date() == now.date()]
        elif timeframe == "week":
            filtered_txns = [t for t in transactions if (now - cls._dt_utc(t.transaction_date)).days <= 7]
        elif timeframe == "month":
            filtered_txns = [t for t in transactions if cls._dt_utc(t.transaction_date).year == now.year and cls._dt_utc(t.transaction_date).month == now.month]
        elif timeframe == "year":
            filtered_txns = [t for t in transactions if cls._dt_utc(t.transaction_date).year == now.year]
        elif timeframe == "custom" and start_date and end_date:
            s_utc = cls._dt_utc(start_date)
            e_utc = cls._dt_utc(end_date)
            filtered_txns = [t for t in transactions if s_utc <= cls._dt_utc(t.transaction_date) <= e_utc]

        # Calculate contact summaries
        top_debtors = []
        top_creditors = []
        recently_settled = []
        overdue_loans = []
        total_receivable = 0.0
        total_payable = 0.0
        pending_count = 0

        for contact in contacts:
            summary = cls.calculate_contact_ledger(contact, filtered_txns)
            c = summary.contact

            if c.amount_owed_to_user > 0:
                total_receivable += c.amount_owed_to_user
                top_debtors.append({
                    "id": c.id,
                    "name": c.name,
                    "phone": c.phone,
                    "upi_id": c.upi_id,
                    "amount_owed": c.amount_owed_to_user,
                    "net_balance": c.net_balance,
                    "status": c.status
                })
            elif c.amount_owed_by_user > 0:
                total_payable += c.amount_owed_by_user
                top_creditors.append({
                    "id": c.id,
                    "name": c.name,
                    "phone": c.phone,
                    "amount_owed": c.amount_owed_by_user,
                    "net_balance": c.net_balance,
                    "status": c.status
                })
            else:
                recently_settled.append({
                    "id": c.id,
                    "name": c.name,
                    "settled_at": now.isoformat(),
                    "total_volume": c.total_sent + c.total_received
                })

            if c.status == "pending":
                pending_count += 1

        # Check for overdue loans in transactions
        for t in filtered_txns:
            if (
                t.classification == TransactionClassification.LOAN and
                t.direction == TransactionDirection.OUTGOING and
                t.due_date and
                cls._dt_utc(t.due_date) < now and
                t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
            ):
                overdue_loans.append({
                    "id": t.id,
                    "contact_id": t.contact_id,
                    "contact_name": t.contact_name or "Friend",
                    "amount": t.amount,
                    "due_date": t.due_date.isoformat(),
                    "days_overdue": (now - cls._dt_utc(t.due_date)).days
                })

        top_debtors.sort(key=lambda x: x["amount_owed"], reverse=True)
        top_creditors.sort(key=lambda x: x["amount_owed"], reverse=True)

        return WhoOwesMeResponse(
            total_receivable=round(total_receivable, 2),
            total_payable=round(total_payable, 2),
            net_receivable=round(total_receivable - total_payable, 2),
            pending_settlements_count=pending_count,
            overdue_loans=overdue_loans[:10],
            recently_settled=recently_settled[:10],
            top_debtors=top_debtors,
            top_creditors=top_creditors,
            timeframe=timeframe
        )
