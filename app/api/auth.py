from datetime import datetime, timezone
import random
from fastapi import APIRouter, HTTPException, status, Depends
from app.models.schemas import (
    UserCreate,
    UserLogin,
    TokenResponse,
    UserResponse,
    UserProfileUpdate,
    GoogleAuthRequest,
    PhoneOtpRequest,
    PhoneOtpVerifyRequest,
)
from app.core.security import hash_password, verify_password, create_access_token
from app.services.data_store import db
from app.api.deps import get_current_user
from app.core.config import settings

router = APIRouter(prefix="/auth", tags=["Authentication"])
_PENDING_OTPS: dict = {}

@router.post("/register", response_model=TokenResponse)
def register(user_in: UserCreate):
    if settings.ENVIRONMENT.lower() in {"production", "prod"}:
        raise HTTPException(status_code=410, detail="Register in the HisabPay app using Firebase Authentication, then call /api/auth/sync.")
    existing = db.get_user_by_email(user_in.email)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email address already exists."
        )

    now = datetime.now(timezone.utc)
    hashed_pwd = hash_password(user_in.password)
    user_data = {
        "email": user_in.email,
        "name": user_in.name,
        "phone": user_in.phone,
        "hashed_password": hashed_pwd,
        "created_at": now
    }
    user = db.create_user(user_data)
    token = create_access_token({"sub": user["uid"], "email": user["email"], "name": user["name"]})

    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse(
            uid=user["uid"],
            email=user["email"],
            name=user["name"],
            phone=user.get("phone"),
            created_at=now
        )
    )

@router.post("/login", response_model=TokenResponse)
def login(user_in: UserLogin):
    if settings.ENVIRONMENT.lower() in {"production", "prod"}:
        raise HTTPException(status_code=410, detail="Sign in using Firebase Authentication in the HisabPay app and send its ID token.")
    user = db.get_user_by_email(user_in.email)
    if not user or not verify_password(user_in.password, user.get("hashed_password", "")):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password."
        )

    token = create_access_token({"sub": user["uid"], "email": user["email"], "name": user["name"]})
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse(
            uid=user["uid"],
            email=user["email"],
            name=user["name"],
            phone=user.get("phone"),
            created_at=user.get("created_at", datetime.now(timezone.utc))
        )
    )

@router.get("/me", response_model=UserResponse)
def get_me(current_user: dict = Depends(get_current_user)):
    return UserResponse(
        uid=current_user["uid"],
        email=current_user["email"],
        name=current_user["name"],
        phone=current_user.get("phone"),
        created_at=current_user.get("created_at", datetime.now(timezone.utc))
    )

@router.post("/reset-data")
def reset_data(current_user: dict = Depends(get_current_user)):
    """Delete all contacts, transactions, groups, and reminders for the current user."""
    return db.reset_user_data(current_user["uid"])


@router.post("/sync", response_model=UserResponse)
def sync_firebase_profile(current_user: dict = Depends(get_current_user)):
    """Create/refresh the backend profile for an already authenticated Firebase user."""
    return UserResponse(
        uid=current_user["uid"],
        email=current_user.get("email", ""),
        name=current_user.get("name", "HisabPay User"),
        phone=current_user.get("phone"),
        created_at=current_user.get("created_at", datetime.now(timezone.utc))
    )


@router.put("/profile", response_model=UserResponse)
def update_profile(
    payload: UserProfileUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update editable user profile fields (name, phone)."""
    updates = {}
    if payload.name is not None and payload.name.strip():
        updates["name"] = payload.name.strip()
    if payload.phone is not None:
        updates["phone"] = payload.phone.strip() or None
    updated = db.update_user(current_user["uid"], updates) or {**current_user, **updates}
    return UserResponse(
        uid=updated["uid"],
        email=updated.get("email", current_user.get("email", "")),
        name=updated.get("name", current_user.get("name", "HisabPay User")),
        phone=updated.get("phone"),
        created_at=updated.get("created_at", datetime.now(timezone.utc)),
    )


@router.get("/backup")
def export_backup(current_user: dict = Depends(get_current_user)):
    """Export all user financial collections as a portable JSON backup."""
    return db.export_backup(current_user["uid"])


@router.post("/restore")
def restore_backup(
    payload: dict,
    current_user: dict = Depends(get_current_user),
):
    """Restore user financial collections from a JSON backup."""
    try:
        return db.restore_backup(current_user["uid"], payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/google", response_model=TokenResponse)
def google_login(payload: GoogleAuthRequest):
    """Sign in or register using a Google account email (dev/local only; prod uses Firebase ID tokens via /sync)."""
    if settings.ENVIRONMENT.lower() in {"production", "prod"}:
        raise HTTPException(
            status_code=410,
            detail="Sign in using Firebase Google Authentication in the HisabPay app and send its ID token to /api/auth/sync.",
        )
    email_clean = payload.email.strip().lower()
    if "@" not in email_clean:
        raise HTTPException(status_code=400, detail="Valid Google email is required.")

    user = db.get_user_by_email(email_clean)
    now = datetime.now(timezone.utc)
    if not user:
        display_name = (payload.name or email_clean.split("@")[0]).strip()
        user = db.create_user({
            "email": email_clean,
            "name": display_name,
            "phone": None,
            "google_id": payload.google_id,
            "created_at": now,
        })

    token = create_access_token({"sub": user["uid"], "email": user["email"], "name": user["name"]})
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse(
            uid=user["uid"],
            email=user["email"],
            name=user["name"],
            phone=user.get("phone"),
            created_at=user.get("created_at", now),
        ),
    )


@router.post("/phone/send-otp")
def send_phone_otp(payload: PhoneOtpRequest):
    """Generate a 6-digit verification OTP for mobile number login (dev/local only)."""
    if settings.ENVIRONMENT.lower() in {"production", "prod"}:
        raise HTTPException(
            status_code=410,
            detail="Sign in using Firebase Phone Authentication in the HisabPay app and send its ID token to /api/auth/sync.",
        )
    digits = "".join(ch for ch in payload.phone if ch.isdigit())
    if len(digits) < 10:
        raise HTTPException(status_code=400, detail="Enter a valid 10-digit mobile number.")
    otp = f"{random.randint(100000, 999999)}"
    _PENDING_OTPS[digits[-10:]] = {"otp": otp, "attempts": 0}
    return {
        "status": "sent",
        "message": "OTP generated for mobile login.",
        "dev_otp": otp,
    }


@router.post("/phone/verify-otp", response_model=TokenResponse)
def verify_phone_otp(payload: PhoneOtpVerifyRequest):
    """Verify mobile OTP and sign in or create user account (dev/local only)."""
    if settings.ENVIRONMENT.lower() in {"production", "prod"}:
        raise HTTPException(
            status_code=410,
            detail="Sign in using Firebase Phone Authentication in the HisabPay app and send its ID token to /api/auth/sync.",
        )
    digits = "".join(ch for ch in payload.phone if ch.isdigit())
    if len(digits) < 10:
        raise HTTPException(status_code=400, detail="Enter a valid 10-digit mobile number.")
    key = digits[-10:]
    entry = _PENDING_OTPS.get(key)
    if not entry:
        raise HTTPException(status_code=401, detail="Invalid or expired OTP.")
    if payload.otp.strip() != entry["otp"]:
        entry["attempts"] += 1
        if entry["attempts"] >= 5:
            _PENDING_OTPS.pop(key, None)
            raise HTTPException(status_code=429, detail="Too many failed OTP attempts. Request a new OTP.")
        raise HTTPException(status_code=401, detail="Invalid or expired OTP.")
    _PENDING_OTPS.pop(key, None)

    now = datetime.now(timezone.utc)
    user = db.get_user_by_phone(payload.phone)
    if not user:
        display_name = (payload.name or f"User {key[-4:]}").strip()
        user = db.create_user({
            "email": f"mobile_{key}@hisabpay.local",
            "name": display_name,
            "phone": payload.phone.strip(),
            "phone_digits": digits,
            "created_at": now,
        })

    token = create_access_token({"sub": user["uid"], "email": user["email"], "name": user["name"]})
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user=UserResponse(
            uid=user["uid"],
            email=user["email"],
            name=user["name"],
            phone=user.get("phone"),
            created_at=user.get("created_at", now),
        ),
    )
