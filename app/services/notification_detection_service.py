import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional, Tuple

from app.models.detection_schemas import (
    DetectedTxnDirection,
    DetectedTxnStatus,
    DetectionEventSubmit,
    DetectionSettingsModel,
    NotificationClassificationEnum,
)

# Server-side package metadata mirrors mobile catalog without trusting spoofed names
PACKAGE_DISPLAY_NAMES: Dict[str, str] = {
    "com.google.android.apps.nbu.paisa.user": "Google Pay",
    "com.phonepe.app": "PhonePe",
    "com.phonepe.app.business": "PhonePe Business",
    "net.one97.paytm": "Paytm",
    "com.paytm.business": "Paytm Business",
    "in.org.npci.upiapp": "BHIM UPI",
    "com.google.android.apps.messaging": "Google Messages",
    "com.dreamplug.androidapp": "CRED",
    "in.amazon.mShop.android.shopping": "Amazon Pay",
    "com.mobikwik_new": "MobiKwik",
    "com.naviapp": "Navi",
    "money.jupiter": "Jupiter",
    "com.myairtelapp": "Airtel Thanks",
}

TRAILING_BAL_REGEX = re.compile(
    r"(?i)(?:avl\.?\s*bal|available\s+bal(?:ance)?|clear\s+bal(?:ance)?|bal(?:ance)?\s*(?:is|:)|total\s+bal(?:ance)?)\s*[:\-]?\s*(?:₹|rs\.?|inr)?[\s\u00A0\u2009\u202F]*[0-9,]+(?:\.[0-9]{1,2})?.*$"
)
AMOUNT_PREFIX_REGEX = re.compile(r"(?i)(?:₹|rs\.?|inr)[\s\u00A0\u2009\u202F]*([0-9,]+(?:\.[0-9]{1,2})?)")
AMOUNT_SUFFIX_REGEX = re.compile(r"(?i)([0-9,]+(?:\.[0-9]{1,2})?)[\s\u00A0\u2009\u202F]*(?:inr|rs\.?)")

OTP_SECURITY_REGEX = re.compile(
    r"(?i)\b(otp|one[\s-]*time[\s-]*password|verification[\s-]*code|auth[\s-]*code|2fa|cvv|mpin|upi[\s-]*pin|do not share|never share|security[\s-]*alert|new[\s-]*login|signed[\s-]*in|login[\s-]*attempt|password[\s-]*reset)\b"
)
PROMO_REGEX = re.compile(
    r"(?i)\b(pre-?approved|apply[\s-]*now|win[\s-]*up[\s-]*to|scratch[\s-]*card|get[\s-]*up[\s-]*to|flat\s+\d+%|instant[\s-]*loan|loan[\s-]*offer|credit[\s-]*card[\s-]*offer|grab[\s-]*now|limited[\s-]*period|mega[\s-]*sale|upgrade[\s-]*now|invite[\s-]*friends|refer[\s-]*and[\s-]*earn|voucher|coupon[\s-]*code)\b"
)
CASHBACK_AD_REGEX = re.compile(r"(?i)\b(earn|win|unlock|claim|get)\b.*\b(cashback|reward|coins)\b")
REMINDER_REGEX = re.compile(
    r"(?i)\b(payment[\s-]*due|due[\s-]*date|due[\s-]*on|overdue|reminder|has[\s-]*requested|requested[\s-]*money|requesting|collect[\s-]*request|mandate[\s-]*reminder|auto-?pay[\s-]*scheduled|upcoming[\s-]*bill|bill[\s-]*is[\s-]*ready|minimum[\s-]*due|pay[\s-]*before)\b"
)
BALANCE_REGEX = re.compile(
    r"(?i)\b(available[\s-]*balance[\s-]*is|clear[\s-]*balance|current[\s-]*balance[\s-]*is|balance[\s-]*check|balance[\s-]*enquiry|ledger[\s-]*balance)\b"
)
FAILED_REGEX = re.compile(
    r"(?i)\b(failed|declined|unsuccessful|could[\s-]*not[\s-]*be[\s-]*processed|insufficient[\s-]*(?:funds|balance)|timed[\s-]*out|expired|cancelled|rejected|transaction[\s-]*error)\b"
)
PENDING_REGEX = re.compile(
    r"(?i)\b(pending|processing|in[\s-]*progress|awaiting[\s-]*confirmation|initiated|under[\s-]*process|queued)\b"
)
REFUND_REGEX = re.compile(r"(?i)\b(refund|refunded|reversed|reversal|chargeback)\b")
ATM_REGEX = re.compile(r"(?i)\b(atm|cash[\s-]*withdrawal|withdrawn[\s-]*from[\s-]*atm|cash[\s-]*dispensed)\b")
DEBIT_REGEX = re.compile(
    r"(?i)\b(debited|paid|sent|spent|transferred|deducted|withdrawn|purchased|payment[\s-]*to|paid[\s-]*to|sent[\s-]*to)\b"
)
CREDIT_REGEX = re.compile(
    r"(?i)\b(credited|received|deposited|collected|paid[\s-]*you|sent[\s-]*you|received[\s-]*from|credited[\s-]*by|cashback[\s-]*credited)\b"
)
UPI_REGEX = re.compile(r"(?i)\b(upi|vpa|utr|rrn|upi[\s-]*ref|gpay|google[\s-]*pay|phonepe|paytm|bhim|@\w+)\b")
BANK_CONTEXT_REGEX = re.compile(
    r"(?i)(?:\b(?:a/c|ac|acct|account|hdfc|icici|sbi|axis|kotak|idfc|indusind|bob|pnb|canara|union[\s-]*bank|rbl|yes[\s-]*bank|federal|imps|neft|rtgs|upi|vpa|utr|rrn|avl[\s-]*bal|bal|card[\s-]*xx|card[\s-]*ending|ending[\s-]*\d{4}|debited|credited|spent)\b|^[A-Z]{2}-[A-Z0-9]{4,8}(?:-[A-Z])?$)"
)

REF_PATTERNS = [
    re.compile(r"(?i)\b(?:upi\s*ref(?:\s*(?:no\.?|id|#))?|utr(?:\s*no\.?)?|rrn(?:\s*no\.?)?|ref(?:\s*(?:no\.?|id|#))?|txn\s*(?:id|ref))\s*[:#\-\s]*([A-Za-z0-9]{6,32})\b"),
    re.compile(r"(?i)\b(?:reference|ref)\s+([A-Za-z0-9]{8,32})\b"),
]
ACCOUNT_PATTERNS = [
    re.compile(r"(?i)\b(?:a/c|ac|acct|account|card)\s*(?:no\.?\s*)?(?:ending\s*(?:with|in)?\s*)?(?:[xX*]{1,8}|ending\s*)?(\d{3,6})\b"),
    re.compile(r"(?i)\b(?:[xX*]{2,6})(\d{3,4})\b"),
]
VPA_REGEX = re.compile(r"([a-zA-Z0-9._\-]{2,}@[a-zA-Z0-9]{2,})")
DATE_REGEX = re.compile(
    r"(?i)\b(\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2}[-/\s](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[-/\s,]*\d{2,4}|\d{4}-\d{2}-\d{2})\b"
)


def parse_decimal_to_paise(raw_value: str) -> int:
    cleaned = raw_value.replace(",", "").strip()
    if not cleaned:
        return 0
    try:
        dec = Decimal(cleaned)
        if dec <= 0:
            return 0
        return int((dec * Decimal("100")).to_integral_value())
    except (InvalidOperation, ValueError):
        return 0


def _normalize_spaces(raw: str) -> str:
    return (
        raw.replace("\u00A0", " ")
        .replace("\u2009", " ")
        .replace("\u202F", " ")
        .replace("\u200B", " ")
    )


def extract_amount_paise(text: str) -> int:
    normalized = _normalize_spaces(text)
    trimmed = TRAILING_BAL_REGEX.sub("", normalized).strip()
    match = AMOUNT_PREFIX_REGEX.search(trimmed) or AMOUNT_SUFFIX_REGEX.search(trimmed)
    if not match:
        match = AMOUNT_PREFIX_REGEX.search(normalized) or AMOUNT_SUFFIX_REGEX.search(normalized)
    if not match:
        return 0
    return parse_decimal_to_paise(match.group(1))


def extract_transaction_reference(text: str) -> Optional[str]:
    for pat in REF_PATTERNS:
        m = pat.search(text)
        if m:
            sanitized = re.sub(r"[^A-Za-z0-9_\-]", "", m.group(1).strip())
            if len(sanitized) >= 6 and sanitized.lower() != "number":
                return sanitized[:48]
    return None


def extract_account_identifier(text: str) -> Optional[str]:
    for pat in ACCOUNT_PATTERNS:
        m = pat.search(text)
        if m:
            return f"XX{m.group(1)}"
    vpa_m = VPA_REGEX.search(text)
    if vpa_m:
        vpa = vpa_m.group(1)
        user, dom = vpa.split("@", 1)
        masked_user = user if len(user) <= 3 else f"{user[:2]}***{user[-1]}"
        return f"{masked_user}@{dom}"
    return None


def extract_date_iso(text: str, fallback_ms: int) -> Tuple[str, str]:
    m = DATE_REGEX.search(text)
    if m:
        candidate = m.group(1).strip()
        for fmt in (
            "%d-%m-%Y", "%d/%m/%Y", "%d-%m-%y", "%d/%m/%y",
            "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d %b %y", "%Y-%m-%d",
        ):
            try:
                dt = datetime.strptime(candidate, fmt).replace(tzinfo=timezone.utc)
                return dt.isoformat().replace("+00:00", "Z"), "MESSAGE_EXTRACTED"
            except ValueError:
                continue
    ts_sec = (fallback_ms / 1000.0) if fallback_ms and fallback_ms > 0 else datetime.now(timezone.utc).timestamp()
    dt = datetime.fromtimestamp(ts_sec, tz=timezone.utc)
    return dt.isoformat().replace("+00:00", "Z"), "NOTIFICATION_TIMESTAMP"


def clean_party_name(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    cleaned = re.sub(r"(?i)\b(?:on|via|using|through|ref|utr|rrn|avl|bal|info)\b.*$", "", raw)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .,:;-\"'|•–")
    if len(cleaned) < 2 or cleaned.lower() in {"upi", "bank", "account", "a/c", "unknown", "you", "your", "rs", "inr"}:
        return None
    return cleaned[:64]


def redact_sensitive_preview(raw_text: Optional[str]) -> Optional[str]:
    if not raw_text:
        return None
    # Mask long numeric sequences (phone/account/OTP digits) while leaving currency legible
    redacted = re.sub(r"\b\d{6,16}\b", lambda m: f"***{m.group(0)[-4:]}" if len(m.group(0)) >= 8 else "******", raw_text)
    return redacted[:240]


def classify_notification_text(
    title: str,
    text: str,
    is_messaging_app: bool,
) -> Tuple[NotificationClassificationEnum, bool, Optional[str]]:
    combined = _normalize_spaces(f"{title} {text}").strip()
    if not combined:
        return NotificationClassificationEnum.NON_FINANCIAL, False, "EMPTY_CONTENT"

    if is_messaging_app:
        if not (BANK_CONTEXT_REGEX.search(title) or BANK_CONTEXT_REGEX.search(combined)):
            return NotificationClassificationEnum.NON_FINANCIAL, False, "PERSONAL_SMS_IGNORED"

    has_amount = bool(AMOUNT_PREFIX_REGEX.search(combined) or AMOUNT_SUFFIX_REGEX.search(combined))
    has_debit = bool(DEBIT_REGEX.search(combined))
    has_credit = bool(CREDIT_REGEX.search(combined))

    if OTP_SECURITY_REGEX.search(combined) and not (has_debit or has_credit):
        return NotificationClassificationEnum.OTP_SECURITY, False, "OTP_OR_SECURITY"

    if re.search(r"(?i)\botp\b|\bverification[\s-]*code\b|\bdo not share\b", combined) and not re.search(
        r"(?i)\b(debited|credited|successfully paid|received from)\b", combined
    ):
        return NotificationClassificationEnum.OTP_SECURITY, False, "OTP_WITH_AMOUNT_BLOCKED"

    if PROMO_REGEX.search(combined) and not (has_debit or has_credit):
        return NotificationClassificationEnum.PROMOTIONAL, False, "PROMOTIONAL"

    if CASHBACK_AD_REGEX.search(combined) and not has_credit:
        return NotificationClassificationEnum.PROMOTIONAL, False, "CASHBACK_AD"

    if FAILED_REGEX.search(combined):
        return NotificationClassificationEnum.FAILED_TRANSACTION, has_amount, None if has_amount else "FAILED_NO_AMOUNT"

    if PENDING_REGEX.search(combined) and not has_credit and not re.search(r"(?i)\b(debited|paid successfully|money sent)\b", combined):
        return NotificationClassificationEnum.PENDING_TRANSACTION, has_amount, None if has_amount else "PENDING_NO_AMOUNT"

    if REMINDER_REGEX.search(combined) and not re.search(r"(?i)\b(debited|credited|paid successfully|received)\b", combined):
        return NotificationClassificationEnum.NON_FINANCIAL, False, "REMINDER_OR_COLLECT"

    if BALANCE_REGEX.search(combined) and not (has_debit or has_credit):
        return NotificationClassificationEnum.NON_FINANCIAL, False, "BALANCE_ENQUIRY"

    if not has_amount:
        return NotificationClassificationEnum.UNKNOWN, False, "NO_AMOUNT"

    if REFUND_REGEX.search(combined):
        return NotificationClassificationEnum.REFUND, True, None

    if ATM_REGEX.search(combined):
        return NotificationClassificationEnum.CASH_WITHDRAWAL, True, None

    is_bank = is_messaging_app or bool(re.search(r"(?i)\b(a/c|acct|account|neft|imps|rtgs|card\s+xx)\b", combined))
    if has_credit and is_bank:
        return NotificationClassificationEnum.BANK_CREDIT, True, None
    if has_debit and is_bank:
        return NotificationClassificationEnum.BANK_DEBIT, True, None
    if has_credit:
        return NotificationClassificationEnum.PAYMENT_RECEIVED, True, None
    if has_debit:
        return NotificationClassificationEnum.PAYMENT_SENT, True, None
    if UPI_REGEX.search(combined) or not is_messaging_app:
        return NotificationClassificationEnum.UPI_TRANSACTION, True, None
    return NotificationClassificationEnum.FINANCIAL_TRANSACTION, True, None


def compute_fingerprint(
    amount_paise: int,
    direction: DetectedTxnDirection,
    transaction_reference: Optional[str],
    account_identifier: Optional[str],
    party: Optional[str],
    notification_time_ms: int,
    event_id: str,
) -> str:
    ref = (transaction_reference or "").strip().upper()
    if len(ref) >= 6:
        raw_key = f"ref:{amount_paise}:{direction.value}:{ref}"
    else:
        bucket = (notification_time_ms or 0) // 120_000
        acct = (account_identifier or "").strip().upper()
        norm_party = re.sub(r"[^a-z0-9]", "", (party or "").strip().lower())
        if acct and norm_party:
            raw_key = f"acct_party:{acct}:{norm_party}:{amount_paise}:{direction.value}:{bucket}"
        elif acct:
            raw_key = f"acct:{acct}:{amount_paise}:{direction.value}:{bucket}"
        elif norm_party:
            raw_key = f"party:{norm_party}:{amount_paise}:{direction.value}:{bucket}"
        else:
            raw_key = f"evt:{event_id}:{amount_paise}:{direction.value}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]


def analyze_and_validate_event(
    payload: DetectionEventSubmit,
    settings: DetectionSettingsModel,
) -> dict:
    """
    Server-side verification, modular re-parsing, validation, confidence scoring,
    and deterministic fingerprint generation.
    """
    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    notif_ms = payload.original_notification_time_ms or now_ms

    raw_title = (payload.raw_title or "").strip()
    raw_text = (payload.raw_text or "").strip()
    is_messaging = payload.is_messaging_app or payload.package_name == "com.google.android.apps.messaging"

    # Server-side parser selection based on verified package_name
    parser_used = payload.parser_used or {
        "com.google.android.apps.nbu.paisa.user": "google_pay",
        "com.phonepe.app": "phonepe",
        "com.phonepe.app.business": "phonepe",
        "net.one97.paytm": "paytm",
        "com.paytm.business": "paytm",
        "in.org.npci.upiapp": "bhim",
        "com.google.android.apps.messaging": "google_messages_bank",
    }.get(payload.package_name, "generic")

    source_app = PACKAGE_DISPLAY_NAMES.get(payload.package_name) or (payload.source_application or payload.package_name)

    # Re-run classification filter when raw text is available so server independently blocks OTP/promos
    if raw_title or raw_text:
        classification, eligible, ignore_reason = classify_notification_text(raw_title, raw_text, is_messaging)
    else:
        try:
            classification = NotificationClassificationEnum(payload.classification or "FINANCIAL_TRANSACTION")
        except ValueError:
            classification = NotificationClassificationEnum.UNKNOWN
        eligible = classification not in {
            NotificationClassificationEnum.OTP_SECURITY,
            NotificationClassificationEnum.PROMOTIONAL,
            NotificationClassificationEnum.NON_FINANCIAL,
        }
        ignore_reason = None if eligible else classification.value

    if not eligible:
        fp = compute_fingerprint(0, DetectedTxnDirection.UNKNOWN, None, None, None, notif_ms, payload.event_id)
        return {
            "source_application": source_app,
            "is_messaging_app": is_messaging,
            "classification": classification,
            "eligible": False,
            "ignore_reason": ignore_reason,
            "amount_paise": 0,
            "currency": payload.currency or "INR",
            "transaction_type": DetectedTxnDirection.UNKNOWN,
            "transaction_status": DetectedTxnStatus.UNKNOWN,
            "merchant": None,
            "sender": None,
            "receiver": None,
            "payment_method": payload.payment_method or "UPI",
            "transaction_reference": None,
            "account_identifier": None,
            "transaction_date": extract_date_iso(raw_text, notif_ms)[0],
            "date_source": "NOTIFICATION_TIMESTAMP",
            "original_notification_time_ms": notif_ms,
            "confidence_score": 0,
            "confidence_band": "LOW",
            "parser_used": parser_used,
            "fingerprint_hash": fp,
            "needs_review": False,
            "can_auto_save": False,
            "validation_reasons": [f"Filtered by server classifier: {ignore_reason}"],
        }

    # Resolve integer paise (prefer server re-extraction if raw_text provided, else validate integer payload)
    server_paise = extract_amount_paise(f"{raw_title} {raw_text}") if (raw_title or raw_text) else 0
    amount_paise = server_paise if server_paise > 0 else (payload.amount_paise or 0)

    # Resolve direction & status
    combined_lower = f"{raw_title} {raw_text}".lower()
    if payload.transaction_status in {"FAILED", "PENDING", "SUCCESS", "UNKNOWN"} and not (raw_title or raw_text):
        txn_status = DetectedTxnStatus(payload.transaction_status)
    else:
        if classification == NotificationClassificationEnum.FAILED_TRANSACTION or FAILED_REGEX.search(combined_lower):
            txn_status = DetectedTxnStatus.FAILED
        elif classification == NotificationClassificationEnum.PENDING_TRANSACTION or (
            PENDING_REGEX.search(combined_lower) and not CREDIT_REGEX.search(combined_lower)
        ):
            txn_status = DetectedTxnStatus.PENDING
        elif DEBIT_REGEX.search(combined_lower) or CREDIT_REGEX.search(combined_lower) or payload.transaction_status == "SUCCESS":
            txn_status = DetectedTxnStatus.SUCCESS
        else:
            txn_status = DetectedTxnStatus.UNKNOWN

    if payload.transaction_type in {"CREDIT", "DEBIT"} and not (raw_title or raw_text):
        direction = DetectedTxnDirection(payload.transaction_type)
    else:
        if classification in {
            NotificationClassificationEnum.PAYMENT_RECEIVED,
            NotificationClassificationEnum.BANK_CREDIT,
            NotificationClassificationEnum.REFUND,
        } or CREDIT_REGEX.search(combined_lower):
            direction = DetectedTxnDirection.CREDIT
        elif classification in {
            NotificationClassificationEnum.PAYMENT_SENT,
            NotificationClassificationEnum.BANK_DEBIT,
            NotificationClassificationEnum.CASH_WITHDRAWAL,
        } or DEBIT_REGEX.search(combined_lower):
            direction = DetectedTxnDirection.DEBIT
        elif payload.transaction_type in {"CREDIT", "DEBIT"}:
            direction = DetectedTxnDirection(payload.transaction_type)
        else:
            direction = DetectedTxnDirection.UNKNOWN

    ref_id = payload.transaction_reference or (extract_transaction_reference(f"{raw_title} {raw_text}") if (raw_title or raw_text) else None)
    if ref_id:
        ref_id = re.sub(r"[^A-Za-z0-9_\-]", "", ref_id)[:48]

    acct_id = payload.account_identifier or (extract_account_identifier(f"{raw_title} {raw_text}") if (raw_title or raw_text) else None)
    txn_date_iso, date_src = (
        (payload.transaction_date, payload.date_source or "CLIENT_EXTRACTED")
        if payload.transaction_date
        else extract_date_iso(f"{raw_title} {raw_text}", notif_ms)
    )

    merchant = clean_party_name(payload.merchant)
    sender = clean_party_name(payload.sender)
    receiver = clean_party_name(payload.receiver)
    if not merchant and (raw_title or raw_text):
        if direction == DetectedTxnDirection.CREDIT:
            m = re.search(r"(?i)\b(?:from|by)\s+([A-Za-z0-9 .@&_\-]{2,48}?)(?=\s+(?:via|on|ref|utr|rrn|upi|for|to|$)|[.\n,;])", f"{raw_title} {raw_text}")
            merchant = clean_party_name(m.group(1)) if m else None
            sender = sender or merchant
        elif direction == DetectedTxnDirection.DEBIT:
            m = re.search(r"(?i)\b(?:paid to|sent to|transferred to|to|at)\s+([A-Za-z0-9 .@&_\-]{2,48}?)(?=\s+(?:via|on|ref|utr|rrn|upi|from|for|$)|[.\n,;])", f"{raw_title} {raw_text}")
            merchant = clean_party_name(m.group(1)) if m else None
            receiver = receiver or merchant

    payment_method = payload.payment_method or ("UPI" if not is_messaging else "BANK_SMS")

    # Validation & confidence scoring
    reasons: List[str] = list(payload.validation_reasons or [])
    score = 0
    if amount_paise > 0:
        score += 20
    else:
        reasons.append("Amount must be greater than zero")

    currency = (payload.currency or "INR").upper()
    if currency in {"INR", "USD", "EUR", "GBP", "AED"}:
        score += 5
    else:
        reasons.append(f"Unrecognized currency: {currency}")

    if parser_used in {"google_pay", "phonepe", "paytm", "bhim"}:
        score += 40
    elif parser_used == "google_messages_bank":
        score += 38
    else:
        score += 22
        if "Generic fallback parser; requires verification" not in reasons:
            reasons.append("Generic fallback parser; requires verification")

    if direction != DetectedTxnDirection.UNKNOWN:
        score += 15
    else:
        reasons.append("Transaction direction could not be verified")

    if source_app:
        score += 5
    if txn_date_iso:
        score += 5

    if ref_id:
        score += 10
    elif acct_id:
        score += 5

    if merchant or sender or receiver:
        score += 5
    else:
        reasons.append("Counterparty name not available in notification")

    if txn_status == DetectedTxnStatus.FAILED:
        score = max(10, score - 35)
        reasons.append("Failed transaction: never saved as completed")
    elif txn_status == DetectedTxnStatus.PENDING:
        score = max(15, score - 25)
        reasons.append("Pending transaction: awaiting completion")
    elif txn_status == DetectedTxnStatus.UNKNOWN:
        score = max(10, score - 30)
        reasons.append("Unknown transaction status: requires review")

    score = max(0, min(100, score))
    band = "HIGH" if score >= settings.high_confidence_threshold else ("MEDIUM" if score >= settings.medium_confidence_threshold else "LOW")

    can_auto_save = (
        amount_paise > 0
        and txn_status == DetectedTxnStatus.SUCCESS
        and direction in {DetectedTxnDirection.CREDIT, DetectedTxnDirection.DEBIT}
        and settings.auto_save_high_confidence
        and not (parser_used == "generic" and score < 95)
        and score >= settings.high_confidence_threshold
    )
    needs_review = amount_paise > 0 and not can_auto_save

    fp = compute_fingerprint(
        amount_paise=amount_paise,
        direction=direction,
        transaction_reference=ref_id,
        account_identifier=acct_id,
        party=merchant or receiver or sender,
        notification_time_ms=notif_ms,
        event_id=payload.event_id,
    )

    return {
        "source_application": source_app,
        "is_messaging_app": is_messaging,
        "classification": classification,
        "eligible": amount_paise > 0,
        "ignore_reason": "ZERO_OR_INVALID_AMOUNT" if amount_paise <= 0 else None,
        "amount_paise": amount_paise,
        "currency": currency,
        "transaction_type": direction,
        "transaction_status": txn_status,
        "merchant": merchant,
        "sender": sender,
        "receiver": receiver,
        "payment_method": payment_method,
        "transaction_reference": ref_id,
        "account_identifier": acct_id,
        "transaction_date": txn_date_iso,
        "date_source": date_src,
        "original_notification_time_ms": notif_ms,
        "confidence_score": score,
        "confidence_band": band,
        "parser_used": parser_used,
        "fingerprint_hash": fp,
        "needs_review": needs_review,
        "can_auto_save": can_auto_save,
        "validation_reasons": list(dict.fromkeys(reasons)),
    }
