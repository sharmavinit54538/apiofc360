"""Helpers for Face Attendance biometric storage and audit logs."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.utils.biometric_storage import (
    save_biometric_image_base64,
    save_biometric_image_file,
    BiometricStorageError,
)
from app.models.user import User
from app.models.audit_log import AuditLog


async def save_face_image(file: UploadFile, prefix: str = "face") -> str:
    """Saves the uploaded face image to secure biometric storage.
    
    Args:
        file: UploadFile from multipart/form-data
        prefix: Object key prefix (checkin, checkout, enroll, break_start, break_end)
        
    Returns:
        Object key in biometric storage (not a public URL)
        
    Raises:
        HTTPException: If image validation fails or storage is unavailable
    """
    filename = file.filename or "face.jpg"
    file_obj = file.file
    
    try:
        result = await save_biometric_image_file(
            file_obj=file_obj,
            prefix=prefix,
            filename=filename,
        )
        return result["object_key"]
    except HTTPException:
        raise
    except BiometricStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "STORAGE_ERROR", "message": f"Biometric storage error: {exc}"},
        )


async def save_base64_image(image_base64: str, prefix: str = "face") -> str:
    """Saves a base64 encoded biometric image to secure object storage.
    
    Args:
        image_base64: Base64 encoded image (raw or data URI)
        prefix: Object key prefix (checkin, checkout, enroll, break_start, break_end)
        
    Returns:
        Object key in biometric storage (not a public URL)
        
    Raises:
        HTTPException: If image cannot be decoded, validated, or stored
    """
    try:
        result = await save_biometric_image_base64(
            image_base64=image_base64,
            prefix=prefix,
        )
        return result["object_key"]
    except HTTPException:
        raise
    except BiometricStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "STORAGE_ERROR", "message": f"Biometric storage error: {exc}"},
        )


def _parse_finite_optional_float(value: Any, field_name: str, *, required: bool = False) -> Optional[float]:
    import math
    from fastapi import HTTPException, status

    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "INVALID_LOCATION",
                    "message": f"Location field '{field_name}' is required.",
                },
            )
        return None
    if isinstance(value, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' cannot be a boolean.",
            },
        )
    try:
        parsed = float(value)
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' must be a valid finite number.",
            },
        )
    if not math.isfinite(parsed):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' must be finite.",
            },
        )
    return parsed


def _validate_location_payload(raw_location: Any) -> Optional[dict[str, Any]]:
    from fastapi import HTTPException, status

    if raw_location is None:
        return None
    if not isinstance(raw_location, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": "Location payload must be a JSON object.",
            },
        )
    sanitized = dict(raw_location)
    has_lat = "latitude" in raw_location or "lat" in raw_location
    has_lng = "longitude" in raw_location or "lng" in raw_location
    lat_raw = raw_location["latitude"] if "latitude" in raw_location else raw_location.get("lat")
    lng_raw = raw_location["longitude"] if "longitude" in raw_location else raw_location.get("lng")

    if has_lat and not has_lng or has_lng and not has_lat:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": "Both latitude and longitude are required when location is supplied.",
            },
        )
    if has_lat and has_lng:
        sanitized["latitude"] = _parse_finite_optional_float(lat_raw, "latitude", required=True)
        sanitized["longitude"] = _parse_finite_optional_float(lng_raw, "longitude", required=True)
    if "accuracy" in raw_location:
        sanitized["accuracy"] = _parse_finite_optional_float(raw_location.get("accuracy"), "accuracy")
    return sanitized


async def write_audit_log(
    db: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    ip_address: Optional[str],
    details: str,
    company_id: Optional[uuid.UUID] = None,
    strict: bool = False,
) -> None:
    """Writes a row into the audit_logs database table safely or raises when strict."""
    import logging

    logger = logging.getLogger(__name__)
    try:
        user = await db.get(User, user_id) if user_id is not None else None
        email = user.email if user else None
        cid = company_id or (getattr(user, "company_id", None) if user else None)
        log = AuditLog(
            id=uuid.uuid4(),
            user_id=user_id,
            company_id=cid,
            action=action,
            email=email,
            ip_address=ip_address,
            user_agent="HRMS Face Attendance Module",
            details=details,
            created_at=datetime.now(timezone.utc),
        )
        db.add(log)
        await db.flush()
    except Exception as exc:
        logger.warning("Failed to write attendance audit log (%s): %s", action, exc)
        if strict:
            raise


async def parse_face_request_with_security(
    request: Request,
    require_image: bool = True,
    missing_image_message: str = "Face image is required.",
) -> dict[str, Any]:
    """Unified validated parser returning image, location, notes, device_info, challenge_token, idempotency_key, work_mode."""
    import base64
    from fastapi import HTTPException, status
    from app.core.config import settings

    max_b64_bytes = int(getattr(settings, "ATTENDANCE_MAX_IMAGE_BASE64_BYTES", 8_000_000))
    content_length_raw = request.headers.get("content-length")
    if content_length_raw:
        try:
            content_length = int(content_length_raw)
        except ValueError:
            content_length = 0
        if content_length > max_b64_bytes + 512_000:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={
                    "code": "PAYLOAD_TOO_LARGE",
                    "message": "Request payload exceeds maximum allowed size.",
                },
            )

    content_type = request.headers.get("content-type", "").lower()
    header_idem = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-idempotency-key")
    )

    image_b64: Optional[str] = None
    location_dict: Optional[dict[str, Any]] = None
    notes: Optional[str] = None
    device_info: Optional[str] = None
    challenge_token: Optional[str] = None
    idempotency_key: Optional[str] = header_idem
    work_mode: Optional[str] = None

    if "multipart/form-data" in content_type:
        form = await request.form()
        file_obj = form.get("file")
        if not file_obj or not hasattr(file_obj, "read"):
            raw_b64_field = form.get("image_base64")
            if isinstance(raw_b64_field, str) and raw_b64_field.strip():
                image_b64 = raw_b64_field
            elif require_image:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"code": "FACE_QUALITY_LOW", "message": missing_image_message},
                )
        else:
            filename = getattr(file_obj, "filename", "") or ""
            ext = filename.split(".")[-1].lower() if "." in filename else ""
            from app.attendance.services.validation_service import ALLOWED_EXTENSIONS, MAX_FILE_SIZE
            if ext and ext not in ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "FACE_QUALITY_LOW",
                        "message": f"Invalid file format '.{ext}'. Allowed types: {', '.join(ALLOWED_EXTENSIONS)}",
                    },
                )
            file_bytes = await file_obj.read()
            if len(file_bytes) > MAX_FILE_SIZE:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail={
                        "code": "PAYLOAD_TOO_LARGE",
                        "message": f"File is too large ({len(file_bytes) / (1024*1024):.2f}MB). Maximum allowed is 10MB.",
                    },
                )
            image_b64 = base64.b64encode(file_bytes).decode("utf-8")

        lat = form.get("latitude")
        lng = form.get("longitude")
        acc = form.get("accuracy")
        if lat is not None or lng is not None:
            location_dict = {
                "latitude": _parse_finite_optional_float(lat, "latitude", required=True),
                "longitude": _parse_finite_optional_float(lng, "longitude", required=True),
                "accuracy": _parse_finite_optional_float(acc, "accuracy"),
            }
        notes_raw = form.get("notes")
        notes = str(notes_raw) if notes_raw is not None else None
        dev_raw = form.get("device_info")
        device_info = str(dev_raw) if dev_raw is not None else None
        ct_raw = form.get("challenge_token")
        challenge_token = str(ct_raw) if ct_raw is not None else None
        idem_raw = form.get("idempotency_key")
        if idempotency_key is None and idem_raw is not None:
            idempotency_key = str(idem_raw)
        wm_raw = form.get("work_mode")
        work_mode = str(wm_raw) if wm_raw is not None else None
    else:
        raw_bytes = await request.body()
        if len(raw_bytes) > max_b64_bytes + 512_000:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail={
                    "code": "PAYLOAD_TOO_LARGE",
                    "message": "Request payload exceeds maximum allowed size.",
                },
            )
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"code": "BAD_REQUEST", "message": "Invalid JSON request payload."},
            )
        if not isinstance(body, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_PAYLOAD", "message": "Request body must be a JSON object."},
            )
        raw_image_val = body.get("image_base64")
        if raw_image_val is not None and not isinstance(raw_image_val, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_IMAGE", "message": "image_base64 must be a string."},
            )
        image_b64 = raw_image_val
        location_dict = _validate_location_payload(body.get("location"))
        raw_notes = body.get("notes")
        if raw_notes is not None and not isinstance(raw_notes, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_PAYLOAD", "message": "notes must be a string."},
            )
        notes = raw_notes
        raw_dev = body.get("device_info")
        if raw_dev is not None and not isinstance(raw_dev, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_PAYLOAD", "message": "device_info must be a string."},
            )
        device_info = raw_dev
        raw_ct = body.get("challenge_token")
        if raw_ct is not None and not isinstance(raw_ct, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_PAYLOAD", "message": "challenge_token must be a string."},
            )
        challenge_token = raw_ct
        if idempotency_key is None and body.get("idempotency_key") is not None:
            if not isinstance(body.get("idempotency_key"), str):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail={"code": "INVALID_IDEMPOTENCY_KEY", "message": "idempotency_key must be a string."},
                )
            idempotency_key = body.get("idempotency_key")
        raw_wm = body.get("work_mode")
        if raw_wm is not None and not isinstance(raw_wm, str):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "INVALID_PAYLOAD", "message": "work_mode must be a string."},
            )
        work_mode = raw_wm

    if image_b64 is not None and len(image_b64.encode("utf-8")) > max_b64_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail={
                "code": "PAYLOAD_TOO_LARGE",
                "message": "Base64 face image exceeds maximum allowed size.",
            },
        )

    if require_image and not image_b64:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "FACE_QUALITY_LOW", "message": missing_image_message},
        )

    return {
        "image_base64": image_b64,
        "location": location_dict,
        "notes": notes,
        "device_info": device_info,
        "challenge_token": challenge_token,
        "idempotency_key": idempotency_key,
        "work_mode": work_mode,
    }


async def parse_face_request(
    request: Request,
    require_image: bool = True,
    missing_image_message: str = "Face image is required.",
) -> tuple[Optional[str], Optional[dict[str, Any]], Optional[str], Optional[str]]:
    """Backwards-compatible tuple wrapper over ``parse_face_request_with_security``."""
    parsed = await parse_face_request_with_security(
        request,
        require_image=require_image,
        missing_image_message=missing_image_message,
    )
    return (
        parsed["image_base64"],
        parsed["location"],
        parsed["notes"],
        parsed["device_info"],
    )