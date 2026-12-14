from enum import Enum
from typing import List, Optional, Dict, Any, Literal
from datetime import datetime
from pydantic import BaseModel, Field
from app.models.schemas import TransactionClassification, PaymentMethod


class NotificationClassificationEnum(str, Enum):
    FINANCIAL_TRANSACTION = "FINANCIAL_TRANSACTION"
    PAYMENT_RECEIVED = "PAYMENT_RECEIVED"
    PAYMENT_SENT = "PAYMENT_SENT"
    BANK_DEBIT = "BANK_DEBIT"
    BANK_CREDIT = "BANK_CREDIT"
    UPI_TRANSACTION = "UPI_TRANSACTION"
    REFUND = "REFUND"
    CASH_WITHDRAWAL = "CASH_WITHDRAWAL"
    FAILED_TRANSACTION = "FAILED_TRANSACTION"
    PENDING_TRANSACTION = "PENDING_TRANSACTION"
    OTP_SECURITY = "OTP_SECURITY"
    PROMOTIONAL = "PROMOTIONAL"
    NON_FINANCIAL = "NON_FINANCIAL"
    UNKNOWN = "UNKNOWN"


class DetectedTxnDirection(str, Enum):
    CREDIT = "CREDIT"
    DEBIT = "DEBIT"
    UNKNOWN = "UNKNOWN"


class DetectedTxnStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    PENDING = "PENDING"
    UNKNOWN = "UNKNOWN"


class DetectionProcessingStatus(str, Enum):
    RECEIVED = "RECEIVED"
    EXTRACTED = "EXTRACTED"
    VALIDATED = "VALIDATED"
    QUEUED = "QUEUED"
    SYNCED = "SYNCED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    DUPLICATE_LINKED = "DUPLICATE_LINKED"


class DetectionEventSubmit(BaseModel):
    event_id: str = Field(..., min_length=4, max_length=128)
    package_name: str = Field(..., min_length=2, max_length=160)
    source_application: Optional[str] = Field(None, max_length=100)
    is_messaging_app: bool = False
    classification: Optional[str] = None
    amount_paise: Optional[int] = Field(None, ge=0)
    currency: str = Field(default="INR", max_length=8)
    transaction_type: Optional[str] = None
    merchant: Optional[str] = Field(None, max_length=120)
    sender: Optional[str] = Field(None, max_length=120)
    receiver: Optional[str] = Field(None, max_length=120)
    payment_method: Optional[str] = Field(None, max_length=40)
    transaction_reference: Optional[str] = Field(None, max_length=64)
    account_identifier: Optional[str] = Field(None, max_length=64)
    transaction_date: Optional[str] = None
    date_source: Optional[str] = None
    transaction_status: Optional[str] = None
    original_notification_time_ms: Optional[int] = None
    confidence_score: Optional[int] = Field(None, ge=0, le=100)
    parser_used: Optional[str] = Field(None, max_length=64)
    fingerprint_hash: Optional[str] = Field(None, max_length=128)
    needs_review: Optional[bool] = None
    validation_reasons: List[str] = Field(default_factory=list)
    raw_title: Optional[str] = Field(None, max_length=300)
    raw_text: Optional[str] = Field(None, max_length=2000)
    notification_id: Optional[int] = None
    notification_tag: Optional[str] = Field(None, max_length=120)
    notification_category: Optional[str] = Field(None, max_length=64)
    listener_connected: Optional[bool] = None


class DetectionEventRecord(BaseModel):
    event_id: str
    user_id: str
    package_name: str
    source_application: str
    is_messaging_app: bool = False
    classification: NotificationClassificationEnum
    processing_status: DetectionProcessingStatus
    amount_paise: int = 0
    amount_display: float = 0.0
    currency: str = "INR"
    transaction_type: DetectedTxnDirection = DetectedTxnDirection.UNKNOWN
    merchant: Optional[str] = None
    sender: Optional[str] = None
    receiver: Optional[str] = None
    payment_method: str = "UPI"
    transaction_reference: Optional[str] = None
    account_identifier: Optional[str] = None
    transaction_date: str
    date_source: str = "NOTIFICATION_TIMESTAMP"
    transaction_status: DetectedTxnStatus = DetectedTxnStatus.UNKNOWN
    original_notification_time_ms: int
    confidence_score: int = 0
    confidence_band: str = "LOW"
    parser_used: str = "generic"
    fingerprint_hash: str
    validation_reasons: List[str] = Field(default_factory=list)
    transaction_id: Optional[str] = None
    matched_contact_id: Optional[str] = None
    matched_contact_name: Optional[str] = None
    duplicate_of_event_id: Optional[str] = None
    duplicate_reason: Optional[str] = None
    error_message: Optional[str] = None
    raw_title_preview: Optional[str] = None
    raw_text_redacted: Optional[str] = None
    created_at: datetime
    updated_at: datetime


class DetectionEventsPageResponse(BaseModel):
    items: List[DetectionEventRecord]
    total: int
    page: int
    page_size: int
    has_more: bool


class DetectionSettingsModel(BaseModel):
    enabled: bool = True
    auto_save_high_confidence: bool = True
    high_confidence_threshold: int = Field(default=90, ge=75, le=100)
    medium_confidence_threshold: int = Field(default=70, ge=50, le=89)
    allow_generic_bank_fallback: bool = True
    store_redacted_preview: bool = False
    enabled_packages: Dict[str, bool] = Field(
        default_factory=lambda: {
            "com.google.android.apps.nbu.paisa.user": True,
            "com.phonepe.app": True,
            "net.one97.paytm": True,
            "in.org.npci.upiapp": True,
            "com.google.android.apps.messaging": True,
        }
    )
    listener_connected: Optional[bool] = None
    permission_granted: Optional[bool] = None
    updated_at: Optional[datetime] = None


class DetectionSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    auto_save_high_confidence: Optional[bool] = None
    high_confidence_threshold: Optional[int] = Field(None, ge=75, le=100)
    medium_confidence_threshold: Optional[int] = Field(None, ge=50, le=89)
    allow_generic_bank_fallback: Optional[bool] = None
    store_redacted_preview: Optional[bool] = None
    enabled_packages: Optional[Dict[str, bool]] = None
    listener_connected: Optional[bool] = None
    permission_granted: Optional[bool] = None


class DetectionStatusResponse(BaseModel):
    enabled: bool
    listener_status: str
    permission_granted: Optional[bool] = None
    total_detected: int
    synced_count: int
    pending_review_count: int
    rejected_count: int
    failed_count: int
    duplicate_linked_count: int
    transactions_created: int
    last_sync_at: Optional[datetime] = None
    settings: DetectionSettingsModel


class DetectionReviewRequest(BaseModel):
    action: Literal["confirm", "edit", "reject", "link"]
    contact_id: Optional[str] = None
    amount_paise: Optional[int] = Field(None, gt=0)
    transaction_type: Optional[Literal["CREDIT", "DEBIT"]] = None
    classification: Optional[TransactionClassification] = None
    merchant: Optional[str] = Field(None, max_length=120)
    payment_method: Optional[PaymentMethod] = None
    category: Optional[str] = Field(None, max_length=64)
    description: Optional[str] = Field(None, max_length=255)
    link_transaction_id: Optional[str] = None
    notes: Optional[str] = Field(None, max_length=500)
