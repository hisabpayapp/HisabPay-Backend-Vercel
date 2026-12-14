import logging
import threading
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Optional, Tuple

from firebase_admin import firestore

from app.core.firebase import get_firestore_client
from app.models.detection_schemas import (
    DetectedTxnDirection,
    DetectedTxnStatus,
    DetectionEventRecord,
    DetectionEventSubmit,
    DetectionEventsPageResponse,
    DetectionProcessingStatus,
    DetectionReviewRequest,
    DetectionSettingsModel,
    DetectionSettingsUpdate,
    DetectionStatusResponse,
    NotificationClassificationEnum,
)
from app.models.schemas import (
    PaymentMethod,
    TransactionClassification,
    TransactionCreate,
    TransactionDirection,
    TransactionSource,
    TransactionStatus,
)
from app.services.contact_matcher import ContactMatcher
from app.services.data_store import db as main_db
from app.services.notification_detection_service import (
    analyze_and_validate_event,
    redact_sensitive_preview,
)

logger = logging.getLogger("hisabpay.detection")


def _map_payment_method(raw: Optional[str], source_app: str) -> PaymentMethod:
    hay = f"{raw or ''} {source_app}".lower()
    if "google pay" in hay or "gpay" in hay:
        return PaymentMethod.GPAY
    if "phonepe" in hay:
        return PaymentMethod.PHONEPE
    if "paytm" in hay:
        return PaymentMethod.PAYTM
    if "bhim" in hay:
        return PaymentMethod.BHIM
    if any(k in hay for k in ("bank", "hdfc", "sbi", "icici", "axis", "kotak", "imps", "neft", "rtgs")):
        return PaymentMethod.BANK_TRANSFER
    return PaymentMethod.OTHER


def _paise_to_decimal_float(amount_paise: int) -> float:
    return float(Decimal(amount_paise) / Decimal("100"))


def _parse_iso_datetime(iso_str: str) -> datetime:
    try:
        return datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    except Exception:
        return datetime.now(timezone.utc)


def _firestore_safe(value):
    """Unwrap Python Enum values recursively so google-cloud-firestore never raises serialization errors."""
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _firestore_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_firestore_safe(v) for v in value]
    return value


class DetectionStore:
    """
    User-isolated storage layer for notification detection events, settings, and atomic
    duplicate fingerprints in Firestore (users/{uid}/detection_events, detection_settings,
    transaction_fingerprints) with thread-safe local in-memory parity for dev/tests.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._events: Dict[str, Dict[str, dict]] = {}
        self._settings: Dict[str, dict] = {}
        self._fingerprints: Dict[str, Dict[str, dict]] = {}

    def _user_root(self, fs_client, uid: str):
        return fs_client.collection("users").document(uid)

    def get_settings(self, uid: str) -> DetectionSettingsModel:
        fs = get_firestore_client()
        if fs is not None:
            doc = self._user_root(fs, uid).collection("detection_settings").document("preferences").get()
            if doc.exists:
                return DetectionSettingsModel(**(doc.to_dict() or {}))

        with self._lock:
            cached = self._settings.get(uid)
            if cached:
                return DetectionSettingsModel(**cached)
            default = DetectionSettingsModel()
            self._settings[uid] = default.model_dump()
            return default

    def update_settings(self, uid: str, patch: DetectionSettingsUpdate) -> DetectionSettingsModel:
        current = self.get_settings(uid)
        data = current.model_dump()
        patch_dict = {k: v for k, v in patch.model_dump().items() if v is not None}
        if "enabled_packages" in patch_dict:
            merged_pkgs = dict(data.get("enabled_packages") or {})
            merged_pkgs.update(patch_dict["enabled_packages"])
            patch_dict["enabled_packages"] = merged_pkgs
        data.update(patch_dict)
        data["updated_at"] = datetime.now(timezone.utc)
        updated = DetectionSettingsModel(**data)

        fs = get_firestore_client()
        safe_settings = _firestore_safe(updated.model_dump())
        if fs is not None:
            self._user_root(fs, uid).collection("detection_settings").document("preferences").set(
                safe_settings, merge=True
            )

        with self._lock:
            self._settings[uid] = safe_settings
        return updated

    def _get_event_dict(self, uid: str, event_id: str) -> Optional[dict]:
        fs = get_firestore_client()
        if fs is not None:
            doc = self._user_root(fs, uid).collection("detection_events").document(event_id).get()
            if doc.exists:
                return doc.to_dict()
        with self._lock:
            return dict(self._events.get(uid, {}).get(event_id) or {}) or None

    def _save_event_dict(self, uid: str, event_dict: dict) -> None:
        safe_dict = _firestore_safe(dict(event_dict))
        fs = get_firestore_client()
        if fs is not None:
            self._user_root(fs, uid).collection("detection_events").document(safe_dict["event_id"]).set(
                safe_dict, merge=True
            )
        with self._lock:
            self._events.setdefault(uid, {})[safe_dict["event_id"]] = safe_dict

    def _link_event_to_transaction(self, uid: str, txn_id: str, event_id: str, extra_meta: Optional[dict] = None) -> None:
        with self._lock:
            user_txns = main_db._transactions.get(uid, {})
            if txn_id in user_txns:
                existing_list = list(user_txns[txn_id].get("source_event_ids") or [])
                if event_id not in existing_list:
                    existing_list.append(event_id)
                user_txns[txn_id]["source_event_ids"] = existing_list
                if extra_meta:
                    for k, v in extra_meta.items():
                        if v is not None:
                            user_txns[txn_id][k] = v

        fs = get_firestore_client()
        if fs is not None:
            txn_ref = self._user_root(fs, uid).collection("transactions").document(txn_id)
            update_payload = {"source_event_ids": firestore.ArrayUnion([event_id])}
            if extra_meta:
                for k, v in extra_meta.items():
                    if v is not None:
                        update_payload[k] = v
            txn_ref.set(update_payload, merge=True)

    def _claim_fingerprint_or_detect_duplicate(
        self,
        uid: str,
        fingerprint_hash: str,
        event_id: str,
        amount_paise: int,
        transaction_reference: Optional[str],
    ) -> Tuple[bool, Optional[dict]]:
        fs = get_firestore_client()
        if fs is not None:
            fp_ref = self._user_root(fs, uid).collection("transaction_fingerprints").document(fingerprint_hash)
            transaction = fs.transaction()

            @firestore.transactional
            def _txn_check(tr):
                snap = fp_ref.get(transaction=tr)
                if snap.exists:
                    return True, snap.to_dict()
                tr.set(
                    fp_ref,
                    {
                        "fingerprint_hash": fingerprint_hash,
                        "canonical_event_id": event_id,
                        "transaction_id": None,
                        "amount_paise": amount_paise,
                        "transaction_reference": transaction_reference,
                        "linked_event_ids": [event_id],
                        "created_at": datetime.now(timezone.utc),
                    },
                )
                return False, None

            return _txn_check(transaction)

        with self._lock:
            user_fps = self._fingerprints.setdefault(uid, {})
            existing = user_fps.get(fingerprint_hash)
            if existing:
                return True, dict(existing)
            user_fps[fingerprint_hash] = {
                "fingerprint_hash": fingerprint_hash,
                "canonical_event_id": event_id,
                "transaction_id": None,
                "amount_paise": amount_paise,
                "transaction_reference": transaction_reference,
                "linked_event_ids": [event_id],
                "created_at": datetime.now(timezone.utc),
            }
            return False, None

    def _finalize_fingerprint_claim(
        self,
        uid: str,
        fingerprint_hash: str,
        txn_id: str,
        event_id: str,
        already_existed: bool = False,
    ) -> None:
        fs = get_firestore_client()
        if fs is not None:
            fp_ref = self._user_root(fs, uid).collection("transaction_fingerprints").document(fingerprint_hash)
            if already_existed:
                fp_ref.set(
                    {
                        "linked_event_ids": firestore.ArrayUnion([event_id]),
                        "updated_at": datetime.now(timezone.utc),
                    },
                    merge=True,
                )
            else:
                fp_ref.set(
                    {
                        "transaction_id": txn_id,
                        "updated_at": datetime.now(timezone.utc),
                    },
                    merge=True,
                )

        with self._lock:
            rec = self._fingerprints.setdefault(uid, {}).setdefault(fingerprint_hash, {})
            if not already_existed or not rec.get("transaction_id"):
                rec["transaction_id"] = txn_id
            linked = list(rec.get("linked_event_ids") or [])
            if event_id not in linked:
                linked.append(event_id)
            rec["linked_event_ids"] = linked
            rec["updated_at"] = datetime.now(timezone.utc)

    def _release_uncommitted_fingerprint(self, uid: str, fingerprint_hash: str) -> None:
        fs = get_firestore_client()
        if fs is not None:
            fp_ref = self._user_root(fs, uid).collection("transaction_fingerprints").document(fingerprint_hash)
            snap = fp_ref.get()
            if snap.exists and not (snap.to_dict() or {}).get("transaction_id"):
                fp_ref.delete()
        with self._lock:
            rec = self._fingerprints.get(uid, {}).get(fingerprint_hash)
            if rec and not rec.get("transaction_id"):
                del self._fingerprints[uid][fingerprint_hash]

    def _create_canonical_transaction(
        self,
        uid: str,
        event_id: str,
        amount_paise: int,
        currency: str,
        direction: DetectedTxnDirection,
        source_app: str,
        payment_method_raw: Optional[str],
        transaction_reference: Optional[str],
        account_identifier: Optional[str],
        merchant: Optional[str],
        sender: Optional[str],
        receiver: Optional[str],
        transaction_date_iso: str,
        confidence_score: int,
        fingerprint_hash: str,
        reasons: List[str],
        contact_id_override: Optional[str] = None,
        classification_override: Optional[TransactionClassification] = None,
        payment_method_override: Optional[PaymentMethod] = None,
        category_override: Optional[str] = None,
        description_override: Optional[str] = None,
        notes_override: Optional[str] = None,
    ) -> Tuple[str, Optional[str], Optional[str]]:
        contacts = main_db.get_contacts(uid)
        matched_id = contact_id_override
        matched_name: Optional[str] = None

        if matched_id:
            c = next((item for item in contacts if item.id == matched_id), None)
            matched_name = c.name if c else None
        else:
            search_str = merchant or receiver or sender or ""
            cid, cname, match_score = ContactMatcher.match_contact(search_str, contacts)
            if cid and match_score >= 0.85:
                matched_id = cid
                matched_name = cname

        txn_dir = (
            TransactionDirection.INCOMING
            if direction == DetectedTxnDirection.CREDIT
            else TransactionDirection.OUTGOING
        )
        pay_method = payment_method_override or _map_payment_method(payment_method_raw, source_app)
        amount_float = _paise_to_decimal_float(amount_paise)
        party_label = matched_name or merchant or receiver or sender or source_app
        desc = description_override or f"{source_app}: {party_label}"
        classification = classification_override or TransactionClassification.TRANSFER

        txn_payload = TransactionCreate(
            contact_id=matched_id or "auto_detected",
            amount=amount_float,
            currency=currency or "INR",
            direction=txn_dir,
            classification=classification,
            payment_method=pay_method,
            reference_id=transaction_reference,
            transaction_date=_parse_iso_datetime(transaction_date_iso),
            description=desc[:255],
            notes=notes_override or (f"Detected from {source_app}" + (f" ({account_identifier})" if account_identifier else "")),
            source=TransactionSource.NOTIFICATION,
            source_event_id=event_id,
            confidence=round(confidence_score / 100.0, 2),
            confidence_score=round(confidence_score / 100.0, 2),
            confidence_reasons=reasons,
            status=TransactionStatus.CONFIRMED,
            category=category_override or ("UPI" if pay_method != PaymentMethod.BANK_TRANSFER else "Banking"),
        )

        created = main_db.create_transaction(uid, txn_payload)
        self._link_event_to_transaction(
            uid=uid,
            txn_id=created.id,
            event_id=event_id,
            extra_meta={
                "amount_paise": amount_paise,
                "merchant": merchant,
                "sender": sender,
                "receiver": receiver,
                "transaction_reference": transaction_reference,
                "account_identifier": account_identifier,
                "fingerprint_hash": fingerprint_hash,
            },
        )
        return created.id, matched_id, matched_name

    def submit_event(self, uid: str, payload: DetectionEventSubmit) -> DetectionEventRecord:
        settings = self.get_settings(uid)

        if payload.listener_connected is not None:
            self.update_settings(uid, DetectionSettingsUpdate(listener_connected=payload.listener_connected))

        existing = self._get_event_dict(uid, payload.event_id)
        if existing:
            return DetectionEventRecord(**existing)

        now = datetime.now(timezone.utc)
        analysis = analyze_and_validate_event(payload, settings)

        pkg_enabled = settings.enabled_packages.get(payload.package_name, True)
        if not settings.enabled or not pkg_enabled:
            record = DetectionEventRecord(
                event_id=payload.event_id,
                user_id=uid,
                package_name=payload.package_name,
                source_application=analysis["source_application"],
                is_messaging_app=analysis["is_messaging_app"],
                classification=analysis["classification"],
                processing_status=DetectionProcessingStatus.REJECTED,
                amount_paise=0,
                amount_display=0.0,
                currency=analysis["currency"],
                transaction_type=analysis["transaction_type"],
                transaction_date=analysis["transaction_date"],
                date_source=analysis["date_source"],
                transaction_status=analysis["transaction_status"],
                original_notification_time_ms=analysis["original_notification_time_ms"],
                confidence_score=0,
                confidence_band="LOW",
                parser_used=analysis["parser_used"],
                fingerprint_hash=analysis["fingerprint_hash"],
                validation_reasons=["Package or auto-tracking disabled in user preferences"],
                created_at=now,
                updated_at=now,
            )
            self._save_event_dict(uid, record.model_dump())
            return record

        raw_preview_title = payload.raw_title[:100] if (settings.store_redacted_preview and payload.raw_title) else None
        raw_preview_text = redact_sensitive_preview(payload.raw_text) if settings.store_redacted_preview else None

        if not analysis["eligible"]:
            unparsed_capture = analysis["classification"] == NotificationClassificationEnum.UNKNOWN
            record = DetectionEventRecord(
                event_id=payload.event_id,
                user_id=uid,
                package_name=payload.package_name,
                source_application=analysis["source_application"],
                is_messaging_app=analysis["is_messaging_app"],
                classification=analysis["classification"],
                processing_status=(
                    DetectionProcessingStatus.NEEDS_REVIEW
                    if unparsed_capture
                    else DetectionProcessingStatus.REJECTED
                ),
                amount_paise=analysis["amount_paise"],
                amount_display=_paise_to_decimal_float(analysis["amount_paise"]),
                currency=analysis["currency"],
                transaction_type=analysis["transaction_type"],
                payment_method=analysis["payment_method"],
                transaction_date=analysis["transaction_date"],
                date_source=analysis["date_source"],
                transaction_status=analysis["transaction_status"],
                original_notification_time_ms=analysis["original_notification_time_ms"],
                confidence_score=analysis["confidence_score"],
                confidence_band=analysis["confidence_band"],
                parser_used=analysis["parser_used"],
                fingerprint_hash=analysis["fingerprint_hash"],
                validation_reasons=analysis["validation_reasons"],
                raw_title_preview=raw_preview_title,
                raw_text_redacted=raw_preview_text,
                created_at=now,
                updated_at=now,
            )
            self._save_event_dict(uid, record.model_dump())
            return record

        fp_hash = analysis["fingerprint_hash"]
        already_claimed, existing_fp = self._claim_fingerprint_or_detect_duplicate(
            uid=uid,
            fingerprint_hash=fp_hash,
            event_id=payload.event_id,
            amount_paise=analysis["amount_paise"],
            transaction_reference=analysis["transaction_reference"],
        )

        if already_claimed and existing_fp:
            canonical_txn_id = existing_fp.get("transaction_id")
            canonical_evt_id = existing_fp.get("canonical_event_id")
            if canonical_txn_id:
                self._link_event_to_transaction(uid, canonical_txn_id, payload.event_id)
            self._finalize_fingerprint_claim(
                uid=uid,
                fingerprint_hash=fp_hash,
                txn_id=canonical_txn_id or "",
                event_id=payload.event_id,
                already_existed=True,
            )
            record = DetectionEventRecord(
                event_id=payload.event_id,
                user_id=uid,
                package_name=payload.package_name,
                source_application=analysis["source_application"],
                is_messaging_app=analysis["is_messaging_app"],
                classification=analysis["classification"],
                processing_status=DetectionProcessingStatus.DUPLICATE_LINKED,
                amount_paise=analysis["amount_paise"],
                amount_display=_paise_to_decimal_float(analysis["amount_paise"]),
                currency=analysis["currency"],
                transaction_type=analysis["transaction_type"],
                merchant=analysis["merchant"],
                sender=analysis["sender"],
                receiver=analysis["receiver"],
                payment_method=analysis["payment_method"],
                transaction_reference=analysis["transaction_reference"],
                account_identifier=analysis["account_identifier"],
                transaction_date=analysis["transaction_date"],
                date_source=analysis["date_source"],
                transaction_status=analysis["transaction_status"],
                original_notification_time_ms=analysis["original_notification_time_ms"],
                confidence_score=analysis["confidence_score"],
                confidence_band=analysis["confidence_band"],
                parser_used=analysis["parser_used"],
                fingerprint_hash=fp_hash,
                validation_reasons=analysis["validation_reasons"] + ["Linked to matching canonical transaction fingerprint"],
                transaction_id=canonical_txn_id,
                duplicate_of_event_id=canonical_evt_id,
                duplicate_reason="Matched deterministic UTR/account/time fingerprint",
                raw_title_preview=raw_preview_title,
                raw_text_redacted=raw_preview_text,
                created_at=now,
                updated_at=now,
            )
            self._save_event_dict(uid, record.model_dump())
            return record

        txn_id: Optional[str] = None
        matched_cid: Optional[str] = None
        matched_cname: Optional[str] = None
        if analysis["can_auto_save"]:
            try:
                txn_id, matched_cid, matched_cname = self._create_canonical_transaction(
                    uid=uid,
                    event_id=payload.event_id,
                    amount_paise=analysis["amount_paise"],
                    currency=analysis["currency"],
                    direction=analysis["transaction_type"],
                    source_app=analysis["source_application"],
                    payment_method_raw=analysis["payment_method"],
                    transaction_reference=analysis["transaction_reference"],
                    account_identifier=analysis["account_identifier"],
                    merchant=analysis["merchant"],
                    sender=analysis["sender"],
                    receiver=analysis["receiver"],
                    transaction_date_iso=analysis["transaction_date"],
                    confidence_score=analysis["confidence_score"],
                    fingerprint_hash=fp_hash,
                    reasons=analysis["validation_reasons"],
                )
                self._finalize_fingerprint_claim(uid, fp_hash, txn_id, payload.event_id, already_existed=False)
                proc_status = DetectionProcessingStatus.SYNCED
            except Exception:
                self._release_uncommitted_fingerprint(uid, fp_hash)
                raise
        else:
            self._release_uncommitted_fingerprint(uid, fp_hash)
            proc_status = (
                DetectionProcessingStatus.NEEDS_REVIEW
                if analysis["confidence_score"] >= settings.medium_confidence_threshold
                or analysis["transaction_status"] in {DetectedTxnStatus.FAILED, DetectedTxnStatus.PENDING, DetectedTxnStatus.UNKNOWN}
                else DetectionProcessingStatus.RECEIVED
            )

        record = DetectionEventRecord(
            event_id=payload.event_id,
            user_id=uid,
            package_name=payload.package_name,
            source_application=analysis["source_application"],
            is_messaging_app=analysis["is_messaging_app"],
            classification=analysis["classification"],
            processing_status=proc_status,
            amount_paise=analysis["amount_paise"],
            amount_display=_paise_to_decimal_float(analysis["amount_paise"]),
            currency=analysis["currency"],
            transaction_type=analysis["transaction_type"],
            merchant=analysis["merchant"],
            sender=analysis["sender"],
            receiver=analysis["receiver"],
            payment_method=analysis["payment_method"],
            transaction_reference=analysis["transaction_reference"],
            account_identifier=analysis["account_identifier"],
            transaction_date=analysis["transaction_date"],
            date_source=analysis["date_source"],
            transaction_status=analysis["transaction_status"],
            original_notification_time_ms=analysis["original_notification_time_ms"],
            confidence_score=analysis["confidence_score"],
            confidence_band=analysis["confidence_band"],
            parser_used=analysis["parser_used"],
            fingerprint_hash=fp_hash,
            validation_reasons=analysis["validation_reasons"],
            transaction_id=txn_id,
            matched_contact_id=matched_cid,
            matched_contact_name=matched_cname,
            raw_title_preview=raw_preview_title,
            raw_text_redacted=raw_preview_text,
            created_at=now,
            updated_at=now,
        )
        self._save_event_dict(uid, record.model_dump())
        logger.info(
            "stage=BACKEND_EVENT_SAVED uid=%s event_id=%s pkg=%s class=%s status=%s conf=%s txn_id=%s",
            uid[:6],
            record.event_id,
            record.package_name,
            record.classification.value,
            record.processing_status.value,
            record.confidence_score,
            record.transaction_id or "",
        )
        return record

    def list_all_events(self, uid: str) -> List[DetectionEventRecord]:
        fs = get_firestore_client()
        if fs is not None:
            docs = self._user_root(fs, uid).collection("detection_events").stream()
            items: List[DetectionEventRecord] = []
            for d in docs:
                data = d.to_dict() or {}
                try:
                    items.append(DetectionEventRecord(**data))
                except Exception:
                    continue
            items.sort(key=lambda x: x.original_notification_time_ms, reverse=True)
            return items

        with self._lock:
            items = [DetectionEventRecord(**v) for v in self._events.get(uid, {}).values()]
            items.sort(key=lambda x: x.original_notification_time_ms, reverse=True)
            return items

    def list_events(
        self,
        uid: str,
        page: int = 1,
        page_size: int = 25,
        source_application: Optional[str] = None,
        processing_status: Optional[DetectionProcessingStatus] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
    ) -> DetectionEventsPageResponse:
        events = self.list_all_events(uid)
        filtered: List[DetectionEventRecord] = []
        for ev in events:
            if source_application and source_application.lower() not in ev.source_application.lower() and source_application.lower() != ev.package_name.lower():
                continue
            if processing_status and ev.processing_status != processing_status:
                continue
            ev_dt = _parse_iso_datetime(ev.transaction_date)
            if date_from and ev_dt < date_from:
                continue
            if date_to and ev_dt > date_to:
                continue
            filtered.append(ev)

        total = len(filtered)
        start = max(0, (page - 1) * page_size)
        end = start + page_size
        page_items = filtered[start:end]
        return DetectionEventsPageResponse(
            items=page_items,
            total=total,
            page=page,
            page_size=page_size,
            has_more=end < total,
        )

    def get_status(self, uid: str) -> DetectionStatusResponse:
        events = self.list_all_events(uid)
        settings = self.get_settings(uid)

        synced_count = sum(1 for e in events if e.processing_status == DetectionProcessingStatus.SYNCED)
        pending_review_count = sum(
            1 for e in events if e.processing_status in {DetectionProcessingStatus.NEEDS_REVIEW, DetectionProcessingStatus.RECEIVED}
        )
        rejected_count = sum(1 for e in events if e.processing_status == DetectionProcessingStatus.REJECTED)
        failed_count = sum(1 for e in events if e.processing_status == DetectionProcessingStatus.FAILED)
        dup_count = sum(1 for e in events if e.processing_status == DetectionProcessingStatus.DUPLICATE_LINKED)
        txns_created = len({e.transaction_id for e in events if e.transaction_id})
        last_sync_at = max((e.updated_at for e in events), default=None)

        if settings.permission_granted is False:
            listener_status = "PERMISSION_DENIED"
        elif settings.listener_connected is True:
            listener_status = "CONNECTED"
        elif settings.listener_connected is False:
            listener_status = "DISCONNECTED"
        else:
            listener_status = "UNKNOWN"

        return DetectionStatusResponse(
            enabled=settings.enabled,
            listener_status=listener_status,
            permission_granted=settings.permission_granted,
            total_detected=len(events),
            synced_count=synced_count,
            pending_review_count=pending_review_count,
            rejected_count=rejected_count,
            failed_count=failed_count,
            duplicate_linked_count=dup_count,
            transactions_created=txns_created,
            last_sync_at=last_sync_at,
            settings=settings,
        )

    def retry_event(self, uid: str, event_id: str) -> Optional[DetectionEventRecord]:
        existing = self._get_event_dict(uid, event_id)
        if not existing:
            return None

        ev = DetectionEventRecord(**existing)
        if ev.processing_status == DetectionProcessingStatus.SYNCED and ev.transaction_id:
            return ev

        settings = self.get_settings(uid)
        sub = DetectionEventSubmit(
            event_id=ev.event_id,
            package_name=ev.package_name,
            source_application=ev.source_application,
            is_messaging_app=ev.is_messaging_app,
            classification=ev.classification.value,
            amount_paise=ev.amount_paise,
            currency=ev.currency,
            transaction_type=ev.transaction_type.value,
            merchant=ev.merchant,
            sender=ev.sender,
            receiver=ev.receiver,
            payment_method=ev.payment_method,
            transaction_reference=ev.transaction_reference,
            account_identifier=ev.account_identifier,
            transaction_date=ev.transaction_date,
            date_source=ev.date_source,
            transaction_status=ev.transaction_status.value,
            original_notification_time_ms=ev.original_notification_time_ms,
            confidence_score=ev.confidence_score,
            parser_used=ev.parser_used,
            fingerprint_hash=ev.fingerprint_hash,
            validation_reasons=ev.validation_reasons,
        )
        analysis = analyze_and_validate_event(sub, settings)
        now = datetime.now(timezone.utc)
        txn_id = ev.transaction_id
        new_status = ev.processing_status
        if analysis["can_auto_save"] and not txn_id:
            fp_hash = analysis["fingerprint_hash"]
            already_claimed, existing_fp = self._claim_fingerprint_or_detect_duplicate(
                uid, fp_hash, ev.event_id, analysis["amount_paise"], analysis["transaction_reference"]
            )
            if already_claimed and existing_fp and existing_fp.get("transaction_id"):
                txn_id = existing_fp["transaction_id"]
                self._link_event_to_transaction(uid, txn_id, ev.event_id)
                new_status = DetectionProcessingStatus.DUPLICATE_LINKED
            else:
                txn_id, cid, cname = self._create_canonical_transaction(
                    uid=uid,
                    event_id=ev.event_id,
                    amount_paise=analysis["amount_paise"],
                    currency=analysis["currency"],
                    direction=analysis["transaction_type"],
                    source_app=analysis["source_application"],
                    payment_method_raw=analysis["payment_method"],
                    transaction_reference=analysis["transaction_reference"],
                    account_identifier=analysis["account_identifier"],
                    merchant=analysis["merchant"],
                    sender=analysis["sender"],
                    receiver=analysis["receiver"],
                    transaction_date_iso=analysis["transaction_date"],
                    confidence_score=analysis["confidence_score"],
                    fingerprint_hash=fp_hash,
                    reasons=analysis["validation_reasons"],
                )
                self._finalize_fingerprint_claim(uid, fp_hash, txn_id, ev.event_id, already_existed=False)
                existing["matched_contact_id"] = cid
                existing["matched_contact_name"] = cname
                new_status = DetectionProcessingStatus.SYNCED

        existing.update({
            "processing_status": new_status.value,
            "transaction_id": txn_id,
            "confidence_score": analysis["confidence_score"],
            "confidence_band": analysis["confidence_band"],
            "error_message": None,
            "updated_at": now,
        })
        self._save_event_dict(uid, existing)
        return DetectionEventRecord(**existing)

    def review_event(
        self,
        uid: str,
        event_id: str,
        review: DetectionReviewRequest,
    ) -> Optional[DetectionEventRecord]:
        existing = self._get_event_dict(uid, event_id)
        if not existing:
            return None

        ev = DetectionEventRecord(**existing)
        now = datetime.now(timezone.utc)

        if review.action == "reject":
            existing.update({
                "processing_status": DetectionProcessingStatus.REJECTED.value,
                "validation_reasons": list(dict.fromkeys(ev.validation_reasons + ["Rejected by user in review"])),
                "updated_at": now,
            })
            self._save_event_dict(uid, existing)
            return DetectionEventRecord(**existing)

        if review.action == "link":
            if not review.link_transaction_id:
                raise ValueError("link_transaction_id is required for link action.")
            txn = main_db.get_transaction(uid, review.link_transaction_id)
            if not txn:
                raise LookupError("Target transaction not found.")
            self._link_event_to_transaction(uid, txn.id, ev.event_id)
            existing.update({
                "processing_status": DetectionProcessingStatus.DUPLICATE_LINKED.value,
                "transaction_id": txn.id,
                "duplicate_reason": "Manually linked by user review",
                "updated_at": now,
            })
            self._save_event_dict(uid, existing)
            return DetectionEventRecord(**existing)

        amount_paise = review.amount_paise or ev.amount_paise
        if amount_paise <= 0:
            raise ValueError("Amount must be greater than zero.")

        if review.transaction_type:
            direction = DetectedTxnDirection(review.transaction_type)
        elif ev.transaction_type in {DetectedTxnDirection.CREDIT, DetectedTxnDirection.DEBIT}:
            direction = ev.transaction_type
        else:
            raise ValueError("Transaction direction (CREDIT or DEBIT) must be selected before confirming.")

        merchant = review.merchant if review.merchant is not None else ev.merchant
        if ev.transaction_id:
            return ev

        txn_id, cid, cname = self._create_canonical_transaction(
            uid=uid,
            event_id=ev.event_id,
            amount_paise=amount_paise,
            currency=ev.currency,
            direction=direction,
            source_app=ev.source_application,
            payment_method_raw=ev.payment_method,
            transaction_reference=ev.transaction_reference,
            account_identifier=ev.account_identifier,
            merchant=merchant,
            sender=ev.sender if direction == DetectedTxnDirection.CREDIT else None,
            receiver=ev.receiver if direction == DetectedTxnDirection.DEBIT else None,
            transaction_date_iso=ev.transaction_date,
            confidence_score=max(ev.confidence_score, 95),
            fingerprint_hash=ev.fingerprint_hash,
            reasons=list(dict.fromkeys(ev.validation_reasons + ["Confirmed by user review"])),
            contact_id_override=review.contact_id,
            classification_override=review.classification,
            payment_method_override=review.payment_method,
            category_override=review.category,
            description_override=review.description,
            notes_override=review.notes,
        )
        self._finalize_fingerprint_claim(uid, ev.fingerprint_hash, txn_id, ev.event_id, already_existed=False)

        existing.update({
            "processing_status": DetectionProcessingStatus.SYNCED.value,
            "amount_paise": amount_paise,
            "amount_display": _paise_to_decimal_float(amount_paise),
            "transaction_type": direction.value,
            "transaction_status": DetectedTxnStatus.SUCCESS.value,
            "merchant": merchant,
            "transaction_id": txn_id,
            "matched_contact_id": cid,
            "matched_contact_name": cname,
            "confidence_score": max(ev.confidence_score, 95),
            "updated_at": now,
        })
        self._save_event_dict(uid, existing)
        return DetectionEventRecord(**existing)


detection_store = DetectionStore()
