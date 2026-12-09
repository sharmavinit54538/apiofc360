"""Face Attendance enrollment and status controller routes."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.rbac import reject_super_admin_operational_access, require_tenant_hr_admin
from app.db.database import get_db_session
from app.attendance.services.access_scope import require_attendance_role as get_current_user_claims
from app.models.employee import Employee
from app.models.user import User
from app.attendance.repositories.attendance_repository import AttendanceRepository
from app.attendance.schemas.face import FaceChallengeRequest, FaceEnrollRequest, FaceStatusResponse
from app.attendance.services.face_service import FaceRecognitionService
from app.attendance.services.validation_service import AttendanceValidationService
from app.attendance.utils.biometric_crypto import encrypt_face_embedding
from app.attendance.utils.helpers import write_audit_log
from app.attendance.utils.biometric_storage import save_biometric_image_base64

logger = logging.getLogger(__name__)

router = APIRouter()


def _get_user_id(claims: dict) -> uuid.UUID:
    return uuid.UUID(claims.get("sub"))


def _get_company_id(claims: dict) -> uuid.UUID:
    cid = claims.get("company_id")
    if not cid:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "MISSING_TENANT_CONTEXT", "message": "Company context missing in authentication claims."},
        )
    return uuid.UUID(str(cid))


@router.get(
    "/face-status",
    status_code=status.HTTP_200_OK,
    summary="Check if current employee face is enrolled",
)
@router.get(
    "/face/attendance-status",
    status_code=status.HTTP_200_OK,
    summary="Check if current employee face is enrolled (alias)",
)
async def get_face_status(
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Check whether the authenticated employee has enrolled their face embedding."""
    reject_super_admin_operational_access(claims)
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)
    repo = AttendanceRepository(db)
    employee = await repo.get_employee_by_user_id(user_id)

    if not employee or employee.company_id != company_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "EMPLOYEE_NOT_FOUND", "message": "Employee profile not found for this user account."},
        )

    is_enrolled = bool(getattr(employee, "is_face_enrolled", False) and getattr(employee, "face_embedding", None))
    enrolled_at = getattr(employee, "face_enrolled_at", None)

    return {
        "success": True,
        "message": "Face enrollment status retrieved.",
        "is_enrolled": is_enrolled,
        "enrolled_at": enrolled_at.isoformat() if enrolled_at else None,
        "data": {
            "is_enrolled": is_enrolled,
            "enrolled_at": enrolled_at.isoformat() if enrolled_at else None,
        },
        "error": None,
    }


@router.post(
    "/face/challenge",
    status_code=status.HTTP_200_OK,
    summary="Issue single-use live face verification challenge token",
)
async def issue_face_challenge(
    payload: "FaceChallengeRequest",
    request: Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    from app.attendance.services.attendance_security_service import AttendanceSecurityService
    from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
    from app.core.rbac import reject_super_admin_operational_access

    reject_super_admin_operational_access(claims)
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)

    repo = AttendanceRepository(db)
    employee = await repo.get_employee_by_user_id(user_id)
    company_tz = await get_company_tz(db, str(company_id))
    tz = await get_employee_tz(db, employee, fallback_company_tz=company_tz) if employee else company_tz
    business_date = company_today(tz)
    allow_open_checkout = (payload.operation or "").strip().upper() == "FACE_CHECK_OUT"
    employee = await AttendanceValidationService(repo).validate_employment_eligibility(
        employee,
        company_id,
        business_date=business_date,
        allow_checkout_open_session=allow_open_checkout,
    )

    ip_address = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    data = await AttendanceSecurityService(db).issue_challenge(
        company_id=company_id,
        user_id=user_id,
        employee_id=employee.id,
        operation=payload.operation,
        ip_address=ip_address,
        user_agent=user_agent,
    )
    return {"success": True, "message": "Face verification challenge issued.", "data": data, "error": None}


@router.post(
    "/face-reset/{employee_id}",
    status_code=status.HTTP_200_OK,
    summary="HR/Admin reset or authorize controlled biometric re-enrollment",
)
async def reset_employee_face_biometric(
    employee_id: uuid.UUID,
    request: Request,
    claims: Annotated[dict, Depends(require_tenant_hr_admin)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
    authorize_re_enroll_only: bool = False,
) -> dict:
    """Allows authorized tenant HR/Admin to reset or authorize biometric re-enrollment."""
    hr_user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)
    repo = AttendanceRepository(db)
    employee = await repo.get_employee_by_id_for_update(employee_id, company_id)
    if not employee:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "EMPLOYEE_NOT_FOUND", "message": "Employee not found in this organization."},
        )

    now = datetime.now(timezone.utc)
    meta = dict(getattr(employee, "role_metadata", None) or {})
    if authorize_re_enroll_only:
        meta["face_re_enroll_authorized_until"] = (now + timedelta(hours=24)).isoformat()
        meta["face_re_enroll_authorized_by"] = str(hr_user_id)
        employee.role_metadata = meta
        action_name = "FACE_RE_ENROLL_AUTHORIZED"
        action_label = "re_enroll_authorized"
        msg = "Employee authorized for controlled face re-enrollment."
    else:
        employee.face_embedding = None
        employee.is_face_enrolled = False
        employee.face_enrolled_at = None
        if isinstance(employee.profile_photo_url, str) and employee.profile_photo_url.startswith(("biometric/", "face_attendance/")):
            employee.profile_photo_url = None
        meta.pop("face_re_enroll_authorized_until", None)
        meta["face_reset_at"] = now.isoformat()
        meta["face_reset_by"] = str(hr_user_id)
        employee.role_metadata = meta
        if employee.user_id:
            target_user = await db.get(User, employee.user_id)
            if target_user:
                if hasattr(target_user, "is_face_enrolled"):
                    target_user.is_face_enrolled = False
                if hasattr(target_user, "face_enrolled_at"):
                    target_user.face_enrolled_at = None
        action_name = "FACE_BIOMETRIC_RESET"
        action_label = "reset"
        msg = "Employee face biometric reset successfully. Employee must complete fresh enrollment."

    ip_address = request.client.host if request.client else None
    await write_audit_log(
        db,
        hr_user_id,
        action_name,
        ip_address,
        f"TargetEmployee={employee_id} | Mode={action_label}",
        company_id=company_id,
        strict=True,
    )
    await db.commit()
    return {
        "success": True,
        "message": msg,
        "data": {"employee_id": str(employee_id), "action": action_label, "message": msg},
        "error": None,
    }


@router.post(
    "/face-enroll",
    status_code=status.HTTP_200_OK,
    summary="Register employee face embedding for attendance",
)
async def face_enroll(
    payload: FaceEnrollRequest,
    request: Request,
    claims: Annotated[dict, Depends(get_current_user_claims)],
    db: Annotated[AsyncSession, Depends(get_db_session)],
) -> dict:
    """Enroll employee face biometrics with HR-gated re-enroll, challenge, idempotency, and AES-256."""
    from app.attendance.services.attendance_security_service import (
        AttendanceSecurityService,
        compute_canonical_request_hash,
        hash_image_fingerprint,
    )
    from app.attendance.utils.biometric_crypto import BiometricEncryptionError
    from app.attendance.utils.biometric_storage import delete_biometric_image
    from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
    from app.core.rbac import reject_super_admin_operational_access

    reject_super_admin_operational_access(claims)
    user_id = _get_user_id(claims)
    company_id = _get_company_id(claims)
    ip_address = request.client.host if request.client else None

    repo = AttendanceRepository(db)
    employee = await repo.get_employee_by_user_id(user_id)
    company_tz = await get_company_tz(db, str(company_id))
    tz = await get_employee_tz(db, employee, fallback_company_tz=company_tz) if employee else company_tz
    business_date = company_today(tz)
    employee = await AttendanceValidationService(repo).validate_employment_eligibility(
        employee, company_id, business_date=business_date
    )

    idem_key = (
        request.headers.get("idempotency-key")
        or request.headers.get("x-idempotency-key")
        or payload.idempotency_key
    )
    security_svc = AttendanceSecurityService(db)
    req_hash = compute_canonical_request_hash(
        {
            "op": "FACE_ENROLL",
            "company_id": str(company_id),
            "employee_id": str(employee.id),
            "image_sha256": hash_image_fingerprint(payload.image_base64),
            "allow_re_enroll": bool(payload.allow_re_enroll),
        }
    )
    claim_id, replay = await security_svc.claim_idempotency(
        company_id=company_id,
        employee_id=employee.id,
        operation="FACE_ENROLL",
        idempotency_key=idem_key,
        request_hash=req_hash,
    )
    if replay is not None:
        _status, replay_body = replay
        return replay_body

    consumed_challenge_id: Optional[uuid.UUID] = None
    uploaded_image_key: Optional[str] = None
    try:
        consumed_challenge_id = await security_svc.consume_challenge(
            challenge_token=payload.challenge_token,
            company_id=company_id,
            user_id=user_id,
            employee_id=employee.id,
            operation="FACE_ENROLL",
        )

        # Serialize concurrent enrollments / re-enrollments per employee
        locked_employee = await repo.get_employee_by_id_for_update(employee.id, company_id)
        if locked_employee is not None:
            employee = locked_employee

        was_already_enrolled = bool(
            getattr(employee, "is_face_enrolled", False) and getattr(employee, "face_embedding", None)
        )
        if was_already_enrolled:
            if not payload.allow_re_enroll:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ALREADY_ENROLLED",
                        "message": "Face biometric is already registered for this account. Contact HR/Admin to reset or authorize re-enrollment.",
                    },
                )
            # A08: Self-service allow_re_enroll=True alone NEVER permits biometric replacement.
            meta = dict(getattr(employee, "role_metadata", None) or {})
            auth_until_raw = meta.get("face_re_enroll_authorized_until")
            authorized = False
            if isinstance(auth_until_raw, str) and auth_until_raw.strip():
                try:
                    auth_until = datetime.fromisoformat(auth_until_raw.replace("Z", "+00:00"))
                    authorized = auth_until > datetime.now(timezone.utc)
                except Exception:
                    authorized = False
            if not authorized:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={
                        "code": "RE_ENROLLMENT_REQUIRES_HR_RESET",
                        "message": "Biometric re-enrollment requires prior HR/Admin authorization or reset.",
                    },
                )

        raw_embedding, liveness_score = await FaceRecognitionService.decode_and_extract_async(
            payload.image_base64, enforce_liveness=True, for_enrollment=True
        )

        if was_already_enrolled:
            AttendanceValidationService(repo).validate_face_match(employee, raw_embedding)

        try:
            encrypted_payload = encrypt_face_embedding(raw_embedding)
        except BiometricEncryptionError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "BIOMETRIC_ENCRYPTION_FAILED", "message": str(exc)},
            )

        image_result = await save_biometric_image_base64(payload.image_base64, prefix="enroll")
        image_url = image_result["object_key"]
        uploaded_image_key = image_url

        now = datetime.now(timezone.utc)
        employee.face_embedding = encrypted_payload
        employee.is_face_enrolled = True
        employee.face_enrolled_at = now
        # Consume HR re-enrollment authorization token cleanly if present
        meta = dict(getattr(employee, "role_metadata", None) or {})
        if "face_re_enroll_authorized_until" in meta:
            meta.pop("face_re_enroll_authorized_until", None)
            employee.role_metadata = meta

        user = await db.get(User, user_id)
        if user:
            if hasattr(user, "is_face_enrolled"):
                user.is_face_enrolled = True
            if hasattr(user, "face_enrolled_at"):
                user.face_enrolled_at = now

        action = "FACE_RE_ENROLLED" if was_already_enrolled else "FACE_ENROLLED"
        details = f"Face {'Re-enrolled' if was_already_enrolled else 'Enrolled'}: Date={now.date()} | Image={image_url} | Liveness={liveness_score:.2f}"
        await write_audit_log(db, user_id, action, ip_address, details, company_id=company_id, strict=True)

        msg = "Face re-enrolled successfully." if was_already_enrolled else "Face enrolled successfully."
        response_payload = {
            "success": True,
            "message": msg,
            "data": {
                "is_enrolled": True,
                "enrolled_at": now.isoformat(),
                "action": "re-enrolled" if was_already_enrolled else "enrolled",
                "liveness_score": liveness_score,
            },
            "error": None,
        }
        await security_svc.complete_idempotency(
            claim_id, status_code=200, response_body=response_payload
        )
        await db.commit()
        await db.refresh(employee)
        return response_payload
    except Exception:
        await db.rollback()
        if uploaded_image_key:
            try:
                await delete_biometric_image(uploaded_image_key)
            except Exception:
                pass
        await security_svc.burn_consumed_challenge_after_rollback(consumed_challenge_id)
        raise
