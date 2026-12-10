"""Daily Face Attendance check-in service with AI biometric verification, anti-spoofing, and shift engine."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import logging
import math
from typing import Any, Optional, Tuple
import uuid

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.attendance_session import AttendanceSession
from app.attendance.repositories.attendance_repository import AttendanceRepository
from app.attendance.services.policy_service import get_multi_session_policy, validate_biometric_evidence
from app.attendance.services.face_service import (
    MATCH_DISTANCE_THRESHOLD,
    FaceRecognitionService,
)
from app.attendance.services.geofence_service import GeofenceService
from app.attendance.services.shift_service import CheckinEval, ShiftService
from app.attendance.services.validation_service import AttendanceValidationService
from app.attendance.utils.helpers import save_base64_image, write_audit_log
from app.attendance.utils.timezone import get_company_tz, get_employee_tz, now_utc
from app.models.company import Company

logger = logging.getLogger(__name__)


def _parse_optional_finite_float(
    raw_value: Any,
    *,
    field_name: str,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
) -> Optional[float]:
    if raw_value is None:
        return None
    if isinstance(raw_value, bool):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Invalid boolean value for location field '{field_name}'.",
            },
        )
    try:
        parsed = float(raw_value)
    except (ValueError, TypeError, OverflowError):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' must be a finite number.",
            },
        )
    if not math.isfinite(parsed):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' must be finite (NaN/Inf rejected).",
            },
        )
    if min_value is not None and parsed < min_value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' is out of valid range.",
            },
        )
    if max_value is not None and parsed > max_value:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "INVALID_LOCATION",
                "message": f"Location field '{field_name}' is out of valid range.",
            },
        )
    return parsed


class AttendanceCheckInService:
    """Handles logic for AI Face Recognition check-in, liveness, geofencing, and shift rules."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = AttendanceRepository(db)
        self.validator = AttendanceValidationService(self.repo)
        self.shift_service = ShiftService(db)
        self.geofence_service = GeofenceService(db)

    @staticmethod
    def _extract_location_coords(
        location: Optional[dict[str, Any]],
    ) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        """Parse finite GPS coordinates without conflating 0.0 with None."""
        if location is None:
            return None, None, None
        if not isinstance(location, dict):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "INVALID_LOCATION",
                    "message": "Location payload must be a JSON object.",
                },
            )

        if "latitude" in location and location["latitude"] is not None:
            lat_raw = location["latitude"]
        else:
            lat_raw = location.get("lat")

        if "longitude" in location and location["longitude"] is not None:
            lng_raw = location["longitude"]
        elif "lng" in location and location["lng"] is not None:
            lng_raw = location["lng"]
        else:
            lng_raw = location.get("long")

        acc_raw = location.get("accuracy")

        lat_val = _parse_optional_finite_float(
            lat_raw, field_name="latitude", min_value=-90.0, max_value=90.0
        )
        lng_val = _parse_optional_finite_float(
            lng_raw, field_name="longitude", min_value=-180.0, max_value=180.0
        )
        acc_val = _parse_optional_finite_float(
            acc_raw, field_name="accuracy", min_value=0.0
        )
        return lat_val, lng_val, acc_val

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
        challenge_token: Optional[str] = None,
        require_challenge: bool = True,
    ) -> Attendance:
        """Execute AI face verification check-in with row locking, shift snapshot, challenge, and idempotency."""
        from app.attendance.services.attendance_security_service import (
            AttendanceSecurityService,
            compute_canonical_request_hash,
            hash_image_fingerprint,
        )
        from app.attendance.services.policy_service import validate_biometric_evidence
        from app.attendance.utils.biometric_storage import delete_biometric_image

        # 1. Resolve employee & validate employment eligibility
        employee = await self.repo.get_employee_by_user_id(user_id)
        company_tz = await get_company_tz(self.db, str(company_id))
        tz = (
            await get_employee_tz(self.db, employee, fallback_company_tz=company_tz)
            if employee
            else company_tz
        )
        now_dt = now_utc()
        initial_business_date = now_dt.astimezone(tz).date()
        employee = await self.validator.validate_employment_eligibility(
            employee, company_id, business_date=initial_business_date
        )
        lat_val, lng_val, accuracy_val = self._extract_location_coords(location)

        # 2. Claim idempotency BEFORE challenge consumption (so valid replay never burns or fails on reused token)
        security_svc = AttendanceSecurityService(self.db)
        req_hash = compute_canonical_request_hash(
            {
                "op": "FACE_CHECK_IN",
                "company_id": str(company_id),
                "employee_id": str(employee.id),
                "image_sha256": hash_image_fingerprint(image_base64),
                "lat": lat_val,
                "lng": lng_val,
                "accuracy": accuracy_val,
                "work_mode": work_mode,
                "notes": notes,
            }
        )
        claim_id, replay = await security_svc.claim_idempotency(
            company_id=company_id,
            employee_id=employee.id,
            operation="FACE_CHECK_IN",
            idempotency_key=idempotency_key,
            request_hash=req_hash,
        )
        if replay is not None:
            _status, replay_body = replay
            existing_id = replay_body.get("id")
            if existing_id:
                existing_rec = await self.repo.get_record_by_id(
                    uuid.UUID(existing_id), employee.id, company_id=company_id
                )
                if existing_rec is not None:
                    existing_rec.employee_name = f"{employee.first_name} {employee.last_name}"
                    existing_rec._idempotent_replay_payload = replay_body
                    return existing_rec
            replay_stub = type("IdempotentReplay", (), replay_body)()
            replay_stub._idempotent_replay_payload = replay_body
            return replay_stub

        consumed_challenge_id: Optional[uuid.UUID] = None
        uploaded_image_key: Optional[str] = None
        try:
            # 3. Consume single-use verification challenge
            if require_challenge or challenge_token is not None:
                consumed_challenge_id = await security_svc.consume_challenge(
                    challenge_token=challenge_token,
                    company_id=company_id,
                    user_id=user_id,
                    employee_id=employee.id,
                    operation="FACE_CHECK_IN",
                )

            # 4. Acquire FOR UPDATE lock on employee row to serialize concurrent punches
            locked_employee = await self.repo.get_employee_by_id_for_update(employee.id, company_id)
            if locked_employee is not None:
                employee = locked_employee

            # 5. Mandatory biometric enrollment validation (fails closed on decryption error)
            self.validator.validate_face_enrolled(employee)

            # 6. Resolve shift & business date (re-validate employment eligibility on resolved date)
            resolved, business_date = await self.shift_service.resolve_for_timestamp(
                employee, now_dt, tz
            )
            if business_date != initial_business_date:
                await self.validator.validate_employment_eligibility(
                    employee, company_id, business_date=business_date
                )

            from app.attendance.services.validation_service import assert_attendance_period_editable
            await assert_attendance_period_editable(self.db, company_id, business_date, action="face check in")
            company = await self.db.get(Company, company_id)
            company_settings = company.hr_settings if company else None

            # 7. Check active session (overnight shifts stay open until shift end + grace)
            active_session_info = await self.validator.assert_no_active_session_or_auto_close(
                employee.id,
                tz,
                company_id=company_id,
                company_settings=company_settings,
            )
            if active_session_info:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ALREADY_CHECKED_IN",
                        "message": f"Active check-in session exists since {active_session_info.check_in_time}. Please check out first.",
                        "active_session": active_session_info.to_dict(),
                    },
                )

            # 8. One attendance per business date rule (with multi-session re-entry support)
            existing_record = await self.repo.get_record_by_date(employee.id, business_date)
            existing_sessions: list[AttendanceSession] = []
            if existing_record is not None:
                allow_multiple, max_sessions = get_multi_session_policy(company)
                if not allow_multiple:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "MULTI_SESSION_DISABLED",
                            "message": "Multiple check-ins per day are not allowed by company policy.",
                        },
                    )
                existing_sessions = await self.repo.get_sessions_for_attendance(existing_record.id)
                if len(existing_sessions) >= max_sessions:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "MAX_SESSIONS_REACHED",
                            "message": f"Maximum of {max_sessions} check-in sessions per day reached.",
                        },
                    )
                placeholder = None
            else:
                from app.attendance.services.leave_punch import half_day_placeholder, merge_half_day_punch
                placeholder = await half_day_placeholder(self.db, employee.id, company_id, business_date)

            # 9. Non-blocking image decode, quality check, passive + neural liveness, and embedding extraction
            live_embedding, liveness_score = await FaceRecognitionService.decode_and_extract_async(
                image_base64, enforce_liveness=True, for_enrollment=False
            )

            # 10. Biometric matching against enrolled baseline
            distance = self.validator.validate_face_match(
                employee=employee,
                live_embedding=live_embedding,
                threshold=MATCH_DISTANCE_THRESHOLD,
            )

            # 11. Geofence verification (respects disabled mode, DB remote/field eligibility, finite 0,0 coords)
            geofence_res = await self.geofence_service.verify_geofence(
                employee=employee,
                company_id=company_id,
                latitude=lat_val,
                longitude=lng_val,
                accuracy=accuracy_val,
                work_mode=work_mode,
            )
            geo_status = str(geofence_res.get("status") or "")
            if not geofence_res.get("inside_geofence", False):
                if geo_status in ("UNAUTHORIZED_REMOTE_WORK", "UNAUTHORIZED_FIELD_WORK", "TENANT_MISMATCH"):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail={
                            "code": geo_status,
                            "message": geofence_res.get("message"),
                            "data": geofence_res,
                        },
                    )
                if geo_status == "GEOFENCE_SETTINGS_UNAVAILABLE":
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail={
                            "code": geo_status,
                            "message": geofence_res.get("message"),
                            "data": geofence_res,
                        },
                    )
                err_code = "SUSPICIOUS_LOCATION" if geo_status == "ACCURACY_LOW" else (geo_status or "OUTSIDE_GEOFENCE")
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": err_code,
                        "message": geofence_res.get("message"),
                        "data": geofence_res,
                    },
                )
            if geo_status == "ACCURACY_LOW":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "SUSPICIOUS_LOCATION",
                        "message": geofence_res.get("message"),
                        "data": geofence_res,
                    },
                )

            if geofence_res.get("flexible_mode_warning"):
                logger.warning(
                    "Flexible geofence mode: employee %s checked in outside geofence (distance: %.0fm)",
                    employee.id,
                    geofence_res.get("distance", 0) or 0,
                )

            # 12. Evaluate shift timing & late arrival
            eval_result: CheckinEval = self.shift_service.evaluate_checkin(resolved, now_dt)

            # 13. Persist biometric capture privately (never stored in profile_photo_url)
            image_url = await save_base64_image(image_base64, prefix="checkin")
            uploaded_image_key = image_url
            validate_biometric_evidence(image_url, distance, liveness_score)

            # 14. Insert or reuse Attendance record + create AttendanceSession inside transaction
            if existing_record is not None:
                record = existing_record
                # Keep original check_in_time (first check-in of the day) intact
                record.check_out_time = None
                record.attendance_state = AttendanceState.CHECKED_IN
                record.punch_type = "IN"
                record.auto_closed = False
                record.auto_closed_at = None
                if notes:
                    record.notes = f"{record.notes} | Re-entry: {notes}" if record.notes else notes
                next_session_number = (
                    max((s.session_number for s in existing_sessions), default=0) + 1
                )
            else:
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
                    shift_version_id=resolved.shift_version_id,
                    shift_name=resolved.shift_name,
                    shift_source=resolved.source,
                    scheduled_start=resolved.start_dt,
                    scheduled_end=resolved.end_dt,
                    scheduled_break_minutes=resolved.break_duration_mins,
                    scheduled_net_hours=resolved.scheduled_net_hours,
                    night_premium_percent=resolved.night_premium_percent,
                    is_off_day_work=eval_result.is_off_day_work,
                    is_holiday_work=eval_result.is_holiday_work,
                    break_duration=0.0,
                    device_info=device_info,
                    ip_address=ip_address,
                )
                record = merge_half_day_punch(placeholder, record)
                self.db.add(record)
                next_session_number = 1

            session_row = AttendanceSession(
                id=uuid.uuid4(),
                attendance_id=record.id,
                company_id=company_id,
                employee_id=employee.id,
                session_number=next_session_number,
                check_in_time=now_dt,
                check_out_time=None,
                check_in_latitude=lat_val,
                check_in_longitude=lng_val,
                check_in_location_accuracy=accuracy_val,
                check_in_device_info=device_info,
                check_in_ip_address=ip_address,
                check_in_image_url=image_url,
                check_in_face_distance=distance,
                check_in_liveness_score=liveness_score,
                notes=notes,
            )
            self.db.add(session_row)

            try:
                await self.db.flush()
            except IntegrityError as exc:
                await self.db.rollback()
                error_msg = str(exc.orig) if hasattr(exc, "orig") and exc.orig else str(exc)
                if "uq_attendance_open_session" in error_msg or "uq_attendance_sessions_open_session" in error_msg:
                    active_details = await self.repo.get_active_session_with_details(employee.id)
                    session_info = dict(active_details) if active_details else {}
                    check_in_str = session_info.get("check_in_time") or "unknown"
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "ALREADY_CHECKED_IN",
                            "message": f"Active check-in session already exists since {check_in_str}. Please check out of your previous session first.",
                            "active_session": session_info,
                        },
                    )
                if "uq_employee_date_attendance" in error_msg:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": "ALREADY_CHECKED_IN",
                            "message": f"Attendance already recorded for {business_date.isoformat()}. Only one attendance per day is allowed.",
                        },
                    )
                logger.exception("Unexpected integrity error during check-in: %s", error_msg)
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail={
                        "code": "DATABASE_ERROR",
                        "message": "Failed to record attendance due to a database constraint violation.",
                    },
                )

            # 15. Write strict atomic security audit log BEFORE commit (A07)
            details = (
                f"Face Check-In Verified: Date={business_date} | Dist={distance:.3f} | "
                f"Liveness={liveness_score:.2f} | Late={eval_result.is_late} ({eval_result.late_minutes}m) | "
                f"GPS={lat_val},{lng_val} ({geo_status})"
            )
            await write_audit_log(
                self.db,
                user_id,
                "FACE_CHECK_IN",
                ip_address,
                details,
                company_id=company_id,
                strict=True,
            )
            await security_svc.attach_challenge_attendance(consumed_challenge_id, record.id)

            response_snapshot = {
                "id": str(record.id),
                "employee_id": str(record.employee_id),
                "company_id": str(record.company_id),
                "date": record.date.isoformat() if record.date else None,
                "check_in_time": record.check_in_time.isoformat() if record.check_in_time else None,
                "check_out_time": None,
                "status": record.status,
                "attendance_state": AttendanceState.CHECKED_IN,
                "is_late": bool(record.is_late),
                "late_minutes": int(record.late_minutes or 0),
                "shift_id": str(record.shift_id) if record.shift_id else None,
                "shift_name": record.shift_name,
                "scheduled_break_minutes": record.scheduled_break_minutes,
                "scheduled_net_hours": record.scheduled_net_hours,
                "liveness_score": liveness_score,
                "face_distance": distance,
            }
            await security_svc.complete_idempotency(
                claim_id, status_code=201, response_body=response_snapshot, attendance_id=record.id
            )

            await self.db.commit()
            await self.db.refresh(record)

            record.employee_name = f"{employee.first_name} {employee.last_name}"
            return record
        except Exception:
            await self.db.rollback()
            if uploaded_image_key:
                try:
                    await delete_biometric_image(uploaded_image_key)
                except Exception:
                    pass
            await security_svc.burn_consumed_challenge_after_rollback(consumed_challenge_id)
            raise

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
        work_mode: Optional[str] = None,
        notes: Optional[str] = None,
        challenge_token: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        require_challenge: bool = True,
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
            notes=notes,
            device_info=device_info,
            ip_address=ip_address,
            idempotency_key=idempotency_key,
            work_mode=work_mode,
            challenge_token=challenge_token,
            require_challenge=require_challenge,
        )
