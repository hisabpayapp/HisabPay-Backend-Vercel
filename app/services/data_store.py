import copy
import hashlib
import threading
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
from functools import wraps
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.core.firebase import get_firestore_client
from app.models.schemas import (
    BudgetCreate,
    BudgetResponse,
    CircleCreate,
    CircleResponse,
    CircleTransactionCreate,
    CircleTransactionResponse,
    ContactCreate,
    ContactResponse,
    ContactUpdate,
    DataSourceCreate,
    DataSourceItem,
    EMICreate,
    EMIResponse,
    GroupCreate,
    GroupResponse,
    MoneyGoalCreate,
    MoneyGoalResponse,
    MoneyGoalUpdate,
    ReminderCreate,
    ReminderResponse,
    SubscriptionCreate,
    SubscriptionResponse,
    TransactionCreate,
    TransactionDirection,
    TransactionResponse,
    TransactionSource,
    TransactionStatus,
    TransactionUpdate,
)

_STATE_COLLECTIONS = {
    "_contacts": "contacts",
    "_transactions": "transactions",
    "_groups": "groups",
    "_reminders": "reminders",
    "_data_sources": "data_sources",
    "_money_goals": "money_goals",
    "_circles": "circles",
    "_receipts": "receipts",
    "_budgets": "budgets",
    "_subscriptions": "subscriptions",
    "_emis": "emis",
}
_state_local = threading.local()
_USER_CACHE_TTL_SECONDS = 45.0


def _dt_sort_key(dt_val: Any) -> datetime:
    if isinstance(dt_val, str):
        try:
            dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
        except Exception:
            return datetime.min.replace(tzinfo=timezone.utc)
    if isinstance(dt_val, datetime):
        return dt_val.replace(tzinfo=timezone.utc) if dt_val.tzinfo is None else dt_val.astimezone(timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


def _firestore_value(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _firestore_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_firestore_value(v) for v in value]
    return value


def _scope_enter(
    store: "DataStore",
    user_id: Optional[str],
    client,
    read_attrs: Iterable[str],
    write_attrs: Iterable[str] = (),
) -> Tuple[bool, Tuple[str, ...]]:
    """
    Enter a scoped unit-of-work loading only the required Firestore subcollections.
    Multiple collections are streamed in parallel when >1 collection is requested.
    """
    read_set = tuple(dict.fromkeys(read_attrs))
    write_set = tuple(dict.fromkeys(write_attrs))
    depth = getattr(_state_local, "depth", 0)
    if depth:
        _state_local.depth = depth + 1
        _state_local.dirty_attrs.update(write_set)
        missing = [a for a in read_set if a not in _state_local.loaded_attrs]
        if missing:
            store._load_firestore_collections(user_id, client, missing)
            _state_local.loaded_attrs.update(missing)
        return False, ()

    _state_local.depth = 1
    _state_local.loaded_attrs = set(read_set)
    _state_local.dirty_attrs = set(write_set)
    store._load_firestore_collections(user_id, client, read_set)
    return True, read_set


def _scope_exit(store: "DataStore", user_id: Optional[str], client, is_outer: bool) -> None:
    if not is_outer:
        _state_local.depth -= 1
        return
    try:
        dirty = tuple(_state_local.dirty_attrs)
        if dirty:
            store._save_firestore_collections(user_id, client, dirty)
    finally:
        _state_local.depth = 0
        _state_local.loaded_attrs = set()
        _state_local.dirty_attrs = set()


def _read_user_state(*collections: str):
    """Load only the required user Firestore subcollection(s) without writing back."""
    read_attrs = collections or tuple(_STATE_COLLECTIONS.keys())

    def decorator(method):
        @wraps(method)
        def wrapped(self, *args, **kwargs):
            user_id = args[0] if args else kwargs.get("user_id")
            client = get_firestore_client()
            if client is None or not user_id:
                return method(self, *args, **kwargs)
            is_outer, _ = _scope_enter(self, user_id, client, read_attrs, ())
            try:
                return method(self, *args, **kwargs)
            finally:
                if is_outer:
                    _state_local.depth = 0
                    _state_local.loaded_attrs = set()
                    _state_local.dirty_attrs = set()
                else:
                    _state_local.depth -= 1

        return wrapped

    return decorator


def _write_user_state(read_collections: Iterable[str], write_collections: Optional[Iterable[str]] = None):
    """Load only required collection(s) and persist only modified collection(s)."""
    read_attrs = tuple(read_collections)
    write_attrs = tuple(write_collections) if write_collections is not None else read_attrs

    def decorator(method):
        @wraps(method)
        def wrapped(self, *args, **kwargs):
            user_id = args[0] if args else kwargs.get("user_id")
            client = get_firestore_client()
            if client is None or not user_id:
                return method(self, *args, **kwargs)
            is_outer, _ = _scope_enter(self, user_id, client, read_attrs, write_attrs)
            try:
                result = method(self, *args, **kwargs)
                if is_outer:
                    _scope_exit(self, user_id, client, True)
                return result
            except Exception:
                if is_outer:
                    _state_local.depth = 0
                    _state_local.loaded_attrs = set()
                    _state_local.dirty_attrs = set()
                raise
            finally:
                if not is_outer:
                    _state_local.depth -= 1

        return wrapped

    return decorator


def _persist_user_state(method):
    """Backward-compatible full-state persistence decorator for bulk operations."""
    all_cols = tuple(_STATE_COLLECTIONS.keys())
    return _write_user_state(all_cols, all_cols)(method)


class DataStore:
    """
    Multi-tenant DataStore with Firebase Firestore persistence.
    User-owned records are stored in separate Firestore subcollections.
    In-memory storage is used only when Firebase is unconfigured in local dev/tests.
    """

    def __init__(self):
        self._users: Dict[str, dict] = {}
        self._contacts: Dict[str, Dict[str, dict]] = {}
        self._transactions: Dict[str, Dict[str, dict]] = {}
        self._groups: Dict[str, Dict[str, dict]] = {}
        self._reminders: Dict[str, Dict[str, dict]] = {}
        self._data_sources: Dict[str, Dict[str, dict]] = {}
        self._money_goals: Dict[str, Dict[str, dict]] = {}
        self._circles: Dict[str, Dict[str, dict]] = {}
        self._receipts: Dict[str, Dict[str, dict]] = {}
        self._budgets: Dict[str, Dict[str, dict]] = {}
        self._subscriptions: Dict[str, Dict[str, dict]] = {}
        self._emis: Dict[str, Dict[str, dict]] = {}
        self._loaded_snapshots: Dict[str, Dict[str, dict]] = {}
        self._user_cache: Dict[str, Tuple[float, dict]] = {}
        self._user_cache_lock = threading.Lock()

    @contextmanager
    def user_read_scope(self, user_id: str, collections: Iterable[str]):
        """Batch multiple read-only calls into one parallel Firestore load."""
        client = get_firestore_client()
        if client is None or not user_id:
            yield
            return
        is_outer, _ = _scope_enter(self, user_id, client, collections, ())
        try:
            yield
        finally:
            if is_outer:
                _state_local.depth = 0
                _state_local.loaded_attrs = set()
                _state_local.dirty_attrs = set()
            else:
                _state_local.depth -= 1

    @contextmanager
    def user_write_scope(
        self,
        user_id: str,
        read_collections: Iterable[str],
        write_collections: Optional[Iterable[str]] = None,
    ):
        """Batch multiple mutations into one load and one diff-based commit."""
        client = get_firestore_client()
        if client is None or not user_id:
            yield
            return
        write_cols = tuple(write_collections) if write_collections is not None else tuple(read_collections)
        is_outer, _ = _scope_enter(self, user_id, client, read_collections, write_cols)
        try:
            yield
            if is_outer:
                _scope_exit(self, user_id, client, True)
        except Exception:
            if is_outer:
                _state_local.depth = 0
                _state_local.loaded_attrs = set()
                _state_local.dirty_attrs = set()
            raise
        finally:
            if not is_outer:
                _state_local.depth -= 1

    def _stream_collection(self, user_id: str, client, attr: str) -> Tuple[str, Dict[str, dict], Dict[str, dict]]:
        collection_name = _STATE_COLLECTIONS[attr]
        bucket: Dict[str, dict] = {}
        docs = client.collection("users").document(user_id).collection(collection_name).stream()
        for snap in docs:
            data = snap.to_dict() or {}
            data.setdefault("id", snap.id)
            bucket[snap.id] = data
        snapshot = {key: _firestore_value(copy.deepcopy(value)) for key, value in bucket.items()}
        return attr, bucket, snapshot

    def _load_firestore_collections(self, user_id: str, client, attrs: Iterable[str]) -> None:
        target_attrs = [a for a in attrs if a in _STATE_COLLECTIONS]
        if not target_attrs:
            return
        user_snaps = self._loaded_snapshots.setdefault(user_id, {})
        if len(target_attrs) == 1:
            attr, bucket, snap = self._stream_collection(user_id, client, target_attrs[0])
            getattr(self, attr)[user_id] = bucket
            user_snaps[attr] = snap
            return
        with ThreadPoolExecutor(max_workers=min(8, len(target_attrs))) as pool:
            for attr, bucket, snap in pool.map(lambda a: self._stream_collection(user_id, client, a), target_attrs):
                getattr(self, attr)[user_id] = bucket
                user_snaps[attr] = snap

    def _load_firestore_state(self, user_id: str, client) -> None:
        self._load_firestore_collections(user_id, client, _STATE_COLLECTIONS.keys())

    def _save_firestore_collections(self, user_id: str, client, attrs: Iterable[str]) -> None:
        target_attrs = [a for a in attrs if a in _STATE_COLLECTIONS]
        user_snaps = self._loaded_snapshots.setdefault(user_id, {})
        for attr in target_attrs:
            collection_name = _STATE_COLLECTIONS[attr]
            collection = client.collection("users").document(user_id).collection(collection_name)
            current = getattr(self, attr).get(user_id, {})
            previous = user_snaps.get(attr, {})
            operations = []
            for doc_id in set(previous.keys()) - set(current.keys()):
                operations.append(("delete", collection.document(doc_id), None))
            next_snapshot: Dict[str, dict] = {}
            for doc_id, value in current.items():
                normalized = _firestore_value(copy.deepcopy(value))
                next_snapshot[doc_id] = normalized
                if doc_id not in previous or normalized != previous[doc_id]:
                    operations.append(("set", collection.document(doc_id), normalized))
            for offset in range(0, len(operations), 450):
                batch = client.batch()
                for action, ref, payload in operations[offset:offset + 450]:
                    if action == "delete":
                        batch.delete(ref)
                    else:
                        batch.set(ref, payload, merge=False)
                if operations[offset:offset + 450]:
                    batch.commit()
            user_snaps[attr] = next_snapshot

    def _save_firestore_state(self, user_id: str, client) -> None:
        self._save_firestore_collections(user_id, client, _STATE_COLLECTIONS.keys())

    # --- Users ---

    def _invalidate_user_cache(self, uid: str) -> None:
        with self._user_cache_lock:
            self._user_cache.pop(uid, None)

    def create_user(self, user_dict: dict) -> dict:
        uid = user_dict.get("uid") or str(uuid.uuid4())
        user_dict["uid"] = uid
        client = get_firestore_client()
        if client is not None:
            payload = _firestore_value(user_dict)
            payload["email_normalized"] = str(user_dict.get("email", "")).strip().lower()
            client.collection("users").document(uid).set(payload, merge=True)
            with self._user_cache_lock:
                self._user_cache[uid] = (time.monotonic() + _USER_CACHE_TTL_SECONDS, dict(payload))
        else:
            self._users[uid] = user_dict
        return user_dict

    def get_user_by_email(self, email: str) -> Optional[dict]:
        email_clean = email.strip().lower()
        client = get_firestore_client()
        if client is not None:
            matches = client.collection("users").where("email_normalized", "==", email_clean).limit(1).stream()
            snap = next(matches, None)
            if snap is None:
                return None
            data = snap.to_dict() or {}
            data.setdefault("uid", snap.id)
            return data
        for u in self._users.values():
            if u.get("email", "").lower() == email_clean:
                return u
        return None

    def get_user_by_phone(self, phone: str) -> Optional[dict]:
        digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
        if not digits:
            return None
        client = get_firestore_client()
        if client is not None:
            matches = client.collection("users").where("phone_digits", "==", digits).limit(1).stream()
            snap = next(matches, None)
            if snap is not None:
                data = snap.to_dict() or {}
                data.setdefault("uid", snap.id)
                return data
        for u in self._users.values():
            u_digits = "".join(ch for ch in str(u.get("phone") or "") if ch.isdigit())
            if u_digits and (u_digits == digits or u_digits.endswith(digits[-10:]) or digits.endswith(u_digits[-10:])):
                return u
        return None

    def get_user_by_id(self, uid: str) -> Optional[dict]:
        client = get_firestore_client()
        if client is not None:
            now_mono = time.monotonic()
            with self._user_cache_lock:
                cached = self._user_cache.get(uid)
                if cached and cached[0] > now_mono:
                    return dict(cached[1])
            snap = client.collection("users").document(uid).get()
            if not snap.exists:
                return None
            data = snap.to_dict() or {}
            data.setdefault("uid", uid)
            with self._user_cache_lock:
                self._user_cache[uid] = (now_mono + _USER_CACHE_TTL_SECONDS, dict(data))
            return data
        return self._users.get(uid)

    def update_user(self, uid: str, updates: dict) -> Optional[dict]:
        clean_updates = {k: v for k, v in updates.items() if v is not None}
        client = get_firestore_client()
        if client is not None:
            ref = client.collection("users").document(uid)
            snap = ref.get()
            existing = snap.to_dict() if snap.exists else {"uid": uid}
            merged = {**(existing or {}), **clean_updates, "uid": uid}
            ref.set(_firestore_value(clean_updates), merge=True)
            with self._user_cache_lock:
                self._user_cache[uid] = (time.monotonic() + _USER_CACHE_TTL_SECONDS, dict(merged))
            return merged
        user = self._users.get(uid)
        if not user:
            return None
        user.update(clean_updates)
        return user

    # --- Contacts ---

    @_read_user_state("_contacts")
    def get_contacts(self, user_id: str) -> List[ContactResponse]:
        user_contacts = self._contacts.get(user_id, {})
        now = datetime.now(timezone.utc)
        results: List[ContactResponse] = []
        for c in user_contacts.values():
            cleaned = dict(c)
            if not cleaned.get("email"):
                cleaned["email"] = None
            if not cleaned.get("created_at"):
                cleaned["created_at"] = now
            if not cleaned.get("updated_at"):
                cleaned["updated_at"] = cleaned["created_at"]
            cleaned.setdefault("user_id", user_id)
            results.append(ContactResponse(**cleaned))
        return results

    @_read_user_state("_contacts")
    def get_contact(self, user_id: str, contact_id: str) -> Optional[ContactResponse]:
        user_contacts = self._contacts.get(user_id, {})
        c = user_contacts.get(contact_id)
        return ContactResponse(**c) if c else None

    @_write_user_state(["_contacts"])
    def create_contact(self, user_id: str, data: ContactCreate) -> ContactResponse:
        now = datetime.now(timezone.utc)
        cid = f"contact_{uuid.uuid4().hex[:10]}"
        contact_dict = data.model_dump()
        contact_dict.update({
            "id": cid,
            "user_id": user_id,
            "created_at": now,
            "updated_at": now,
            "total_sent": 0.0,
            "total_received": 0.0,
            "total_returned": 0.0,
            "amount_owed_to_user": 0.0,
            "amount_owed_by_user": 0.0,
            "net_balance": 0.0,
            "status": "settled",
            "aliases": data.aliases or [],
            "preferred_currency": data.preferred_currency or "INR"
        })
        if user_id not in self._contacts:
            self._contacts[user_id] = {}
        self._contacts[user_id][cid] = contact_dict
        return ContactResponse(**contact_dict)

    @_write_user_state(["_contacts"])
    def update_contact(self, user_id: str, contact_id: str, data: ContactUpdate) -> Optional[ContactResponse]:
        user_contacts = self._contacts.get(user_id, {})
        if contact_id not in user_contacts:
            return None
        existing = user_contacts[contact_id]
        update_data = {k: v for k, v in data.model_dump().items() if v is not None}
        update_data["updated_at"] = datetime.now(timezone.utc)
        existing.update(update_data)
        return ContactResponse(**existing)

    @_write_user_state(["_contacts", "_transactions"])
    def delete_contact(self, user_id: str, contact_id: str, delete_transactions: bool = True) -> bool:
        user_contacts = self._contacts.get(user_id, {})
        if contact_id in user_contacts:
            del user_contacts[contact_id]
            if delete_transactions:
                user_txns = self._transactions.get(user_id, {})
                txns_to_delete = [tid for tid, t in user_txns.items() if t.get("contact_id") == contact_id]
                for tid in txns_to_delete:
                    del user_txns[tid]
            return True
        return False

    # --- Transactions ---

    @_read_user_state("_contacts", "_transactions")
    def get_transactions(
        self,
        user_id: str,
        contact_id: Optional[str] = None,
        status: Optional[TransactionStatus] = None,
        direction: Optional[TransactionDirection] = None
    ) -> List[TransactionResponse]:
        user_txns = self._transactions.get(user_id, {})
        results: List[TransactionResponse] = []
        user_contacts = self._contacts.get(user_id, {})
        for t in user_txns.values():
            if contact_id and t.get("contact_id") != contact_id:
                continue
            if status and t.get("status") != status:
                continue
            if direction and t.get("direction") != direction:
                continue
            c = user_contacts.get(t.get("contact_id"))
            c_name = c.get("name") if c else None
            t_copy = t.copy()
            t_copy["contact_name"] = c_name
            results.append(TransactionResponse(**t_copy))
        return sorted(results, key=lambda x: _dt_sort_key(x.transaction_date), reverse=True)

    @_read_user_state("_contacts", "_transactions")
    def get_transaction(self, user_id: str, txn_id: str) -> Optional[TransactionResponse]:
        user_txns = self._transactions.get(user_id, {})
        t = user_txns.get(txn_id)
        if not t:
            return None
        c = self._contacts.get(user_id, {}).get(t.get("contact_id"))
        t_copy = t.copy()
        t_copy["contact_name"] = c.get("name") if c else None
        return TransactionResponse(**t_copy)

    @_write_user_state(["_contacts", "_transactions"], ["_transactions"])
    def create_transaction(self, user_id: str, data: TransactionCreate) -> TransactionResponse:
        now = datetime.now(timezone.utc)
        if data.source == TransactionSource.NOTIFICATION and data.source_event_id:
            event_key = f"{user_id}:{data.source_event_id}"
            tid = f"txn_n_{hashlib.sha256(event_key.encode('utf-8')).hexdigest()[:24]}"
            existing = self._transactions.get(user_id, {}).get(tid)
            if existing:
                c = self._contacts.get(user_id, {}).get(existing.get("contact_id"))
                existing_copy = existing.copy()
                existing_copy["contact_name"] = c.get("name") if c else None
                return TransactionResponse(**existing_copy)

            incoming_ref = (data.reference_id or "").strip().lower()
            if incoming_ref:
                for prior in self._transactions.get(user_id, {}).values():
                    prior_source = prior.get("source")
                    prior_source = prior_source.value if isinstance(prior_source, Enum) else prior_source
                    prior_direction = prior.get("direction")
                    prior_direction = prior_direction.value if isinstance(prior_direction, Enum) else prior_direction
                    if (
                        prior_source == TransactionSource.NOTIFICATION.value
                        and (prior.get("reference_id") or "").strip().lower() == incoming_ref
                        and float(prior.get("amount") or 0) == float(data.amount)
                        and prior_direction == data.direction.value
                    ):
                        c = self._contacts.get(user_id, {}).get(prior.get("contact_id"))
                        prior_copy = prior.copy()
                        prior_copy["contact_name"] = c.get("name") if c else None
                        return TransactionResponse(**prior_copy)
        else:
            tid = f"txn_{uuid.uuid4().hex[:10]}"
        t_dict = data.model_dump()
        t_dict.update({
            "id": tid,
            "user_id": user_id,
            "created_at": now,
            "updated_at": now
        })
        if user_id not in self._transactions:
            self._transactions[user_id] = {}
        self._transactions[user_id][tid] = t_dict

        c = self._contacts.get(user_id, {}).get(data.contact_id)
        t_copy = t_dict.copy()
        t_copy["contact_name"] = c.get("name") if c else None
        return TransactionResponse(**t_copy)

    @_write_user_state(["_contacts", "_transactions"], ["_transactions"])
    def update_transaction(self, user_id: str, txn_id: str, data: TransactionUpdate) -> Optional[TransactionResponse]:
        user_txns = self._transactions.get(user_id, {})
        if txn_id not in user_txns:
            return None
        existing = user_txns[txn_id]
        update_data = {k: v for k, v in data.model_dump().items() if v is not None}
        update_data["updated_at"] = datetime.now(timezone.utc)
        existing.update(update_data)

        c = self._contacts.get(user_id, {}).get(existing.get("contact_id"))
        existing_copy = existing.copy()
        existing_copy["contact_name"] = c.get("name") if c else None
        return TransactionResponse(**existing_copy)

    @_write_user_state(["_transactions"])
    def delete_transaction(self, user_id: str, txn_id: str) -> bool:
        user_txns = self._transactions.get(user_id, {})
        if txn_id in user_txns:
            del user_txns[txn_id]
            return True
        return False

    # --- Groups & Trip Mode ---

    @_read_user_state("_groups")
    def get_groups(self, user_id: str) -> List[GroupResponse]:
        return [GroupResponse(**g) for g in self._groups.get(user_id, {}).values()]

    @_write_user_state(["_groups"])
    def create_group(self, user_id: str, data: GroupCreate) -> GroupResponse:
        gid = f"grp_{uuid.uuid4().hex[:8]}"
        g_dict = {
            "id": gid,
            "name": data.name,
            "description": data.description,
            "member_ids": data.member_ids,
            "is_trip_mode": data.is_trip_mode,
            "trip_start_date": data.trip_start_date,
            "trip_end_date": data.trip_end_date,
            "budget": data.budget,
            "currency": data.currency or "INR",
            "total_expense": 0.0,
            "settlements": []
        }
        if user_id not in self._groups:
            self._groups[user_id] = {}
        self._groups[user_id][gid] = g_dict
        return GroupResponse(**g_dict)

    # --- Reminders ---

    @_read_user_state("_reminders")
    def get_reminders(self, user_id: str) -> List[ReminderResponse]:
        now = datetime.now(timezone.utc)
        reminders = []
        for r in self._reminders.get(user_id, {}).values():
            r_copy = r.copy()
            due = r_copy.get("due_date")
            is_overdue = False
            if due:
                d_check = due.replace(tzinfo=timezone.utc) if due.tzinfo is None else due
                is_overdue = d_check < now and r_copy.get("status") == "pending"
            r_copy["is_overdue"] = is_overdue
            reminders.append(ReminderResponse(**r_copy))
        return reminders

    @_write_user_state(["_contacts", "_reminders"], ["_reminders"])
    def create_reminder(self, user_id: str, data: ReminderCreate) -> ReminderResponse:
        now = datetime.now(timezone.utc)
        rid = f"rem_{uuid.uuid4().hex[:8]}"
        c = self.get_contact(user_id, data.contact_id)
        c_name = c.name if c else "Friend"
        c_phone = c.phone if c else ""
        curr = data.currency or "INR"
        symbol = "₹" if curr == "INR" else f"{curr} "

        if data.tone == "casual":
            msg = f"Hey {c_name}! Quick heads-up about the pending {symbol}{data.amount:,.2f} on HisabPay. Whenever you're free, please GPay/PhonePe it over! :)"
        elif data.tone == "urgent":
            due_str = data.due_date.strftime("%d %b %Y") if data.due_date else "today"
            msg = f"Hi {c_name}, the pending amount of {symbol}{data.amount:,.2f} on HisabPay was due on {due_str}. Please settle it at your earliest convenience. Thank you."
        else:
            msg = f"Hi {c_name}, just a friendly reminder regarding the pending {symbol}{data.amount:,.2f} on HisabPay. Please settle it whenever convenient. Thanks!"

        encoded_msg = urllib.parse.quote(msg)
        clean_phone = "".join(filter(str.isdigit, c_phone or ""))
        wa_url = f"https://wa.me/{clean_phone}?text={encoded_msg}" if clean_phone else f"https://wa.me/?text={encoded_msg}"

        r_dict = {
            "id": rid,
            "contact_id": data.contact_id,
            "contact_name": c_name,
            "amount": data.amount,
            "currency": curr,
            "due_date": data.due_date,
            "is_overdue": False,
            "is_recurring": data.is_recurring,
            "recurring_frequency": data.recurring_frequency,
            "notes": data.notes,
            "tone": data.tone,
            "message": msg,
            "whatsapp_url": wa_url,
            "status": "pending",
            "created_at": now
        }
        if user_id not in self._reminders:
            self._reminders[user_id] = {}
        self._reminders[user_id][rid] = r_dict
        return ReminderResponse(**r_dict)

    @_write_user_state(["_reminders"])
    def settle_reminder(self, user_id: str, reminder_id: str) -> Optional[ReminderResponse]:
        user_rem = self._reminders.get(user_id, {})
        if reminder_id in user_rem:
            user_rem[reminder_id]["status"] = "settled"
            return ReminderResponse(**user_rem[reminder_id])
        return None

    @_write_user_state(["_reminders"])
    def snooze_reminder(self, user_id: str, reminder_id: str, days: int = 3) -> Optional[ReminderResponse]:
        user_rem = self._reminders.get(user_id, {})
        if reminder_id in user_rem:
            rem = user_rem[reminder_id]
            curr_due = rem.get("due_date") or datetime.now(timezone.utc)
            new_due = curr_due + timedelta(days=days)
            rem["due_date"] = new_due
            rem["status"] = "snoozed"
            rem["is_overdue"] = False
            return ReminderResponse(**rem)
        return None

    @_write_user_state(["_reminders"])
    def cancel_reminder(self, user_id: str, reminder_id: str) -> bool:
        user_rem = self._reminders.get(user_id, {})
        if reminder_id in user_rem:
            del user_rem[reminder_id]
            return True
        return False

    # --- Data Sources (Multi-Account) ---

    @_read_user_state("_data_sources")
    def get_data_sources(self, user_id: str) -> List[DataSourceItem]:
        return [DataSourceItem(**s) for s in self._data_sources.get(user_id, {}).values()]

    @_write_user_state(["_data_sources"])
    def create_data_source(self, user_id: str, data: DataSourceCreate) -> DataSourceItem:
        sid = f"src_{uuid.uuid4().hex[:8]}"
        item = {
            "id": sid,
            "user_id": user_id,
            "name": data.name,
            "nickname": data.nickname,
            "source_type": data.source_type,
            "status": "connected",
            "last_sync": datetime.now(timezone.utc),
            "imported_txn_count": 0,
            "permission_granted": True
        }
        if user_id not in self._data_sources:
            self._data_sources[user_id] = {}
        self._data_sources[user_id][sid] = item
        return DataSourceItem(**item)

    @_write_user_state(["_data_sources"])
    def sync_data_source(self, user_id: str, source_id: str) -> Optional[DataSourceItem]:
        sources = self._data_sources.get(user_id, {})
        if source_id in sources:
            sources[source_id]["last_sync"] = datetime.now(timezone.utc)
            sources[source_id]["imported_txn_count"] += 1
            return DataSourceItem(**sources[source_id])
        return None

    # --- Personal Money Goals ---

    @_read_user_state("_money_goals")
    def get_money_goals(self, user_id: str) -> List[MoneyGoalResponse]:
        return [MoneyGoalResponse(**g) for g in self._money_goals.get(user_id, {}).values()]

    @_write_user_state(["_money_goals"])
    def create_money_goal(self, user_id: str, data: MoneyGoalCreate) -> MoneyGoalResponse:
        gid = f"goal_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        item = {
            "id": gid,
            "user_id": user_id,
            "title": data.title,
            "target_amount": data.target_amount,
            "current_amount": 0.0,
            "progress_percentage": 0.0,
            "goal_type": data.goal_type,
            "target_date": data.target_date,
            "is_completed": False,
            "notes": data.notes,
            "created_at": now
        }
        if user_id not in self._money_goals:
            self._money_goals[user_id] = {}
        self._money_goals[user_id][gid] = item
        return MoneyGoalResponse(**item)

    @_write_user_state(["_money_goals"])
    def update_money_goal(self, user_id: str, goal_id: str, data: MoneyGoalUpdate) -> Optional[MoneyGoalResponse]:
        goals = self._money_goals.get(user_id, {})
        if goal_id not in goals:
            return None
        goal = goals[goal_id]
        if data.title is not None:
            goal["title"] = data.title
        if data.target_amount is not None:
            goal["target_amount"] = data.target_amount
        if data.current_amount is not None:
            goal["current_amount"] = data.current_amount
        if data.target_date is not None:
            goal["target_date"] = data.target_date
        if data.is_completed is not None:
            goal["is_completed"] = data.is_completed
        if data.notes is not None:
            goal["notes"] = data.notes

        target = goal.get("target_amount") or 1.0
        current = goal.get("current_amount") or 0.0
        goal["progress_percentage"] = min(100.0, round((current / target) * 100.0, 1)) if target > 0 else 0.0
        return MoneyGoalResponse(**goal)

    @_write_user_state(["_money_goals"])
    def delete_money_goal(self, user_id: str, goal_id: str) -> bool:
        goals = self._money_goals.get(user_id, {})
        if goal_id in goals:
            del goals[goal_id]
            return True
        return False

    # --- HisabPay Circles (Shared Relationships) ---

    @_read_user_state("_circles")
    def get_circles(self, user_id: str) -> List[CircleResponse]:
        return [CircleResponse(**c) for c in self._circles.get(user_id, {}).values()]

    @_read_user_state("_circles")
    def get_circle(self, user_id: str, circle_id: str) -> Optional[CircleResponse]:
        circles = self._circles.get(user_id, {})
        if circle_id in circles:
            return CircleResponse(**circles[circle_id])
        return None

    @_write_user_state(["_circles"])
    def create_circle(self, user_id: str, data: CircleCreate) -> CircleResponse:
        cid = f"circle_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        item = {
            "id": cid,
            "name": data.name,
            "description": data.description,
            "creator_id": user_id,
            "member_ids": list(set([user_id] + data.member_ids)),
            "created_at": now,
            "transaction_count": 0,
            "total_volume": 0.0,
            "transactions": []
        }
        if user_id not in self._circles:
            self._circles[user_id] = {}
        self._circles[user_id][cid] = item
        return CircleResponse(**item)

    @_write_user_state(["_contacts", "_circles"], ["_circles"])
    def create_circle_transaction(self, user_id: str, circle_id: str, data: CircleTransactionCreate) -> Optional[CircleTransactionResponse]:
        circles = self._circles.get(user_id, {})
        if circle_id not in circles:
            return None
        circle = circles[circle_id]
        tx_id = f"ctxn_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        to_name = "Circle Members"
        if data.to_contact_id:
            c = self.get_contact(user_id, data.to_contact_id)
            if c:
                to_name = c.name

        tx = {
            "id": tx_id,
            "circle_id": circle_id,
            "from_user_id": user_id,
            "from_user_name": "You",
            "to_user_id": data.to_contact_id,
            "to_user_name": to_name,
            "amount": data.amount,
            "currency": data.currency,
            "description": data.description,
            "status": "pending",
            "is_disputed": False,
            "dispute_reason": None,
            "created_at": now
        }
        circle["transactions"].insert(0, tx)
        circle["transaction_count"] += 1
        circle["total_volume"] += data.amount
        return CircleTransactionResponse(**tx)

    @_write_user_state(["_circles"])
    def confirm_circle_transaction(self, user_id: str, circle_id: str, txn_id: str) -> bool:
        circles = self._circles.get(user_id, {})
        if circle_id in circles:
            for t in circles[circle_id]["transactions"]:
                if t["id"] == txn_id:
                    t["status"] = "confirmed"
                    t["is_disputed"] = False
                    return True
        return False

    @_write_user_state(["_circles"])
    def dispute_circle_transaction(self, user_id: str, circle_id: str, txn_id: str, reason: str) -> bool:
        circles = self._circles.get(user_id, {})
        if circle_id in circles:
            for t in circles[circle_id]["transactions"]:
                if t["id"] == txn_id:
                    t["status"] = "disputed"
                    t["is_disputed"] = True
                    t["dispute_reason"] = reason
                    return True
        return False

    # --- Receipt Scanning Storage ---

    @_write_user_state(["_receipts"])
    def save_receipt(self, user_id: str, receipt_data: dict) -> dict:
        rid = f"rec_{uuid.uuid4().hex[:8]}"
        receipt_data["id"] = rid
        receipt_data["user_id"] = user_id
        receipt_data["created_at"] = datetime.now(timezone.utc).isoformat()
        if user_id not in self._receipts:
            self._receipts[user_id] = {}
        self._receipts[user_id][rid] = receipt_data
        return receipt_data

    @_read_user_state("_receipts")
    def get_receipts(self, user_id: str) -> List[dict]:
        return list(self._receipts.get(user_id, {}).values())

    # --- Seed Demo Data ---

    @_persist_user_state
    def seed_demo_data(self, user_id: str) -> Dict[str, Any]:
        raise RuntimeError("Demo data seeding is disabled.")

    @_persist_user_state
    def reset_user_data(self, user_id: str) -> dict:
        """Clear all financial records for a user account."""
        self._invalidate_user_cache(user_id)
        self._contacts[user_id] = {}
        self._transactions[user_id] = {}
        self._groups[user_id] = {}
        self._reminders[user_id] = {}
        self._data_sources[user_id] = {}
        self._money_goals[user_id] = {}
        self._circles[user_id] = {}
        self._receipts[user_id] = {}
        self._budgets[user_id] = {}
        self._subscriptions[user_id] = {}
        self._emis[user_id] = {}
        return {"status": "success", "message": "All user financial records cleared."}

    # --- Monthly Budget Planner ---

    @_read_user_state("_budgets", "_transactions")
    def get_budgets(self, user_id: str, month: Optional[int] = None, year: Optional[int] = None) -> List[BudgetResponse]:
        now = datetime.now(timezone.utc)
        target_m = month or now.month
        target_y = year or now.year
        txns = self._transactions.get(user_id, {}).values()
        spent_by_cat: Dict[str, float] = {}
        for t in txns:
            if t.get("direction") != "outgoing" or t.get("status") in {"reversed", "duplicate", "rejected"}:
                continue
            dt_val = t.get("transaction_date")
            if isinstance(dt_val, str):
                try:
                    dt_val = datetime.fromisoformat(dt_val.replace("Z", "+00:00"))
                except Exception:
                    dt_val = None
            if dt_val and dt_val.month == target_m and dt_val.year == target_y:
                cat = (t.get("category") or "General").strip().lower()
                spent_by_cat[cat] = spent_by_cat.get(cat, 0.0) + float(t.get("amount", 0.0))

        results: List[BudgetResponse] = []
        for b in self._budgets.get(user_id, {}).values():
            if b.get("month") == target_m and b.get("year") == target_y:
                cat_key = b["category"].strip().lower()
                spent = round(spent_by_cat.get(cat_key, 0.0), 2)
                limit_val = float(b["monthly_limit"])
                remaining = round(limit_val - spent, 2)
                pct = round((spent / limit_val) * 100.0, 1) if limit_val > 0 else 0.0
                results.append(BudgetResponse(
                    **b,
                    spent_amount=spent,
                    remaining_amount=remaining,
                    progress_percentage=min(pct, 999.0),
                    is_over_budget=spent > limit_val,
                ))
        return results

    @_write_user_state(["_budgets", "_transactions"], ["_budgets"])
    def create_or_update_budget(self, user_id: str, data: BudgetCreate) -> BudgetResponse:
        now = datetime.now(timezone.utc)
        target_m = data.month or now.month
        target_y = data.year or now.year
        if user_id not in self._budgets:
            self._budgets[user_id] = {}
        existing_id = None
        for bid, b in self._budgets[user_id].items():
            if b["category"].strip().lower() == data.category.strip().lower() and b["month"] == target_m and b["year"] == target_y:
                existing_id = bid
                break
        bid = existing_id or f"bud_{uuid.uuid4().hex[:8]}"
        item = {
            "id": bid,
            "user_id": user_id,
            "category": data.category.strip(),
            "monthly_limit": data.monthly_limit,
            "month": target_m,
            "year": target_y,
            "currency": data.currency,
            "created_at": self._budgets[user_id][bid]["created_at"] if existing_id else now,
        }
        self._budgets[user_id][bid] = item
        for b_resp in self.get_budgets(user_id, target_m, target_y):
            if b_resp.id == bid:
                return b_resp
        return BudgetResponse(**item)

    @_write_user_state(["_budgets"])
    def delete_budget(self, user_id: str, budget_id: str) -> bool:
        user_budgets = self._budgets.get(user_id, {})
        if budget_id in user_budgets:
            del user_budgets[budget_id]
            return True
        return False

    # --- Subscription & Recurring Payment Tracker ---

    @_read_user_state("_subscriptions")
    def get_subscriptions(self, user_id: str) -> List[SubscriptionResponse]:
        return [SubscriptionResponse(**s) for s in self._subscriptions.get(user_id, {}).values()]

    @_write_user_state(["_subscriptions"])
    def create_subscription(self, user_id: str, data: SubscriptionCreate) -> SubscriptionResponse:
        sid = f"sub_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        next_dt = data.next_billing_date or (now + timedelta(days=30))
        item = {
            "id": sid,
            "user_id": user_id,
            "name": data.name.strip(),
            "amount": data.amount,
            "billing_cycle": data.billing_cycle,
            "next_billing_date": next_dt,
            "category": data.category,
            "payment_method": data.payment_method,
            "auto_pay": data.auto_pay,
            "status": "active",
            "notes": data.notes,
            "currency": data.currency,
            "created_at": now,
        }
        if user_id not in self._subscriptions:
            self._subscriptions[user_id] = {}
        self._subscriptions[user_id][sid] = item
        return SubscriptionResponse(**item)

    @_write_user_state(["_subscriptions"])
    def mark_subscription_paid(self, user_id: str, sub_id: str) -> Optional[SubscriptionResponse]:
        subs = self._subscriptions.get(user_id, {})
        if sub_id not in subs:
            return None
        sub = subs[sub_id]
        curr_dt = sub.get("next_billing_date") or datetime.now(timezone.utc)
        if isinstance(curr_dt, str):
            try:
                curr_dt = datetime.fromisoformat(curr_dt.replace("Z", "+00:00"))
            except Exception:
                curr_dt = datetime.now(timezone.utc)
        cycle = sub.get("billing_cycle", "monthly")
        days = 7 if cycle == "weekly" else (365 if cycle == "yearly" else 30)
        sub["next_billing_date"] = curr_dt + timedelta(days=days)
        return SubscriptionResponse(**sub)

    @_write_user_state(["_subscriptions"])
    def toggle_subscription_status(self, user_id: str, sub_id: str) -> Optional[SubscriptionResponse]:
        subs = self._subscriptions.get(user_id, {})
        if sub_id not in subs:
            return None
        sub = subs[sub_id]
        sub["status"] = "paused" if sub.get("status") == "active" else "active"
        return SubscriptionResponse(**sub)

    @_write_user_state(["_subscriptions"])
    def delete_subscription(self, user_id: str, sub_id: str) -> bool:
        subs = self._subscriptions.get(user_id, {})
        if sub_id in subs:
            del subs[sub_id]
            return True
        return False

    # --- Loan & EMI Manager ---

    @_read_user_state("_emis")
    def get_emis(self, user_id: str) -> List[EMIResponse]:
        return [EMIResponse(**e) for e in self._emis.get(user_id, {}).values()]

    @_write_user_state(["_emis"])
    def create_emi(self, user_id: str, data: EMICreate) -> EMIResponse:
        eid = f"emi_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        remaining_installments = max(0, data.total_installments - data.paid_installments)
        remaining_amt = round(remaining_installments * data.emi_amount, 2)
        status_val = "completed" if remaining_installments == 0 else "active"
        item = {
            "id": eid,
            "user_id": user_id,
            "title": data.title.strip(),
            "lender_or_person": data.lender_or_person.strip(),
            "principal_amount": data.principal_amount,
            "emi_amount": data.emi_amount,
            "total_installments": data.total_installments,
            "paid_installments": data.paid_installments,
            "remaining_amount": remaining_amt,
            "interest_rate": data.interest_rate,
            "next_due_date": data.next_due_date or (now + timedelta(days=30)),
            "direction": data.direction,
            "currency": data.currency,
            "status": status_val,
            "notes": data.notes,
            "created_at": now,
        }
        if user_id not in self._emis:
            self._emis[user_id] = {}
        self._emis[user_id][eid] = item
        return EMIResponse(**item)

    @_write_user_state(["_emis"])
    def record_emi_payment(self, user_id: str, emi_id: str) -> Optional[EMIResponse]:
        emis = self._emis.get(user_id, {})
        if emi_id not in emis:
            return None
        emi = emis[emi_id]
        if emi["paid_installments"] < emi["total_installments"]:
            emi["paid_installments"] += 1
        remaining_inst = max(0, emi["total_installments"] - emi["paid_installments"])
        emi["remaining_amount"] = round(remaining_inst * emi["emi_amount"], 2)
        emi["status"] = "completed" if remaining_inst == 0 else "active"
        curr_dt = emi.get("next_due_date") or datetime.now(timezone.utc)
        if isinstance(curr_dt, str):
            try:
                curr_dt = datetime.fromisoformat(curr_dt.replace("Z", "+00:00"))
            except Exception:
                curr_dt = datetime.now(timezone.utc)
        emi["next_due_date"] = curr_dt + timedelta(days=30)
        return EMIResponse(**emi)

    @_write_user_state(["_emis"])
    def delete_emi(self, user_id: str, emi_id: str) -> bool:
        emis = self._emis.get(user_id, {})
        if emi_id in emis:
            del emis[emi_id]
            return True
        return False

    @_write_user_state(["_contacts", "_groups"], ["_groups"])
    def add_group_expense(
        self,
        user_id: str,
        group_id: str,
        total_amount: float,
        payer_id: str,
        split_type: str,
        shares: Optional[Dict[str, float]],
        settlements_fn,
    ) -> Optional[dict]:
        """Persist group expense, accumulate member balances, and recompute simplified settlements."""
        user_groups = self._groups.get(user_id, {})
        raw_group = user_groups.get(group_id)
        if not raw_group:
            return None

        members = raw_group.get("member_ids", [])
        if not members:
            raise ValueError("Group has no members.")

        curr = raw_group.get("currency", "INR")
        contact_names: Dict[str, str] = {}
        for m in members:
            c = self.get_contact(user_id, m)
            contact_names[m] = c.name if c else "Member"

        net_balances: Dict[str, float] = {
            m: float(raw_group.get("member_balances", {}).get(m, 0.0)) for m in members
        }

        if split_type == "custom" and shares:
            for m_id, share in shares.items():
                net_balances[m_id] = round(net_balances.get(m_id, 0.0) - float(share), 2)
        else:
            per_person = round(total_amount / len(members), 2)
            for m_id in members:
                net_balances[m_id] = round(net_balances.get(m_id, 0.0) - per_person, 2)

        net_balances[payer_id] = round(net_balances.get(payer_id, 0.0) + total_amount, 2)

        settlements = settlements_fn(net_balances, contact_names, currency=curr)
        raw_group["total_expense"] = round(float(raw_group.get("total_expense", 0.0)) + total_amount, 2)
        raw_group["member_balances"] = net_balances
        raw_group["settlements"] = [s.model_dump() for s in settlements]
        return {
            "total_amount": total_amount,
            "settlements": settlements,
        }

    # --- Data Backup & Restore ---

    @_read_user_state(*_STATE_COLLECTIONS.keys())
    def export_backup(self, user_id: str) -> dict:
        data_out: Dict[str, Any] = {
            "version": "1.0",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "collections": {},
        }
        for attr, col_name in _STATE_COLLECTIONS.items():
            bucket = getattr(self, attr).get(user_id, {})
            data_out["collections"][col_name] = _firestore_value(bucket)
        return data_out

    @_persist_user_state
    def restore_backup(self, user_id: str, payload: dict) -> dict:
        collections = payload.get("collections") if isinstance(payload, dict) else None
        if not isinstance(collections, dict):
            raise ValueError("Invalid backup format: missing 'collections' object.")
        restored_counts: Dict[str, int] = {}
        for attr, col_name in _STATE_COLLECTIONS.items():
            col_data = collections.get(col_name)
            if isinstance(col_data, dict):
                getattr(self, attr)[user_id] = col_data
                restored_counts[col_name] = len(col_data)
        return {"status": "success", "restored": restored_counts}


db = DataStore()
