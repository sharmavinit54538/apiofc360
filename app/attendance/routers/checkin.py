"""Daily Face Attendance check-in controller routes."""

from __future__ import annotations

import base64
import logging
from typing import Annotated, Any, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.schemas.face import CheckInRequest
from app.attendance.schemas.response import AttendanceResponse
from app.attendance.services.checkin_service import AttendanceCheckInService
from app.attendance.utils.biometric_storage import enrich_attendance_with_presigned_urls
from app.attendance.utils.helpers import parse_face_request_with_security
from app.core.exceptions import AppException
from app.core.rbac import reject_super_admin_operational_access
from app.db.database import get_db_session
from app.attendance.services.access_scope import require_attendance_role as get_current_user_claims

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_user_id(claims: dict) -> uuid.UUID:
    return uuid.UUID(claims.get("sub"))


def _get_company_id(claims: dict) -> uuid.UUID:
    company_id_str = claims.get("company_id")
    if not company_id_str:
        raise AppException(
            message="Company context missing in user authentication claims.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return uuid.UUID(str(company_id_str))


async def _handle_checkin_request(
    request: Request,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    db: AsyncSession,
) -> dict:
    """Unified validated handler accepting JSON or multipart/form-data."""
    service = AttendanceCheckInService(db)
    client_ip = request.client.host if request.client else None

    parsed = await parse_face_request_with_security(
        request,
        require_image=True,
        missing_image_message="Face image is required.",
    )

    record = await service.check_in_with_face_base64(
        user_id=user_id,
        company_id=company_id,
        image_base64=parsed["image_base64"],
        location=parsed["location"],
        notes=parsed["notes"],
        device_info=parsed["device_info"],
        ip_address=client_ip,
        idempotency_key=parsed["idempotency_key"],
        work_mode=parsed["work_mode"],
        challenge_token=parsed["challenge_token"],
        require_challenge=True,
    )

    replay_payload = getattr(record, "_idempotent_replay_payload", None)
    if replay_payload is not None and not hasattr(record, "attendance_state"):
        attendance_data = dict(replay_payload)
    else:
        attendance_data = AttendanceResponse.model_validate(record).model_dump(mode="json")
        if replay_payload is not None:
            attendance_data["idempotent_replay"] = True
    attendance_data = enrich_attendance_with_presigned_urls(attendance_data)

    return {
        "success": True,
        "message": "Checked in successfully.",
        "data": attendance_data,
        "error": None,
    }


@router.post(
    "/face/check-in",
    status_code=status.HTTP_201_CREATED,
    summary="Record daily attendance check-in with real face matching (JSON or multipart)",
)
async def ai_face_check_in(
    request: Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Punch daily attendance via AI face biometric recognition."""
    reject_super_admin_operational_access(claims)
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)
    return await _handle_checkin_request(request, user_id, company_id, db)
