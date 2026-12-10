"""Tests for Face Update (Re-Enrollment), HR/Admin Reset, and Status Exposure."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.attendance.routers.enrollment import (
    face_enroll,
    get_face_status,
    reset_employee_face_biometric,
)
from app.attendance.schemas.face import FaceEnrollRequest


def _make_request(headers: dict[str, str] | None = None) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/attendance/face-enroll",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
    }
    return Request(scope)


def _make_employee(
    *,
    user_id: uuid.UUID,
    company_id: uuid.UUID,
    is_face_enrolled: bool = False,
    face_embedding: str | None = None,
    face_enrolled_at: datetime | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user_id,
        company_id=company_id,
        is_face_enrolled=is_face_enrolled,
        face_embedding=face_embedding,
        face_enrolled_at=face_enrolled_at,
        profile_photo_url=None,
        role_metadata={},
    )


def _make_db() -> AsyncMock:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    db.refresh = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_face_status_exposes_re_enroll_fields():
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    enrolled_at = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    emp = _make_employee(
        user_id=user_id,
        company_id=company_id,
        is_face_enrolled=True,
        face_embedding="encrypted-blob",
        face_enrolled_at=enrolled_at,
    )
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "employee"}
    db = _make_db()

    with patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls:
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_user_id = AsyncMock(return_value=emp)

        resp = await get_face_status(claims=claims, db=db)

    assert resp["success"] is True
    assert resp["is_face_enrolled"] is True
    assert resp["can_re_enroll"] is True
    assert resp["enrolled_at"] == enrolled_at.isoformat()
    assert resp["data"]["is_face_enrolled"] is True
    assert resp["data"]["can_re_enroll"] is True


@pytest.mark.asyncio
async def test_first_time_enrollment_succeeds():
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = _make_employee(user_id=user_id, company_id=company_id, is_face_enrolled=False)
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "employee"}
    db = _make_db()
    payload = FaceEnrollRequest(
        image_base64="data:image/jpeg;base64,/9j/4AAQSkZJRg==",
        allow_re_enroll=False,
        challenge_token="valid-token",
    )

    with (
        patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls,
        patch("app.attendance.routers.enrollment.AttendanceValidationService") as mock_val_cls,
        patch("app.attendance.routers.enrollment.FaceRecognitionService.decode_and_extract_async", new_callable=AsyncMock) as mock_extract,
        patch("app.attendance.routers.enrollment.encrypt_face_embedding", return_value="enc-new"),
        patch("app.attendance.routers.enrollment.save_biometric_image_base64", new_callable=AsyncMock) as mock_save,
        patch("app.attendance.routers.enrollment.write_audit_log", new_callable=AsyncMock),
        patch("app.attendance.services.attendance_security_service.AttendanceSecurityService") as mock_sec_cls,
        patch("app.attendance.utils.timezone.get_company_tz", new_callable=AsyncMock, return_value=timezone.utc),
        patch("app.attendance.utils.timezone.get_employee_tz", new_callable=AsyncMock, return_value=timezone.utc),
    ):
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_user_id = AsyncMock(return_value=emp)
        mock_repo.get_employee_by_id_for_update = AsyncMock(return_value=emp)
        mock_val_cls.return_value.validate_employment_eligibility = AsyncMock(return_value=emp)
        mock_extract.return_value = ([0.1, 0.2], 0.98)
        mock_save.return_value = {"object_key": "biometric/enroll/new.jpg"}
        mock_sec = mock_sec_cls.return_value
        mock_sec.claim_idempotency = AsyncMock(return_value=(uuid.uuid4(), None))
        mock_sec.consume_challenge = AsyncMock(return_value=uuid.uuid4())
        mock_sec.complete_idempotency = AsyncMock()

        resp = await face_enroll(payload=payload, request=_make_request(), claims=claims, db=db)

    assert resp["success"] is True
    assert resp["data"]["action"] == "enrolled"
    assert emp.is_face_enrolled is True
    assert emp.face_embedding == "enc-new"


@pytest.mark.asyncio
async def test_duplicate_enrollment_rejected_with_409():
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = _make_employee(
        user_id=user_id,
        company_id=company_id,
        is_face_enrolled=True,
        face_embedding="existing-enc",
    )
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "employee"}
    db = _make_db()
    payload = FaceEnrollRequest(
        image_base64="data:image/jpeg;base64,/9j/4AAQSkZJRg==",
        allow_re_enroll=False,
        challenge_token="valid-token",
    )

    with (
        patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls,
        patch("app.attendance.routers.enrollment.AttendanceValidationService") as mock_val_cls,
        patch("app.attendance.services.attendance_security_service.AttendanceSecurityService") as mock_sec_cls,
        patch("app.attendance.utils.timezone.get_company_tz", new_callable=AsyncMock, return_value=timezone.utc),
        patch("app.attendance.utils.timezone.get_employee_tz", new_callable=AsyncMock, return_value=timezone.utc),
    ):
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_user_id = AsyncMock(return_value=emp)
        mock_repo.get_employee_by_id_for_update = AsyncMock(return_value=emp)
        mock_val_cls.return_value.validate_employment_eligibility = AsyncMock(return_value=emp)
        mock_sec = mock_sec_cls.return_value
        mock_sec.claim_idempotency = AsyncMock(return_value=(uuid.uuid4(), None))
        mock_sec.consume_challenge = AsyncMock(return_value=uuid.uuid4())
        mock_sec.burn_consumed_challenge_after_rollback = AsyncMock()

        with pytest.raises(HTTPException) as exc_info:
            await face_enroll(payload=payload, request=_make_request(), claims=claims, db=db)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["code"] == "FACE_ALREADY_ENROLLED"


@pytest.mark.asyncio
async def test_re_enrollment_with_allow_re_enroll_true_succeeds():
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = _make_employee(
        user_id=user_id,
        company_id=company_id,
        is_face_enrolled=True,
        face_embedding="old-enc",
    )
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "employee"}
    db = _make_db()
    payload = FaceEnrollRequest(
        image_base64="data:image/jpeg;base64,/9j/4AAQSkZJRg==",
        allow_re_enroll=True,
        challenge_token="fresh-token",
    )

    with (
        patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls,
        patch("app.attendance.routers.enrollment.AttendanceValidationService") as mock_val_cls,
        patch("app.attendance.routers.enrollment.FaceRecognitionService.decode_and_extract_async", new_callable=AsyncMock) as mock_extract,
        patch("app.attendance.routers.enrollment.encrypt_face_embedding", return_value="rotated-enc"),
        patch("app.attendance.routers.enrollment.save_biometric_image_base64", new_callable=AsyncMock) as mock_save,
        patch("app.attendance.routers.enrollment.write_audit_log", new_callable=AsyncMock),
        patch("app.attendance.services.attendance_security_service.AttendanceSecurityService") as mock_sec_cls,
        patch("app.attendance.utils.timezone.get_company_tz", new_callable=AsyncMock, return_value=timezone.utc),
        patch("app.attendance.utils.timezone.get_employee_tz", new_callable=AsyncMock, return_value=timezone.utc),
    ):
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_user_id = AsyncMock(return_value=emp)
        mock_repo.get_employee_by_id_for_update = AsyncMock(return_value=emp)
        mock_val = mock_val_cls.return_value
        mock_val.validate_employment_eligibility = AsyncMock(return_value=emp)
        mock_val.validate_face_match = MagicMock()
        mock_extract.return_value = ([0.3, 0.4], 0.99)
        mock_save.return_value = {"object_key": "biometric/enroll/rotated.jpg"}
        mock_sec = mock_sec_cls.return_value
        mock_sec.claim_idempotency = AsyncMock(return_value=(uuid.uuid4(), None))
        mock_sec.consume_challenge = AsyncMock(return_value=uuid.uuid4())
        mock_sec.complete_idempotency = AsyncMock()

        resp = await face_enroll(payload=payload, request=_make_request(), claims=claims, db=db)

    assert resp["success"] is True
    assert resp["data"]["action"] == "re-enrolled"
    assert emp.face_embedding == "rotated-enc"


@pytest.mark.asyncio
async def test_invalid_challenge_token_rejected():
    user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = _make_employee(user_id=user_id, company_id=company_id, is_face_enrolled=False)
    claims = {"sub": str(user_id), "company_id": str(company_id), "role": "employee"}
    db = _make_db()
    payload = FaceEnrollRequest(
        image_base64="data:image/jpeg;base64,/9j/4AAQSkZJRg==",
        allow_re_enroll=False,
        challenge_token="reused-or-invalid-token",
    )

    with (
        patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls,
        patch("app.attendance.routers.enrollment.AttendanceValidationService") as mock_val_cls,
        patch("app.attendance.services.attendance_security_service.AttendanceSecurityService") as mock_sec_cls,
        patch("app.attendance.utils.timezone.get_company_tz", new_callable=AsyncMock, return_value=timezone.utc),
        patch("app.attendance.utils.timezone.get_employee_tz", new_callable=AsyncMock, return_value=timezone.utc),
    ):
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_user_id = AsyncMock(return_value=emp)
        mock_val_cls.return_value.validate_employment_eligibility = AsyncMock(return_value=emp)
        mock_sec = mock_sec_cls.return_value
        mock_sec.claim_idempotency = AsyncMock(return_value=(uuid.uuid4(), None))
        mock_sec.consume_challenge = AsyncMock(
            side_effect=HTTPException(status_code=400, detail={"code": "INVALID_CHALLENGE", "message": "Invalid or reused challenge."})
        )
        mock_sec.burn_consumed_challenge_after_rollback = AsyncMock()

        with pytest.raises(HTTPException) as exc_info:
            await face_enroll(payload=payload, request=_make_request(), claims=claims, db=db)

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail["code"] == "INVALID_CHALLENGE"


@pytest.mark.asyncio
async def test_hr_admin_face_reset_clears_enrollment():
    hr_user_id = uuid.uuid4()
    company_id = uuid.uuid4()
    emp = _make_employee(
        user_id=uuid.uuid4(),
        company_id=company_id,
        is_face_enrolled=True,
        face_embedding="enc-to-clear",
        face_enrolled_at=datetime.now(timezone.utc),
    )
    claims = {"sub": str(hr_user_id), "company_id": str(company_id), "role": "hr_admin"}
    db = _make_db()

    with (
        patch("app.attendance.routers.enrollment.AttendanceRepository") as mock_repo_cls,
        patch("app.attendance.routers.enrollment.write_audit_log", new_callable=AsyncMock) as mock_audit,
    ):
        mock_repo = mock_repo_cls.return_value
        mock_repo.get_employee_by_id_for_update = AsyncMock(return_value=emp)

        resp = await reset_employee_face_biometric(
            employee_id=emp.id,
            request=_make_request(),
            claims=claims,
            db=db,
            authorize_re_enroll_only=False,
        )

    assert resp["success"] is True
    assert resp["data"]["action"] == "reset"
    assert emp.is_face_enrolled is False
    assert emp.face_embedding is None
    assert emp.face_enrolled_at is None
    mock_audit.assert_awaited_once()
