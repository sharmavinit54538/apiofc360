"""Daily Face Attendance check-in service with AI biometric verification, anti-spoofing, and shift engine."""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from zoneinfo import ZoneInfo

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.repositories.attendance_repository import AttendanceRepository
from app.attendance.services.face_service import FaceRecognitionService, MATCH_DISTANCE_THRESHOLD
from app.attendance.services.geofence_service import GeofenceService
from app.attendance.services.shift_service import CheckinEval, ShiftService
from app.attendance.services.validation_service import AttendanceValidationService
from app.attendance.utils.helpers import save_base64_image, write_audit_log
from app.attendance.utils.timezone import get_company_tz, get_employee_tz, now_utc

logger = logging.getLogger(__name__)


class AttendanceCheckInService:
    """Handles logic for AI Face Recognition check-in, liveness, geofencing, and shift rules."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = AttendanceRepository(db)
        self.validator = AttendanceValidationService(self.repo)
        self.shift_service = ShiftService(db)
        self.geofence_service = GeofenceService(db)

    async def check_in_with_face_base64(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        image_base64: str,
        location: Optional[dict[str, Any]] = None,
        notes: Optional[str] = None,
        device_info: Optional[str] = None,
        ip_address: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        work_mode: Optional[str] = None,
    ) -> Attendance:
        """Execute AI face verification check-in.

        Steps:
        1. Resolve employee and validate company/active status.
        2. Validate face is enrolled.
        3. Check for active session - auto-close stale sessions (previous day/expired shift),
           return active session details for same-day sessions for frontend sync.
        4. Decode image, run quality checks & passive anti-spoofing liveness verification.
        5. Extract 128-d face embedding (exactly 1 face).
        6. Biometric comparison against enrolled baseline embedding.
        7. Geofence verification against database-configured office location.
        8. Shift engine evaluation (shift timing, grace period, late arrival calculation).
        9. Transactionally persist Attendance record (DB partial unique index prevents duplicate active sessions).
        10. Write security audit log.
        """
        # 1. Resolve employee
        employee = await self.repo.get_employee_by_user_id(user_id)
        employee = self.validator.validate_employee(employee, company_id)

        # 2. Mandatory enrollment check
        self.validator.validate_face_enrolled(employee)

        # 3. Check for active session - auto-close stale, return details for same-day
        company_tz = await get_company_tz(self.db, str(company_id))
        tz = await get_employee_tz(self.db, employee, fallback_company_tz=company_tz)
        now_dt = now_utc()
        active_session_info = await self.validator.assert_no_active_session_or_auto_close(
            employee.id, tz
        )
        
        if active_session_info:
            # Same-day active session exists - return 409 with session details for frontend sync
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "ALREADY_CHECKED_IN",
                    "message": f"Active check-in session exists since {active_session_info.check_in_time}. Please check out first.",
                    "active_session": active_session_info.to_dict(),
                },
            )

        # 4. One attendance per day rule (date-based unique constraint)
        resolved, business_date = await self.shift_service.resolve_for_timestamp(employee, now_dt, tz)
        await self.validator.assert_no_duplicate_checkin(employee.id, business_date)

        # 5 & 6. Decode image, quality checks, anti-spoofing liveness, and embedding extraction
        rgb_array = FaceRecognitionService.decode_base64_image(image_base64)
        live_embedding, liveness_score = FaceRecognitionService.extract_face_embedding(
            rgb_array, enforce_liveness=True
        )

        # 7. Biometric comparison against stored baseline
        distance = self.validator.validate_face_match(
            employee=employee,
            live_embedding=live_embedding,
            threshold=MATCH_DISTANCE_THRESHOLD,
        )

        # 8. Geofence verification
        lat_val: Optional[float] = None
        lng_val: Optional[float] = None
        accuracy_val: Optional[float] = None
        if location and isinstance(location, dict):
            try:
                lat_raw = location.get("latitude") or location.get("lat")
                lng_raw = location.get("longitude") or location.get("lng") or location.get("long")
                acc_raw = location.get("accuracy")
                if lat_raw is not None:
                    lat_val = float(lat_raw)
                if lng_raw is not None:
                    lng_val = float(lng_raw)
                if acc_raw is not None:
                    accuracy_val = float(acc_raw)
            except (ValueError, TypeError):
                pass
        
        # Use work_mode parameter passed from router (preserves office/remote/field mode)
        # Do not overwrite with None - the parameter carries the client's declared work mode

        geofence_res = await self.geofence_service.verify_geofence(
            employee=employee,
            company_id=company_id,
            latitude=lat_val,
            longitude=lng_val,
            accuracy=accuracy_val,
            work_mode=work_mode,
        )

        # Handle geofence results based on status
        if not geofence_res["inside_geofence"]:
            # Block punch for strict mode outside geofence or missing coordinates
            if geofence_res["status"] in ("OUTSIDE_GEOFENCE", "LOCATION_MISSING", "INVALID_COORDINATES", "GEOFENCE_REQUIRED_NOT_CONFIGURED"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": geofence_res["status"],
                        "message": geofence_res["message"],
                        "data": geofence_res,
                    },
                )
        if geofence_res["status"] == "ACCURACY_LOW":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "code": "SUSPICIOUS_LOCATION",
                    "message": geofence_res["message"],
                    "data": geofence_res,
                },
            )
        
        # Log flexible mode warnings
        if geofence_res.get("flexible_mode_warning"):
            logger.warning("Flexible geofence mode: employee %s checked in outside geofence (distance: %.0fm)", employee.id, geofence_res.get("distance", 0))

        # 9. Shift engine evaluation (timezone-aware)
        eval_result: CheckinEval = self.shift_service.evaluate_checkin(resolved, now_dt)

        # 10. Save image proof locally
        image_url = await save_base64_image(image_base64, prefix="checkin")
        from app.attendance.services.policy_service import validate_biometric_evidence
        validate_biometric_evidence(image_url, distance, liveness_score)

        # 11. Persist Attendance record with race-condition guard via DB partial unique index
        record = Attendance(
            id=uuid.uuid4(),
            employee_id=employee.id,
            company_id=company_id,
            date=business_date,
            check_in_time=now_dt,
            check_out_time=None,
            face_image_url=image_url,
            captured_face_url=image_url,
            status="Present",
            punch_type="IN",
            verified=True,
            punch_verified_by="FACE",
            attendance_state=AttendanceState.CHECKED_IN,
            notes=notes,
            latitude=lat_val,
            longitude=lng_val,
            location_accuracy=accuracy_val,
            liveness_score=liveness_score,
            face_distance=distance,
            is_late=eval_result.is_late,
            late_minutes=eval_result.late_minutes,
            shift_id=resolved.shift_id,
            shift_name=resolved.shift_name,
            shift_source=resolved.source,
            scheduled_start=resolved.start_dt,
            scheduled_end=resolved.end_dt,
            is_off_day_work=eval_result.is_off_day_work,
            is_holiday_work=eval_result.is_holiday_work,
            break_duration=0.0,
            device_info=device_info,
            ip_address=ip_address,
        )
        self.db.add(record)

        try:
            await self.db.commit()
            await self.db.refresh(record)
        except IntegrityError as exc:
            await self.db.rollback()
            # Distinguish between partial unique index (active session) and date unique constraint (already checked in today)
            error_msg = str(exc.orig) if hasattr(exc, 'orig') and exc.orig else str(exc)
            if "uq_attendance_open_session" in error_msg:
                # Active session exists - employee hasn't checked out
                active_session = await self.repo.get_active_session(employee.id)
                if active_session:
                    check_in_str = active_session.check_in_time.isoformat() if active_session.check_in_time else "unknown"
                    # Also get session details for frontend sync
                    active_details = await self.repo.get_active_session_with_details(employee.id)
                    session_info = {}
                    if active_details:
                        session_info = {
                            "session_id": active_details["session_id"],
                            "check_in_time": active_details["check_in_time"],
                            "status": active_details["status"],
                            "date": active_details["date"],
                            "shift_name": active_details.get("shift_name"),
                            "is_late": active_details.get("is_late", False),
                        }
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "ALREADY_CHECKED_IN",
                            "message": f"Active check-in session already exists since {check_in_str}. Please check out of your previous session first.",
                            "active_session": session_info,
                        },
                    )
            # Fall back to date-based duplicate check
            if "uq_employee_date_attendance" in error_msg:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ALREADY_CHECKED_IN",
                        "message": f"Attendance already recorded for {business_date.isoformat()}. Only one attendance per day is allowed.",
                    },
                )
            # Re-raise unexpected integrity errors
            logger.exception("Unexpected integrity error during check-in: %s", error_msg)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={
                    "code": "DATABASE_ERROR",
                    "message": "Failed to record attendance due to a database constraint violation.",
                },
            )

        # 12. Write security audit log
        details = (
            f"Face Check-In Verified: Date={business_date} | Dist={distance:.3f} | "
            f"Liveness={liveness_score:.2f} | Late={eval_result.is_late} ({eval_result.late_minutes}m) | "
            f"GPS={lat_val},{lng_val} ({geofence_res.get('status')})"
        )
        await write_audit_log(self.db, user_id, "FACE_CHECK_IN", ip_address, details, company_id=company_id, strict=True)

        record.employee_name = f"{employee.first_name} {employee.last_name}"
        return record

    async def check_in(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        file: UploadFile,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        accuracy: Optional[float] = None,
        device_info: Optional[str] = None,
        ip_address: Optional[str] = None,
    ) -> Attendance:
        """Multipart check-in route with full face biometric verification."""
        self.validator.validate_image(file)
        file_bytes = await file.read()
        image_b64 = base64.b64encode(file_bytes).decode("utf-8")
        loc_dict = {
            "latitude": latitude,
            "longitude": longitude,
            "accuracy": accuracy,
        }
        return await self.check_in_with_face_base64(
            user_id=user_id,
            company_id=company_id,
            image_base64=image_b64,
            location=loc_dict,
            device_info=device_info,
            ip_address=ip_address,
        )
