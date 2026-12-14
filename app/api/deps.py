from typing import Optional

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from app.core.config import settings
from app.core.firebase import get_firebase_admin_app, get_firestore_client
from app.core.security import decode_access_token
from app.services.data_store import db

security = HTTPBearer(auto_error=False)


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> dict:
    """Authenticate Firebase ID tokens; legacy JWTs are accepted only in development."""
    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to continue.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = credentials.credentials
    claims = None
    firebase_error = None

    try:
        import firebase_admin.auth as firebase_auth

        app = get_firebase_admin_app()
        # Local RS256 verification using cached Firebase certs avoids an extra network call per request.
        claims = firebase_auth.verify_id_token(token, app=app)
    except Exception as exc:
        firebase_error = exc

    if claims:
        uid = claims.get("uid") or claims.get("sub")
        if not uid:
            raise HTTPException(status_code=401, detail="Your session could not be verified. Please sign in again.")

        firestore_client = get_firestore_client()
        if firestore_client is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Service is temporarily unavailable. Please try again in a moment.",
            )

        user = db.get_user_by_id(uid)
        if user is None:
            email = (claims.get("email") or "").strip().lower()
            display_name = (
                claims.get("name")
                or (email.split("@")[0] if email else None)
                or "HisabPay User"
            )
            user = db.create_user({
                "uid": uid,
                "email": email,
                "name": display_name,
                "phone": claims.get("phone_number"),
            })
        else:
            missing_fields = {}
            email = (claims.get("email") or "").strip().lower()
            name = claims.get("name")
            phone = claims.get("phone_number")
            if not user.get("email") and email:
                missing_fields["email"] = email
            if not user.get("name") and name:
                missing_fields["name"] = name
            if not user.get("phone") and phone:
                missing_fields["phone"] = phone
            if missing_fields:
                user = db.update_user(uid, missing_fields) or {**user, **missing_fields}
        return user

    if settings.ENVIRONMENT.lower() not in {"production", "prod"}:
        payload = decode_access_token(token)
        if payload:
            uid = payload.get("sub") or payload.get("uid")
            legacy_user = db.get_user_by_id(uid) if uid else None
            if legacy_user:
                return legacy_user

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Your session has expired. Please sign in again."
        if firebase_error is None
        else "Could not verify your account session. Please sign in again.",
        headers={"WWW-Authenticate": "Bearer"},
    )
