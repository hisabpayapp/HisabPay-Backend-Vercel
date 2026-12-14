from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import get_current_user
from app.models.detection_schemas import (
    DetectionEventRecord,
    DetectionEventSubmit,
    DetectionEventsPageResponse,
    DetectionProcessingStatus,
    DetectionReviewRequest,
    DetectionSettingsModel,
    DetectionSettingsUpdate,
    DetectionStatusResponse,
)
from app.services.detection_store import detection_store

router = APIRouter(prefix="/v1/detection", tags=["Android Notification Detection"])


@router.post("/events", response_model=DetectionEventRecord, status_code=status.HTTP_201_CREATED)
def submit_detection_event(
    payload: DetectionEventSubmit,
    current_user: dict = Depends(get_current_user),
):
    """
    Receive an Android notification detection event, verify authenticated user,
    run server-side filter/validation/dedup, and persist idempotently to Firestore.
    """
    uid = current_user["uid"]
    try:
        return detection_store.submit_event(uid, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/status", response_model=DetectionStatusResponse)
def get_detection_status(current_user: dict = Depends(get_current_user)):
    """Return listener telemetry, aggregate detection counters, and settings."""
    return detection_store.get_status(current_user["uid"])


@router.get("/events", response_model=DetectionEventsPageResponse)
def list_detection_events(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    source_application: Optional[str] = Query(None),
    processing_status: Optional[DetectionProcessingStatus] = Query(None),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Paginated & filtered notification detection history scoped to current user."""
    return detection_store.list_events(
        uid=current_user["uid"],
        page=page,
        page_size=page_size,
        source_application=source_application,
        processing_status=processing_status,
        date_from=date_from,
        date_to=date_to,
    )


@router.post("/events/{event_id}/retry", response_model=DetectionEventRecord)
def retry_detection_event(
    event_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Re-run classification, validation, and deduplication for a queued/failed event."""
    result = detection_store.retry_event(current_user["uid"], event_id)
    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Detection event not found.")
    return result


@router.post("/events/{event_id}/review", response_model=DetectionEventRecord)
def review_detection_event(
    event_id: str,
    payload: DetectionReviewRequest,
    current_user: dict = Depends(get_current_user),
):
    """Confirm, edit, reject, or link a pending/medium-confidence notification event."""
    try:
        result = detection_store.review_event(current_user["uid"], event_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

    if not result:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Detection event not found.")
    return result


@router.get("/settings", response_model=DetectionSettingsModel)
def get_detection_settings(current_user: dict = Depends(get_current_user)):
    return detection_store.get_settings(current_user["uid"])


@router.patch("/settings", response_model=DetectionSettingsModel)
def update_detection_settings(
    payload: DetectionSettingsUpdate,
    current_user: dict = Depends(get_current_user),
):
    return detection_store.update_settings(current_user["uid"], payload)
