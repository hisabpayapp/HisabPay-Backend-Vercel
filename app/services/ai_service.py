import os
import re
from typing import List, Dict, Any, Optional
from datetime import datetime, timezone, timedelta
from app.core.config import settings
from app.models.schemas import (
    ContactResponse,
    TransactionResponse,
    TransactionDirection,
    TransactionClassification,
    TransactionStatus,
    PaymentMethod,
    AIQueryResponse,
    VoiceParseResponse,
    NLSearchResponse,
    AnomalyReportResponse,
    AnomalyItem,
    AIMonthlySummaryResponse
)
from app.services.ledger_engine import LedgerCalculationEngine

class HisabPayAIService:
    """
    HisabPay AI Financial Intelligence Service.
    
    Provides:
    1. Grounded natural-language query resolution (LLM with deterministic rule engine fallback).
    2. Voice-based transaction parsing.
    3. Natural-language transaction search across dates, amounts, categories, and friends.
    4. Anomaly detection (duplicates, sudden high spikes, overdue loans).
    5. Monthly financial insights and discipline summaries.
    """

    @classmethod
    def query_ledger(
        cls,
        user_query: str,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse],
        budgets: Optional[List[Any]] = None,
        emis: Optional[List[Any]] = None,
    ) -> AIQueryResponse:
        """Process user's natural language question and optional actionable drafts."""
        q_clean = user_query.strip().lower()

        # Update contacts to reflect current ledger state
        updated_contacts: List[ContactResponse] = []
        for c in contacts:
            summary = LedgerCalculationEngine.calculate_contact_ledger(c, transactions)
            updated_contacts.append(summary.contact)

        kpis = LedgerCalculationEngine.calculate_dashboard_kpis(updated_contacts, transactions)
        name_map = {c.name.lower(): c for c in updated_contacts}
        proposed_action = cls._detect_proposed_action(user_query, updated_contacts)

        # Check for OpenAI key
        if settings.OPENAI_API_KEY and settings.OPENAI_API_KEY != "your_openai_api_key_here":
            try:
                from openai import OpenAI
                client = OpenAI(api_key=settings.OPENAI_API_KEY)
                
                context_str = cls._build_context_prompt(kpis, updated_contacts, transactions)
                system_prompt = (
                    "You are HisabPay AI, an expert personal financial intelligence assistant. "
                    "Answer questions strictly using the provided ground-truth ledger data. "
                    "Never invent figures, never ask for banking credentials, OTPs, or UPI PINs. "
                    "Use Indian Rupee notation (₹1,500.00)."
                )

                response = client.chat.completions.create(
                    model=settings.AI_MODEL,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"Context:\n{context_str}\n\nUser Question: {user_query}"}
                    ],
                    temperature=0.1
                )
                answer = response.choices[0].message.content or "No response from AI."
                return AIQueryResponse(
                    query=user_query,
                    answer=answer,
                    date_range="All-time to date",
                    confidence=0.98,
                    is_estimated=False,
                    proposed_action=proposed_action,
                )
            except Exception:
                pass

        return cls._rule_based_query_resolver(
            q_clean,
            user_query,
            kpis,
            updated_contacts,
            transactions,
            name_map,
            proposed_action=proposed_action,
            budgets=budgets or [],
            emis=emis or [],
        )

    @classmethod
    def _detect_proposed_action(
        cls,
        user_query: str,
        contacts: List[ContactResponse],
    ) -> Optional[Dict[str, Any]]:
        """Detect actionable intents so users can 1-tap create a budget, reminder, or subscription."""
        lower = user_query.lower()
        amt_match = re.search(r"(?:₹|rs\.?|inr)?\s*(\d+(?:,\d+)*(?:\.\d{1,2})?)", lower)
        amt_val: Optional[float] = None
        if amt_match:
            try:
                val = float(amt_match.group(1).replace(",", ""))
                if val > 0:
                    amt_val = val
            except ValueError:
                amt_val = None

        wants_create = any(w in lower for w in ["create", "set", "add", "make", "start", "draft", "schedule", "track"])

        # 1. Budget creation draft
        if "budget" in lower and (wants_create or amt_val is not None):
            category = "General"
            if any(w in lower for w in ["food", "dining", "swiggy", "zomato", "restaurant"]):
                category = "Food & Dining"
            elif any(w in lower for w in ["grocer", "blinkit", "zepto", "market"]):
                category = "Groceries"
            elif any(w in lower for w in ["travel", "uber", "ola", "fuel", "flight"]):
                category = "Travel"
            elif any(w in lower for w in ["shop", "amazon", "flipkart", "clothes"]):
                category = "Shopping"
            elif any(w in lower for w in ["rent", "bill", "electric", "wifi", "utility"]):
                category = "Rent & Utilities"
            elif any(w in lower for w in ["movie", "entertain", "fun"]):
                category = "Entertainment"
            limit_amt = amt_val if amt_val else 5000.0
            return {
                "action_type": "create_budget",
                "label": f"Create ₹{limit_amt:,.0f} {category} Budget",
                "payload": {
                    "category": category,
                    "monthly_limit": limit_amt,
                    "currency": "INR",
                },
            }

        # 2. Reminder creation draft
        if "remind" in lower or "reminder" in lower:
            target = next((c for c in contacts if c.name.lower() in lower), None)
            if not target:
                debtors = sorted([c for c in contacts if c.amount_owed_to_user > 0], key=lambda c: c.amount_owed_to_user, reverse=True)
                target = debtors[0] if debtors else None
            if target:
                rem_amt = amt_val if amt_val else (target.amount_owed_to_user if target.amount_owed_to_user > 0 else 500.0)
                return {
                    "action_type": "create_reminder",
                    "label": f"Draft Reminder for {target.name} (₹{rem_amt:,.0f})",
                    "payload": {
                        "contact_id": target.id,
                        "contact_name": target.name,
                        "amount": rem_amt,
                        "message": f"Friendly reminder for pending ₹{rem_amt:,.0f} balance.",
                        "due_in_days": 3,
                    },
                }

        # 3. Subscription tracking draft
        if any(w in lower for w in ["subscription", "recurring", "auto pay"]) and amt_val:
            known = ["netflix", "spotify", "prime", "hotstar", "youtube", "icloud", "chatgpt", "gym", "wifi", "airtel", "jio"]
            sub_name = next((k.title() for k in known if k in lower), "Recurring Plan")
            return {
                "action_type": "create_subscription",
                "label": f"Track {sub_name} (₹{amt_val:,.0f}/mo)",
                "payload": {
                    "name": sub_name,
                    "amount": amt_val,
                    "billing_cycle": "monthly",
                    "category": "Subscriptions",
                },
            }

        return None

    @classmethod
    def parse_voice_transaction(
        cls,
        raw_transcript: str,
        contacts: List[ContactResponse]
    ) -> VoiceParseResponse:
        """Parse spoken or written text into a structured transaction draft."""
        text = raw_transcript.strip()
        lower = text.lower()

        # 1. Extract amount
        # Matches ₹500, Rs 500, 500 rupees, 500 bucks, or plain numbers
        amount = None
        amount_match = re.search(r'(?:₹|rs\.?|inr)?\s*(\d+(?:,\d+)*(?:\.\d{1,2})?)\s*(?:rs|rupees|bucks|₹)?', lower)
        if amount_match:
            try:
                amt_str = amount_match.group(1).replace(",", "")
                amount = float(amt_str)
            except ValueError:
                pass

        # 2. Identify Contact
        matched_contact: Optional[ContactResponse] = None
        for c in contacts:
            if c.name.lower() in lower:
                matched_contact = c
                break
            # Check aliases
            for alias in c.aliases:
                if alias.lower() in lower:
                    matched_contact = c
                    break

        # 3. Direction & Classification
        direction = TransactionDirection.OUTGOING
        classification = TransactionClassification.TRANSFER
        category = "General"

        if any(w in lower for w in ["lent", "lend", "loan", "udhar", "gave to"]):
            direction = TransactionDirection.OUTGOING
            classification = TransactionClassification.LOAN
            category = "Personal Loan"
        elif any(w in lower for w in ["borrow", "borrowed", "took from"]):
            direction = TransactionDirection.INCOMING
            classification = TransactionClassification.BORROW
            category = "Personal Loan"
        elif any(w in lower for w in ["repaid", "repayment", "returned", "settled", "paid back"]):
            classification = TransactionClassification.REPAYMENT
            category = "Debt Settlement"
            if any(w in lower for w in ["received", "got", "returned to me", "paid me"]):
                direction = TransactionDirection.INCOMING
            else:
                direction = TransactionDirection.OUTGOING
        elif any(w in lower for w in ["dinner", "lunch", "food", "split", "bill", "pizza", "swiggy", "zomato"]):
            direction = TransactionDirection.OUTGOING
            classification = TransactionClassification.SHARED_EXPENSE
            category = "Food & Dining"
        elif any(w in lower for w in ["trip", "uber", "ola", "cab", "hotel", "petrol"]):
            direction = TransactionDirection.OUTGOING
            classification = TransactionClassification.SHARED_EXPENSE
            category = "Travel"
        elif any(w in lower for w in ["paid", "sent", "transferred"]):
            direction = TransactionDirection.OUTGOING
        elif any(w in lower for w in ["received", "got", "credited"]):
            direction = TransactionDirection.INCOMING

        # 4. Payment Method
        method = PaymentMethod.OTHER
        if "phonepe" in lower:
            method = PaymentMethod.PHONEPE
        elif "gpay" in lower or "google pay" in lower:
            method = PaymentMethod.GPAY
        elif "paytm" in lower:
            method = PaymentMethod.PAYTM
        elif "bhim" in lower:
            method = PaymentMethod.BHIM
        elif "cash" in lower:
            method = PaymentMethod.CASH
        elif "bank" in lower or "neft" in lower or "rtgs" in lower:
            method = PaymentMethod.BANK_TRANSFER

        confidence = 0.95 if (matched_contact and amount) else 0.70

        return VoiceParseResponse(
            raw_transcript=raw_transcript,
            contact_name=matched_contact.name if matched_contact else None,
            contact_id=matched_contact.id if matched_contact else None,
            amount=amount,
            currency="INR",
            direction=direction,
            classification=classification,
            payment_method=method,
            category=category,
            confidence=confidence,
            notes=f"Voice parsed: \"{text}\""
        )

    @classmethod
    def search_transactions_nl(
        cls,
        query: str,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse],
        limit: int = 20
    ) -> NLSearchResponse:
        """Search transactions semantically and with multi-parameter filter matching."""
        q = query.strip().lower()
        matched: List[TransactionResponse] = []
        name_to_id = {c.name.lower(): c.id for c in contacts}

        # Check for target contact in query
        target_contact_id = None
        for name, cid in name_to_id.items():
            if name in q:
                target_contact_id = cid
                break

        # Check for amount filter in query: e.g. "> 500", "over 1000", "under 200"
        min_amount = None
        max_amount = None
        greater_match = re.search(r'(?:above|over|greater than|>)\s*(\d+)', q)
        if greater_match:
            min_amount = float(greater_match.group(1))
        less_match = re.search(r'(?:below|under|less than|<)\s*(\d+)', q)
        if less_match:
            max_amount = float(less_match.group(1))

        for txn in transactions:
            # 1. Contact filter
            if target_contact_id and txn.contact_id != target_contact_id:
                continue

            # 2. Amount filter
            if min_amount is not None and txn.amount < min_amount:
                continue
            if max_amount is not None and txn.amount > max_amount:
                continue

            # 3. Keyword match across description, category, notes, method, classification
            keywords = q.split()
            # If target contact was matched, remove contact name words from query keywords
            non_contact_words = [
                w for w in keywords 
                if len(w) > 2 and not w.isdigit() and w not in ["the", "and", "for", "with", "over", "under", "than", "more", "less", "paid", "sent", "above", "below"]
            ]
            
            if non_contact_words:
                text_corpus = f"{txn.description or ''} {txn.category or ''} {txn.notes or ''} {txn.classification.value} {txn.payment_method.value} {txn.currency}".lower()
                if not any(w in text_corpus for w in non_contact_words):
                    if target_contact_id is None:
                        continue

            matched.append(txn)

        matched.sort(key=lambda x: x.transaction_date, reverse=True)
        limited_matches = matched[:limit]
        total_sum = sum(t.amount for t in limited_matches)

        explanation = f"Found {len(matched)} matching transaction(s) totaling ₹{total_sum:,.2f} for query: \"{query}\"."

        return NLSearchResponse(
            query=query,
            total_matches=len(matched),
            total_amount=round(total_sum, 2),
            currency="INR",
            transactions=limited_matches,
            explanation=explanation
        )

    @classmethod
    def detect_anomalies(
        cls,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse]
    ) -> AnomalyReportResponse:
        """Scan transactions for rapid repeats, high outlier amounts, and overdue debts."""
        anomalies: List[AnomalyItem] = []
        contact_map = {c.id: c.name for c in contacts}
        sorted_txns = sorted(transactions, key=lambda x: x.transaction_date)

        # 1. Rapid repeat check (same amount, same contact within 2 hours)
        for i in range(len(sorted_txns) - 1):
            curr = sorted_txns[i]
            nxt = sorted_txns[i + 1]
            if curr.contact_id == nxt.contact_id and curr.amount == nxt.amount and curr.direction == nxt.direction:
                diff = abs((nxt.transaction_date - curr.transaction_date).total_seconds())
                if diff < 7200:  # 2 hours
                    anomalies.append(AnomalyItem(
                        transaction_id=nxt.id,
                        contact_name=contact_map.get(nxt.contact_id, "Unknown"),
                        amount=nxt.amount,
                        currency=nxt.currency,
                        date=nxt.transaction_date,
                        anomaly_type="rapid_repeat",
                        severity="medium",
                        description=f"Potential accidental double-entry: 2 transactions of ₹{nxt.amount:,.2f} within 2 hours."
                    ))

        # 2. Unusually large outlier amounts (> ₹20,000 or > 3x average)
        if transactions:
            avg_amt = sum(t.amount for t in transactions) / len(transactions)
            for t in transactions:
                if t.amount > max(20000.0, avg_amt * 3.5):
                    anomalies.append(AnomalyItem(
                        transaction_id=t.id,
                        contact_name=contact_map.get(t.contact_id, "Unknown"),
                        amount=t.amount,
                        currency=t.currency,
                        date=t.transaction_date,
                        anomaly_type="unusually_large",
                        severity="high",
                        description=f"Unusually large transaction of ₹{t.amount:,.2f} (significantly above your average of ₹{avg_amt:,.2f})."
                    ))

        # 3. Overdue unrepaid loans
        now = datetime.now(timezone.utc)
        for t in transactions:
            if t.classification == TransactionClassification.LOAN and t.due_date:
                t_due = t.due_date.replace(tzinfo=timezone.utc) if t.due_date.tzinfo is None else t.due_date
                if t_due < now and t.status == TransactionStatus.CONFIRMED:
                    anomalies.append(AnomalyItem(
                        transaction_id=t.id,
                        contact_name=contact_map.get(t.contact_id, "Unknown"),
                        amount=t.amount,
                        currency=t.currency,
                        date=t.transaction_date,
                        anomaly_type="unrepaid_overdue",
                        severity="high",
                        description=f"Loan of ₹{t.amount:,.2f} was due on {t.due_date.strftime('%d %b %Y')} and remains pending."
                    ))

        return AnomalyReportResponse(
            anomalies=anomalies,
            total_anomalies=len(anomalies),
            scanned_count=len(transactions)
        )

    @classmethod
    def generate_monthly_summary(
        cls,
        month: int,
        year: int,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse]
    ) -> AIMonthlySummaryResponse:
        """Generate structured financial intelligence summary for a designated month."""
        month_names = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
        month_label = month_names[month - 1]

        m_txns = [
            t for t in transactions 
            if t.transaction_date.month == month and t.transaction_date.year == year and t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
        ]

        total_lent = sum(t.amount for t in m_txns if t.classification == TransactionClassification.LOAN and t.direction == TransactionDirection.OUTGOING)
        total_borrowed = sum(t.amount for t in m_txns if t.classification == TransactionClassification.BORROW and t.direction == TransactionDirection.INCOMING)
        total_recovered = sum(t.amount for t in m_txns if t.classification == TransactionClassification.REPAYMENT and t.direction == TransactionDirection.INCOMING)
        total_settled_out = sum(t.amount for t in m_txns if t.classification == TransactionClassification.REPAYMENT and t.direction == TransactionDirection.OUTGOING)

        net_savings_impact = round(total_recovered - total_lent, 2)

        insights: List[str] = []
        if total_recovered > total_lent:
            insights.append(f"Net positive cash flow! You recovered ₹{total_recovered:,.2f} while lending ₹{total_lent:,.2f}.")
        elif total_lent > 0:
            insights.append(f"Active lending month: You extended ₹{total_lent:,.2f} in new loans across friends.")

        if total_borrowed > 0:
            insights.append(f"You borrowed ₹{total_borrowed:,.2f} this month. Keep track of repayment due dates.")

        discipline_score = "Excellent" if total_recovered >= total_lent else "Disciplined" if total_lent < 5000 else "Needs Follow-up"

        recommendations = [
            "Send polite WhatsApp reminders to friends with balances older than 30 days.",
            "Record exact due dates when lending to maintain high settlement rates.",
            "Reconcile pending statement imports at the end of every week."
        ]

        return AIMonthlySummaryResponse(
            month_name=month_label,
            year=year,
            currency="INR",
            total_lent=round(total_lent, 2),
            total_borrowed=round(total_borrowed, 2),
            total_recovered=round(total_recovered, 2),
            total_settled_out=round(total_settled_out, 2),
            net_savings_impact=net_savings_impact,
            key_insights=insights,
            discipline_score=discipline_score,
            recommendations=recommendations
        )

    @classmethod
    def _build_context_prompt(
        cls,
        kpis: Any,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse]
    ) -> str:
        lines = [
            f"Total Sent: ₹{kpis.total_sent:,.2f}",
            f"Total Received: ₹{kpis.total_received:,.2f}",
            f"Total Receivable (others owe user): ₹{kpis.total_receivable:,.2f}",
            f"Total Payable (user owes others): ₹{kpis.total_payable:,.2f}",
            f"Total Outstanding: ₹{kpis.total_outstanding:,.2f}",
            f"People Tracked: {kpis.people_tracked}",
            "Contacts and Balances:"
        ]
        for c in contacts:
            lines.append(
                f"- {c.name}: Sent ₹{c.total_sent:,.2f}, Received ₹{c.total_received:,.2f}, "
                f"Net: ₹{c.net_balance:,.2f} ({'Owed to user' if c.net_balance > 0 else 'Owed by user' if c.net_balance < 0 else 'Settled'})"
            )
        lines.append("Recent Transactions:")
        for t in transactions[:15]:
            lines.append(
                f"- {t.transaction_date.strftime('%Y-%m-%d')}: {t.direction.value} ₹{t.amount:,.2f} "
                f"[{t.classification.value}] via {t.payment_method.value} - {t.description or 'No desc'}"
            )
        return "\n".join(lines)

    @classmethod
    def _rule_based_query_resolver(
        cls,
        q_lower: str,
        original_query: str,
        kpis: Any,
        contacts: List[ContactResponse],
        transactions: List[TransactionResponse],
        name_map: Dict[str, ContactResponse],
        proposed_action: Optional[Dict[str, Any]] = None,
        budgets: Optional[List[Any]] = None,
        emis: Optional[List[Any]] = None,
    ) -> AIQueryResponse:
        """Deterministic resolver for common financial queries and draft actions."""
        budgets = budgets or []
        emis = emis or []

        if proposed_action and any(w in q_lower for w in ["create", "set", "add", "make", "draft", "schedule", "remind", "track"]):
            return AIQueryResponse(
                query=original_query,
                answer=f"I've prepared a draft action: {proposed_action['label']}. Review it below and tap Create Draft Now to apply it to your ledger.",
                date_range="Action Draft",
                confidence=0.95,
                is_estimated=False,
                proposed_action=proposed_action,
            )

        # Monthly spending & expense breakdown
        if any(w in q_lower for w in ["spend this month", "spent this month", "monthly spend", "how much did i spend", "my expenses"]):
            now = datetime.now(timezone.utc)
            monthly_out = [
                t for t in transactions
                if t.direction == TransactionDirection.OUTGOING
                and t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
                and t.transaction_date.year == now.year
                and t.transaction_date.month == now.month
            ]
            total_m = sum(t.amount for t in monthly_out)
            cat_totals: Dict[str, float] = {}
            for t in monthly_out:
                c_name = t.category or "General"
                cat_totals[c_name] = cat_totals.get(c_name, 0.0) + t.amount
            top_cats = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)[:3]
            breakdown = ", ".join(f"{k}: ₹{v:,.0f}" for k, v in top_cats)
            ans = f"You have recorded ₹{total_m:,.2f} in outgoing transactions across {len(monthly_out)} entries this month."
            if breakdown:
                ans += f" Top categories: {breakdown}."
            return AIQueryResponse(
                query=original_query,
                answer=ans,
                date_range=now.strftime("%B %Y"),
                confidence=0.96,
                is_estimated=False,
                proposed_action=proposed_action,
            )

        # Budgets & EMI status summary
        if "budget" in q_lower:
            if not budgets:
                return AIQueryResponse(
                    query=original_query,
                    answer="You haven't configured monthly budgets yet. Say e.g. 'Create food budget 5000' and I'll prepare a draft for you.",
                    confidence=0.95,
                    is_estimated=False,
                    proposed_action=proposed_action,
                )
            lines = [f"- {b.category}: ₹{b.spent_amount:,.0f} / ₹{b.monthly_limit:,.0f} ({b.progress_percentage:.0f}%)" for b in budgets[:6]]
            return AIQueryResponse(
                query=original_query,
                answer="Your current monthly budgets:\n" + "\n".join(lines),
                confidence=0.96,
                is_estimated=False,
                proposed_action=proposed_action,
            )

        if "emi" in q_lower or "debt" in q_lower or "loan balance" in q_lower:
            active_emis = [e for e in emis if e.status == "active"]
            total_emi = sum(e.emi_amount for e in active_emis if e.direction == "payable")
            ans = (
                f"Outstanding friend payables: ₹{kpis.total_payable:,.2f}. "
                f"Active payable EMIs: {len(active_emis)} totaling ₹{total_emi:,.2f}/month."
            )
            return AIQueryResponse(
                query=original_query,
                answer=ans,
                confidence=0.95,
                is_estimated=False,
                proposed_action=proposed_action,
            )

        # 1. "Who owes me the most?" or "Who owes me?"
        if "who owes me the most" in q_lower or "highest pending" in q_lower:
            debtors = [c for c in contacts if c.amount_owed_to_user > 0]
            if not debtors:
                return AIQueryResponse(
                    query=original_query,
                    answer="None of your friends currently owe you any money. All personal khata records are settled!",
                    confidence=1.0,
                    is_estimated=False
                )
            debtors.sort(key=lambda c: c.amount_owed_to_user, reverse=True)
            top = debtors[0]
            ans = f"{top.name} owes you the most with an outstanding balance of ₹{top.amount_owed_to_user:,.2f}."
            if len(debtors) > 1:
                ans += f" In total, {len(debtors)} friends currently owe you ₹{kpis.total_receivable:,.2f}."
            return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)

        # 2. "Who do I owe?" or "Amount I owe others"
        if "who do i owe" in q_lower or "how much do i owe" in q_lower:
            creditors = [c for c in contacts if c.amount_owed_by_user > 0]
            if not creditors:
                return AIQueryResponse(
                    query=original_query,
                    answer="You currently do not owe any money to any friends. Your payables are ₹0.00.",
                    confidence=1.0,
                    is_estimated=False
                )
            lines = [f"{c.name}: ₹{c.amount_owed_by_user:,.2f}" for c in creditors]
            ans = f"You owe a total of ₹{kpis.total_payable:,.2f} to {len(creditors)} person(s):\n" + "\n".join(lines)
            return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)

        # 3. "Which friends have pending balances?"
        if "pending balances" in q_lower or "unsettled" in q_lower or "pending friends" in q_lower:
            pending = [c for c in contacts if c.status == "pending"]
            if not pending:
                return AIQueryResponse(
                    query=original_query,
                    answer="All your friends are currently settled! There are no pending balances.",
                    confidence=1.0,
                    is_estimated=False
                )
            items = []
            for p in pending:
                if p.net_balance > 0:
                    items.append(f"{p.name}: owes you ₹{p.net_balance:,.2f}")
                else:
                    items.append(f"{p.name}: you owe ₹{abs(p.net_balance):,.2f}")
            ans = f"You have {len(pending)} friend(s) with pending balances:\n" + "\n".join(items)
            return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)

        # 4. Check query about a specific friend
        for name, c in name_map.items():
            if name in q_lower or c.name.lower() in q_lower:
                summary = LedgerCalculationEngine.calculate_contact_ledger(c, transactions)
                if "send" in q_lower or "sent" in q_lower or "paid" in q_lower:
                    ans = (
                        f"You have sent a total of ₹{summary.total_sent:,.2f} to {c.name}. "
                        f"They have returned ₹{summary.repayments_received:,.2f}. "
                    )
                    if summary.outstanding_receivable > 0:
                        ans += f"Their current remaining balance owed to you is ₹{summary.outstanding_receivable:,.2f}."
                    elif summary.outstanding_payable > 0:
                        ans += f"You currently owe {c.name} ₹{summary.outstanding_payable:,.2f}."
                    else:
                        ans += "Your ledger with this contact is completely settled."
                    return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)
                elif "receive" in q_lower or "received" in q_lower or "returned" in q_lower:
                    ans = f"You have received a total of ₹{summary.total_received:,.2f} from {c.name}."
                    return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)
                else:
                    ans = (
                        f"Ledger for {c.name}:\n"
                        f"- Total Sent: ₹{summary.total_sent:,.2f}\n"
                        f"- Total Received: ₹{summary.total_received:,.2f}\n"
                        f"- Net Position: {'Owes you' if summary.net_balance > 0 else 'You owe' if summary.net_balance < 0 else 'Settled'} ₹{abs(summary.net_balance):,.2f}"
                    )
                    return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)

        # 5. "How much did I lend?"
        if "lend" in q_lower or "lent" in q_lower or "loans given" in q_lower:
            total_lent = sum(
                t.amount for t in transactions 
                if t.classification == TransactionClassification.LOAN and t.status in [TransactionStatus.CONFIRMED, TransactionStatus.RESOLVED]
            )
            ans = f"You have lent a total of ₹{total_lent:,.2f} across all contacts. Your current outstanding receivable is ₹{kpis.total_receivable:,.2f}."
            return AIQueryResponse(query=original_query, answer=ans, confidence=0.95, is_estimated=False)

        overview = (
            f"Here is your overall HisabPay financial summary:\n"
            f"- Total Money Sent: ₹{kpis.total_sent:,.2f}\n"
            f"- Total Money Received: ₹{kpis.total_received:,.2f}\n"
            f"- Total Owed to You: ₹{kpis.total_receivable:,.2f}\n"
            f"- Total You Owe Others: ₹{kpis.total_payable:,.2f}\n"
            f"- Contacts Tracked: {kpis.people_tracked}"
        )
        return AIQueryResponse(
            query=original_query,
            answer=overview,
            date_range="All-time to date",
            confidence=0.90,
            is_estimated=False,
            proposed_action=proposed_action,
        )
