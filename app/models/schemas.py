from enum import Enum
from typing import List, Optional, Dict, Any
from datetime import datetime
from pydantic import BaseModel, Field, EmailStr, field_validator

# --- Enums ---

class TransactionDirection(str, Enum):
    INCOMING = "incoming"  # Money received into user's account
    OUTGOING = "outgoing"  # Money sent from user's account

class TransactionClassification(str, Enum):
    LOAN = "loan"                       # Money given to a friend expecting repayment (creates receivable)
    BORROW = "borrow"                   # Money borrowed from a friend (creates payable)
    REPAYMENT = "repayment"             # Repayment of past debt (reduces receivable or payable)
    GIFT = "gift"                       # Non-refundable gift (does NOT affect debt ledger)
    SHARED_EXPENSE = "shared_expense"   # Part of a split bill
    SETTLEMENT = "settlement"           # Bilateral or group settlement
    TRANSFER = "transfer"               # Routine transfer, non-debt
    GROUP_EXPENSE = "group_expense"     # Expense incurred as part of a group/trip

class PaymentMethod(str, Enum):
    GPAY = "Google Pay"
    PHONEPE = "PhonePe"
    PAYTM = "Paytm"
    BHIM = "BHIM"
    BANK_TRANSFER = "Bank Transfer"
    CASH = "Cash"
    OTHER = "Other"

class TransactionSource(str, Enum):
    MANUAL = "manual"
    NOTIFICATION = "notification"
    STATEMENT_IMPORT = "statement_import"
    VOICE = "voice"
    SYSTEM = "system"

class TransactionStatus(str, Enum):
    CONFIRMED = "confirmed"
    PENDING_REVIEW = "pending_review"
    DISPUTED = "disputed"
    RESOLVED = "resolved"
    REVERSED = "reversed"
    DUPLICATE = "duplicate"
    REJECTED = "rejected"

class SupportedCurrency(str, Enum):
    INR = "INR"
    USD = "USD"
    EUR = "EUR"
    GBP = "GBP"
    AED = "AED"
    CAD = "CAD"
    AUD = "AUD"
    SGD = "SGD"

# --- User & Auth ---

class UserCreate(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr
    phone: Optional[str] = Field(None, max_length=20)
    password: str = Field(..., min_length=6, max_length=128)

class UserLogin(BaseModel):
    email: EmailStr
    password: str

class UserResponse(BaseModel):
    uid: str
    email: str
    name: str
    phone: Optional[str] = None
    created_at: datetime

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserResponse

# --- Contacts / Friends & Trust Metrics ---

class TrustMetrics(BaseModel):
    total_loans_given_count: int = 0
    total_loans_settled_count: int = 0
    partial_repayments_count: int = 0
    on_time_settlement_rate: float = 100.0  # Percentage (0-100)
    disputes_count: int = 0
    is_private_indicator: bool = True
    notice: str = "Private personal repayment history. Never shared publicly or used as a credit rating."

class ContactBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    phone: Optional[str] = Field(None, max_length=25)
    email: Optional[EmailStr] = None
    upi_id: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)
    avatar_url: Optional[str] = None
    aliases: List[str] = Field(default_factory=list)
    preferred_currency: str = "INR"

class ContactCreate(ContactBase):
    pass

class ContactUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    phone: Optional[str] = Field(None, max_length=25)
    email: Optional[EmailStr] = None
    upi_id: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)
    avatar_url: Optional[str] = None
    aliases: Optional[List[str]] = None
    preferred_currency: Optional[str] = None

class ContactResponse(ContactBase):
    id: str
    user_id: str
    created_at: datetime
    updated_at: datetime
    total_sent: float = 0.0
    total_received: float = 0.0
    total_returned: float = 0.0
    amount_owed_to_user: float = 0.0   # Friend owes user (Receivable)
    amount_owed_by_user: float = 0.0   # User owes friend (Payable)
    net_balance: float = 0.0          # Positive: friend owes user, Negative: user owes friend
    status: str = "settled"            # "pending", "settled"
    trust_metrics: Optional[TrustMetrics] = None

# --- Transactions ---

class TransactionBase(BaseModel):
    contact_id: str
    amount: float = Field(..., gt=0, description="Amount must be strictly positive")
    currency: str = "INR"
    direction: TransactionDirection
    classification: TransactionClassification = TransactionClassification.TRANSFER
    payment_method: PaymentMethod = PaymentMethod.OTHER
    reference_id: Optional[str] = None
    transaction_date: datetime
    description: Optional[str] = Field(None, max_length=255)
    notes: Optional[str] = Field(None, max_length=500)
    source: TransactionSource = TransactionSource.MANUAL
    source_event_id: Optional[str] = None  # Idempotency key for notification-created transactions
    confidence: float = Field(1.0, ge=0.0, le=1.0)
    status: TransactionStatus = TransactionStatus.CONFIRMED
    repayment_for_id: Optional[str] = None  # Link to previous loan/borrow transaction
    parent_loan_id: Optional[str] = None   # Explicit link to loan being repaid
    category: Optional[str] = "General"
    due_date: Optional[datetime] = None
    is_disputed: bool = False
    dispute_reason: Optional[str] = None
    dispute_resolved_at: Optional[datetime] = None
    confidence_score: float = 1.0
    confidence_reasons: List[str] = Field(default_factory=list)
    is_offline_draft: bool = False
    voice_raw_text: Optional[str] = None
    amount_paise: Optional[int] = None
    merchant: Optional[str] = None
    sender: Optional[str] = None
    receiver: Optional[str] = None
    transaction_reference: Optional[str] = None
    account_identifier: Optional[str] = None
    fingerprint_hash: Optional[str] = None
    source_event_ids: List[str] = Field(default_factory=list)

class TransactionCreate(TransactionBase):
    pass

class TransactionUpdate(BaseModel):
    contact_id: Optional[str] = None
    amount: Optional[float] = Field(None, gt=0)
    currency: Optional[str] = None
    direction: Optional[TransactionDirection] = None
    classification: Optional[TransactionClassification] = None
    payment_method: Optional[PaymentMethod] = None
    reference_id: Optional[str] = None
    transaction_date: Optional[datetime] = None
    description: Optional[str] = None
    notes: Optional[str] = None
    status: Optional[TransactionStatus] = None
    repayment_for_id: Optional[str] = None
    parent_loan_id: Optional[str] = None
    category: Optional[str] = None
    due_date: Optional[datetime] = None
    is_disputed: Optional[bool] = None
    dispute_reason: Optional[str] = None

class TransactionResponse(TransactionBase):
    id: str
    user_id: str
    contact_name: Optional[str] = None
    created_at: datetime
    updated_at: datetime

# --- Ledger, Timeline & Summaries ---

class TimelineItem(BaseModel):
    id: str
    date: datetime
    event_type: str  # "loan_given", "loan_borrowed", "repayment", "shared_expense", "settlement", "dispute", "transfer"
    amount: float
    currency: str
    direction: TransactionDirection
    classification: TransactionClassification
    title: str
    description: Optional[str] = None
    running_balance_after: float
    status: TransactionStatus
    parent_loan_id: Optional[str] = None

class FriendLedgerSummary(BaseModel):
    contact: ContactResponse
    total_sent: float
    total_received: float
    total_loans_given: float
    repayments_received: float
    total_loans_borrowed: float
    repayments_made: float
    outstanding_receivable: float  # Amount friend owes user
    outstanding_payable: float     # Amount user owes friend
    net_balance: float             # receivable - payable
    transaction_count: int
    transactions: List[TransactionResponse]
    timeline: List[TimelineItem] = Field(default_factory=list)
    balances_by_currency: Dict[str, Dict[str, float]] = Field(default_factory=dict)

class DashboardKPISummary(BaseModel):
    total_sent: float
    total_received: float
    total_outstanding: float
    total_receivable: float        # Owed to user
    total_payable: float           # Owed by user
    people_tracked: int
    monthly_transaction_count: int
    recent_transactions: List[TransactionResponse]
    friends_with_pending: List[ContactResponse]
    pending_reviews_count: int = 0
    disputed_count: int = 0
    primary_currency: str = "INR"
    currencies_active: List[str] = Field(default_factory=lambda: ["INR"])

# --- Statement Import ---

class NormalizedImportTransaction(BaseModel):
    raw_date: str
    parsed_date: datetime
    raw_description: str
    amount: float
    direction: TransactionDirection
    reference_id: Optional[str] = None
    payment_method: PaymentMethod = PaymentMethod.OTHER
    suggested_contact_name: Optional[str] = None
    matched_contact_id: Optional[str] = None
    extracted_upi_id: Optional[str] = None
    confidence: float = 0.5
    is_duplicate: bool = False
    duplicate_reason: Optional[str] = None
    category: Optional[str] = "General"

class DetectedStatementContact(BaseModel):
    name: str
    upi_id: Optional[str] = None
    matched_contact_id: Optional[str] = None
    is_new_contact: bool = True
    transaction_count: int = 1
    total_sent: float = 0.0
    total_received: float = 0.0
    total_amount: float = 0.0
    net_amount: float = 0.0

class ImportPreviewResponse(BaseModel):
    total_rows_parsed: int
    valid_transactions: int
    duplicates_detected: int
    total_incoming: float = 0.0
    total_outgoing: float = 0.0
    total_amount: float = 0.0
    detected_contacts: List[DetectedStatementContact] = Field(default_factory=list)
    items: List[NormalizedImportTransaction]

class ImportConfirmItem(BaseModel):
    contact_id: Optional[str] = None
    contact_name: Optional[str] = None
    upi_id: Optional[str] = None
    amount: float
    direction: TransactionDirection
    classification: TransactionClassification = TransactionClassification.TRANSFER
    payment_method: PaymentMethod
    reference_id: Optional[str] = None
    transaction_date: datetime
    description: Optional[str] = None
    category: Optional[str] = "General"
    currency: str = "INR"

class ImportConfirmRequest(BaseModel):
    transactions: List[ImportConfirmItem]

class ImportConfirmResponse(BaseModel):
    imported_count: int
    auto_created_contacts_count: int = 0
    auto_created_contacts: List[ContactResponse] = Field(default_factory=list)
    created_transactions: List[TransactionResponse]

# --- Repayment Detection ---

class RepaymentSuggestion(BaseModel):
    incoming_transaction_id: Optional[str] = None
    amount: float
    currency: str = "INR"
    contact_id: str
    contact_name: str
    previous_loan_id: str
    previous_loan_amount: float
    previous_loan_date: datetime
    outstanding_before: float
    possible_remaining_balance: float
    message: str

class RepaymentConfirmRequest(BaseModel):
    transaction_id: str
    repayment_for_id: str
    confirmed: bool

# --- Group Expenses & Trip Mode ---

class GroupMember(BaseModel):
    contact_id: str
    name: str

class GroupCreate(BaseModel):
    name: str
    description: Optional[str] = None
    member_ids: List[str]
    is_trip_mode: bool = False
    trip_start_date: Optional[datetime] = None
    trip_end_date: Optional[datetime] = None
    budget: Optional[float] = None
    currency: str = "INR"

class GroupExpenseCreate(BaseModel):
    title: str
    amount: float
    currency: str = "INR"
    paid_by_contact_id: str
    split_type: str = "equal"  # equal, custom, percentage
    shares: Optional[Dict[str, float]] = None  # contact_id -> amount or ratio
    date: Optional[datetime] = None
    category: Optional[str] = "Trip & Group"

class GroupSettlementItem(BaseModel):
    from_contact_id: str
    from_name: str
    to_contact_id: str
    to_name: str
    amount: float
    currency: str = "INR"

class GroupResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    member_ids: List[str]
    is_trip_mode: bool = False
    trip_start_date: Optional[datetime] = None
    trip_end_date: Optional[datetime] = None
    budget: Optional[float] = None
    currency: str = "INR"
    total_expense: float = 0.0
    settlements: List[GroupSettlementItem] = Field(default_factory=list)

# --- Reminders ---

class ReminderCreate(BaseModel):
    contact_id: str
    amount: float
    currency: str = "INR"
    due_date: Optional[datetime] = None
    notes: Optional[str] = None
    is_recurring: bool = False
    recurring_frequency: Optional[str] = None  # "weekly", "monthly"
    tone: str = "polite"  # "polite", "casual", "urgent"

class ReminderResponse(BaseModel):
    id: str
    contact_id: str
    contact_name: str
    amount: float
    currency: str = "INR"
    due_date: Optional[datetime] = None
    is_overdue: bool = False
    is_recurring: bool = False
    recurring_frequency: Optional[str] = None
    notes: Optional[str] = None
    tone: str = "polite"
    message: str
    whatsapp_url: str
    status: str = "pending"
    created_at: datetime

# --- AI Models: Conversational, Search, Voice, Anomalies, Summaries ---

class AIQueryRequest(BaseModel):
    query: str

class AIQueryResponse(BaseModel):
    query: str
    answer: str
    date_range: Optional[str] = None
    confidence: float
    is_estimated: bool = False
    supporting_data: Optional[Dict[str, Any]] = None
    proposed_action: Optional[Dict[str, Any]] = None

class VoiceParseRequest(BaseModel):
    raw_transcript: str

class VoiceParseResponse(BaseModel):
    raw_transcript: str
    contact_name: Optional[str] = None
    contact_id: Optional[str] = None
    amount: Optional[float] = None
    currency: str = "INR"
    direction: TransactionDirection
    classification: TransactionClassification
    payment_method: PaymentMethod
    category: str = "General"
    confidence: float
    notes: Optional[str] = None

class NLSearchRequest(BaseModel):
    query: str
    limit: int = 20

class NLSearchResponse(BaseModel):
    query: str
    total_matches: int
    total_amount: float
    currency: str = "INR"
    transactions: List[TransactionResponse]
    explanation: str

class AnomalyItem(BaseModel):
    transaction_id: str
    contact_name: str
    amount: float
    currency: str
    date: datetime
    anomaly_type: str  # "unusually_large", "rapid_repeat", "unrepaid_overdue", "duplicate_risk"
    severity: str      # "low", "medium", "high"
    description: str

class AnomalyReportResponse(BaseModel):
    anomalies: List[AnomalyItem]
    total_anomalies: int
    scanned_count: int

class AIMonthlySummaryResponse(BaseModel):
    month_name: str
    year: int
    currency: str = "INR"
    total_lent: float
    total_borrowed: float
    total_recovered: float
    total_settled_out: float
    net_savings_impact: float
    key_insights: List[str]
    discipline_score: str
    recommendations: List[str]

# --- Notification Parsing ---
class NotificationParseRequest(BaseModel):
    title: str
    body: str
    package_name: Optional[str] = None

class NotificationParseResponse(BaseModel):
    amount: float
    direction: TransactionDirection
    payment_method: PaymentMethod
    reference_id: Optional[str] = None
    sender_receiver: Optional[str] = None
    matched_contact_id: Optional[str] = None
    suggested_contact_name: Optional[str] = None
    confidence: float
    transaction_date: datetime
    raw_text: str
    category: str = "General"

# --- Screenshot OCR Parsing ---
class ScreenshotParseRequest(BaseModel):
    ocr_text: str
    image_base64: Optional[str] = None

class ScreenshotParseResponse(BaseModel):
    amount: float
    direction: TransactionDirection
    payment_method: PaymentMethod
    reference_id: Optional[str] = None
    sender_or_receiver: Optional[str] = None
    transaction_date: Optional[datetime] = None
    matched_contact_id: Optional[str] = None
    suggested_contact_name: Optional[str] = None
    confidence: float
    is_verified: bool = False
    payment_app: str = "Unknown"

# --- Receipt Scanning ---
class ReceiptItem(BaseModel):
    name: str
    qty: float = 1.0
    price: float

class ReceiptScanRequest(BaseModel):
    ocr_text: Optional[str] = None
    image_base64: Optional[str] = None

class ReceiptScanResponse(BaseModel):
    merchant_name: str
    total_amount: float
    tax_amount: float = 0.0
    date: Optional[datetime] = None
    category: str = "Food & Dining"
    items: List[ReceiptItem] = Field(default_factory=list)
    raw_text: str

# --- Who Owes Me Overview ---
class WhoOwesMeResponse(BaseModel):
    total_receivable: float
    total_payable: float
    net_receivable: float
    pending_settlements_count: int
    overdue_loans: List[Dict[str, Any]] = Field(default_factory=list)
    recently_settled: List[Dict[str, Any]] = Field(default_factory=list)
    top_debtors: List[Dict[str, Any]] = Field(default_factory=list)
    top_creditors: List[Dict[str, Any]] = Field(default_factory=list)
    timeframe: str = "all"

# --- Payment Calendar Tracker ---
class RepaymentCalendarItem(BaseModel):
    loan_id: str
    contact_id: str
    contact_name: str
    amount: float
    due_date: datetime
    is_overdue: bool
    days_left: int
    status: str = "pending"

class CalendarScheduleResponse(BaseModel):
    upcoming: List[RepaymentCalendarItem] = Field(default_factory=list)
    overdue: List[RepaymentCalendarItem] = Field(default_factory=list)
    total_overdue_amount: float = 0.0
    total_upcoming_amount: float = 0.0

# --- HisabPay Circles ---
class CircleMember(BaseModel):
    user_id: str
    name: str
    role: str = "member"
    joined_at: datetime

class CircleCreate(BaseModel):
    name: str
    description: Optional[str] = None
    member_ids: List[str] = Field(default_factory=list)

class CircleTransactionCreate(BaseModel):
    circle_id: str
    amount: float
    currency: str = "INR"
    description: str
    to_contact_id: Optional[str] = None
    category: str = "Shared Circle"

class CircleTransactionResponse(BaseModel):
    id: str
    circle_id: str
    from_user_id: str
    from_user_name: str
    to_user_id: Optional[str] = None
    to_user_name: Optional[str] = None
    amount: float
    currency: str
    description: str
    status: str = "pending"
    is_disputed: bool = False
    dispute_reason: Optional[str] = None
    created_at: datetime

class CircleResponse(BaseModel):
    id: str
    name: str
    description: Optional[str] = None
    creator_id: str
    member_ids: List[str]
    created_at: datetime
    transaction_count: int = 0
    total_volume: float = 0.0
    transactions: List[CircleTransactionResponse] = Field(default_factory=list)

# --- Multi-Account Sources ---
class DataSourceItem(BaseModel):
    id: str
    user_id: str
    name: str
    nickname: str
    source_type: str
    status: str = "connected"
    last_sync: datetime
    imported_txn_count: int = 0
    permission_granted: bool = True

class DataSourceCreate(BaseModel):
    name: str
    nickname: str
    source_type: str

# --- Personal Money Goals ---
class MoneyGoalCreate(BaseModel):
    title: str
    target_amount: float
    goal_type: str
    target_date: Optional[datetime] = None
    notes: Optional[str] = None

class MoneyGoalUpdate(BaseModel):
    title: Optional[str] = None
    current_amount: Optional[float] = None
    target_amount: Optional[float] = None
    target_date: Optional[datetime] = None
    is_completed: Optional[bool] = None
    notes: Optional[str] = None

class MoneyGoalResponse(BaseModel):
    id: str
    user_id: str
    title: str
    target_amount: float
    current_amount: float = 0.0
    progress_percentage: float = 0.0
    goal_type: str
    target_date: Optional[datetime] = None
    is_completed: bool = False
    notes: Optional[str] = None
    created_at: datetime


# --- Phase 5: Editable User Profile ---
class UserProfileUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None


class GoogleAuthRequest(BaseModel):
    email: str
    name: Optional[str] = None
    google_id: Optional[str] = None


class PhoneOtpRequest(BaseModel):
    phone: str


class PhoneOtpVerifyRequest(BaseModel):
    phone: str
    otp: str
    name: Optional[str] = None


# --- Phase 1: Monthly Budget Planner ---
class BudgetCreate(BaseModel):
    category: str
    monthly_limit: float
    month: Optional[int] = None
    year: Optional[int] = None
    currency: str = "INR"


class BudgetResponse(BaseModel):
    id: str
    user_id: str
    category: str
    monthly_limit: float
    spent_amount: float = 0.0
    remaining_amount: float = 0.0
    progress_percentage: float = 0.0
    is_over_budget: bool = False
    month: int
    year: int
    currency: str = "INR"
    created_at: datetime


# --- Phase 2: Subscription & Recurring Payment Tracker ---
class SubscriptionCreate(BaseModel):
    name: str
    amount: float
    billing_cycle: str = "monthly"  # "weekly", "monthly", "yearly"
    next_billing_date: Optional[datetime] = None
    category: str = "Subscriptions"
    payment_method: str = "Google Pay"
    auto_pay: bool = True
    notes: Optional[str] = None
    currency: str = "INR"


class SubscriptionResponse(BaseModel):
    id: str
    user_id: str
    name: str
    amount: float
    billing_cycle: str = "monthly"
    next_billing_date: datetime
    category: str = "Subscriptions"
    payment_method: str = "Google Pay"
    auto_pay: bool = True
    status: str = "active"  # "active", "paused", "cancelled"
    notes: Optional[str] = None
    currency: str = "INR"
    created_at: datetime


# --- Phase 1: Loan & EMI Manager ---
class EMICreate(BaseModel):
    title: str
    lender_or_person: str
    principal_amount: float
    emi_amount: float
    total_installments: int
    paid_installments: int = 0
    interest_rate: float = 0.0
    next_due_date: Optional[datetime] = None
    direction: str = "payable"  # "payable" (you pay EMI) or "receivable" (friend pays you EMI)
    currency: str = "INR"
    notes: Optional[str] = None


class EMIResponse(BaseModel):
    id: str
    user_id: str
    title: str
    lender_or_person: str
    principal_amount: float
    emi_amount: float
    total_installments: int
    paid_installments: int = 0
    remaining_amount: float = 0.0
    interest_rate: float = 0.0
    next_due_date: datetime
    direction: str = "payable"
    currency: str = "INR"
    status: str = "active"  # "active", "completed"
    notes: Optional[str] = None
    created_at: datetime


# --- Phase 3: AI Spending Predictions & Saving Suggestions ---
class CategoryPrediction(BaseModel):
    category: str
    current_month_spend: float
    predicted_next_month: float
    trend: str  # "up", "down", "stable"


class AIPredictionResponse(BaseModel):
    next_month_predicted_spend: float
    current_month_spend: float
    recurring_commitments_total: float
    confidence: float
    category_predictions: List[CategoryPrediction] = Field(default_factory=list)
    saving_suggestions: List[str] = Field(default_factory=list)


# --- Unified Transaction Engine: Reconciliation, Health, Timeline & Account Rails ---
class ReconciliationCandidate(BaseModel):
    candidate_id: str
    primary_transaction: TransactionResponse
    matched_transaction: TransactionResponse
    match_reason: str
    confidence: float


class ReconcileApplyRequest(BaseModel):
    primary_transaction_id: str
    duplicate_transaction_id: str
    action: str = Field(default="mark_duplicate")  # mark_duplicate, link_repayment


class ReconcileApplyResponse(BaseModel):
    status: str
    primary_transaction_id: str
    duplicate_transaction_id: str
    action: str
    message: str


class PaymentRailSummary(BaseModel):
    method: str
    label: str
    transaction_count: int
    total_inflow: float
    total_outflow: float
    net_flow: float


class SourcesSummaryResponse(BaseModel):
    sources: List[DataSourceItem] = Field(default_factory=list)
    rails: List[PaymentRailSummary] = Field(default_factory=list)
    total_tracked_inflow: float
    total_tracked_outflow: float
    note: str


class FinancialHealthComponent(BaseModel):
    key: str
    label: str
    score: int
    max_score: int
    metric_value: str
    status: str  # strong, moderate, attention


class FinancialHealthResponse(BaseModel):
    overall_score: int
    grade: str
    savings_rate_pct: float
    debt_to_outflow_ratio: float
    recurring_monthly_burden: float
    budget_adherence_pct: float
    goals_progress_pct: float
    net_worth_ledger: float
    components: List[FinancialHealthComponent] = Field(default_factory=list)
    recommendations: List[str] = Field(default_factory=list)


class DetectedSubscriptionItem(BaseModel):
    merchant: str
    average_amount: float
    frequency: str
    occurrences: int
    last_paid_date: Optional[str] = None
    next_due_estimate: Optional[str] = None
    category: str = "Subscriptions"
    already_tracked: bool = False
    sample_transaction_ids: List[str] = Field(default_factory=list)


class TimelineFeedItem(BaseModel):
    id: str
    item_type: str  # transaction, bill_due, emi_due, goal_milestone, budget_alert
    title: str
    subtitle: str
    amount: float
    currency: str = "INR"
    direction: Optional[str] = None
    timestamp: str
    badge: str
    status: str
    contact_id: Optional[str] = None
    source: Optional[str] = None
