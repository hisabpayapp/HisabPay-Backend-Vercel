import base64
import json
import logging
import os
from typing import Optional

from app.core.config import settings

logger = logging.getLogger(__name__)

_firebase_app = None
_firestore_client = None
_firebase_init_error: Optional[str] = None


def _resolve_credentials_path(cred_path: str) -> Optional[str]:
    candidates = [
        cred_path,
        os.path.join("/etc/secrets", os.path.basename(cred_path)),
        os.path.join(os.getcwd(), os.path.basename(cred_path)),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def _parse_service_account_json(raw_value: str) -> dict:
    raw = raw_value.strip()
    if (raw.startswith("'") and raw.endswith("'")) or (raw.startswith('"') and raw.endswith('"')):
        # Unwrap outer quotes only if the unwrapped text starts cleanly as JSON
        unwrapped = raw[1:-1].strip()
        if unwrapped.startswith("{"):
            raw = unwrapped
    if not raw.startswith("{"):
        raw = base64.b64decode(raw).decode("utf-8").strip()
    parsed = json.loads(raw, strict=False)
    if isinstance(parsed, dict) and isinstance(parsed.get("private_key"), str):
        parsed["private_key"] = parsed["private_key"].replace("\\n", "\n")
    return parsed


def get_firebase_admin_app():
    """Return an initialized Firebase Admin app or raise a clear configuration error."""
    global _firebase_app
    if _firebase_app is not None:
        return _firebase_app

    import firebase_admin
    from firebase_admin import credentials

    if firebase_admin._apps:
        _firebase_app = firebase_admin.get_app()
        return _firebase_app

    options = {}
    if settings.FIREBASE_PROJECT_ID:
        options["projectId"] = settings.FIREBASE_PROJECT_ID
    if settings.FIREBASE_STORAGE_BUCKET:
        options["storageBucket"] = settings.FIREBASE_STORAGE_BUCKET

    cred_json = settings.FIREBASE_CREDENTIALS_JSON
    cred_path = settings.FIREBASE_CREDENTIALS_PATH
    if not cred_json and cred_path and cred_path.strip().startswith("{"):
        cred_json = cred_path

    if cred_json:
        try:
            info = _parse_service_account_json(cred_json)
        except Exception as exc:
            raise ValueError(
                "Invalid FIREBASE_CREDENTIALS_JSON format. Provide valid service-account JSON or base64-encoded JSON."
            ) from exc
        credential = credentials.Certificate(info)
        _firebase_app = firebase_admin.initialize_app(credential, options or None)
    elif cred_path:
        resolved = _resolve_credentials_path(cred_path)
        if not resolved:
            raise FileNotFoundError(
                f"Firebase service-account file not found: {cred_path}. "
                "Configure FIREBASE_CREDENTIALS_JSON in Vercel Environment Variables or FIREBASE_CREDENTIALS_PATH locally."
            )
        credential = credentials.Certificate(resolved)
        _firebase_app = firebase_admin.initialize_app(credential, options or None)
    elif settings.ENVIRONMENT.lower() in {"production", "prod"} and (
        os.getenv("K_SERVICE") or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    ):
        _firebase_app = firebase_admin.initialize_app(options=options or None)
    else:
        raise RuntimeError(
            "Firebase Admin credentials are not configured. Set FIREBASE_CREDENTIALS_JSON in Vercel Environment Variables (or FIREBASE_CREDENTIALS_PATH locally)."
        )

    logger.info("Firebase Admin initialized for project %s", settings.FIREBASE_PROJECT_ID or "from credentials")
    return _firebase_app


def init_firebase():
    """Initialize and return Firestore without crashing ASGI startup on misconfiguration."""
    global _firestore_client, _firebase_init_error
    if _firestore_client is not None:
        return _firestore_client
    try:
        from firebase_admin import firestore
        app = get_firebase_admin_app()
        _firestore_client = firestore.client(app=app)
        _firebase_init_error = None
        logger.info("Firestore initialized.")
        return _firestore_client
    except Exception as exc:
        _firebase_init_error = f"{type(exc).__name__}: {exc}"
        logger.exception("Firestore initialization failed.")
        return None


def get_firestore_client():
    return init_firebase()


def is_firebase_active() -> bool:
    return _firestore_client is not None


def get_firebase_init_error() -> Optional[str]:
    return _firebase_init_error
