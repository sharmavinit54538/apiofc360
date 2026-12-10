"""Daily Face Attendance check-out service with AI biometric verification and working hours calculation."""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import and_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.repositories.attendance_repository import AttendanceRepository
from app.attendance.services.break_service import BreakService
from app.attendance.services.face_service import FaceRecognitionService, MATCH_DISTANCE_THRESHOLD
from app.attendance.services.geofence_service import GeofenceService
from app.attendance.services.roster_compliance_service import get_effective_roster_policy
from app.attendance.services.shift_service import CheckoutEval, ShiftService
from app.attendance.services.validation_service import AttendanceValidationService
from app.attendance.utils.helpers import save_base64_image, write_audit_log
from app.attendance.utils.timezone import company_today, elapsed_seconds, get_company_tz, get_employee_tz, now_utc

logger = logging.getLogger(__name__)


class AttendanceCheckOutService:
    """Handles logic for checking out an employee with real face verification."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.repo = AttendanceRepository(db)
        self.validator = AttendanceValidationService(self.repo)
        self.break_service = BreakService(db)
        self.shift_service = ShiftService(db)
        self.geofence_service = GeofenceService(db)

    async def _resolve_checkout_shift(
        self,
        record: Attendance,
        employee,
        tz,
    ):
        from app.attendance.services.shift_service import ResolvedShift

        if record.scheduled_start and record.scheduled_end:
            sched_gross = elapsed_seconds(record.scheduled_start, record.scheduled_end) / 3600.0
            if record.scheduled_break_minutes is not None:
                sched_break_mins = int(record.scheduled_break_minutes)
                sched_net_hours = (
                    float(record.scheduled_net_hours)
                    if record.scheduled_net_hours is not None
                    else round(max(0.0, sched_gross - (sched_break_mins / 60.0)), 2)
                )
            else:
                try:
                    hist_resolved, _ = await self.shift_service.resolve_for_timestamp(
                        employee, record.check_in_time, tz
                    )
                    sched_break_mins = int(hist_resolved.break_duration_mins or 0)
                    sched_net_hours = float(
                        hist_resolved.scheduled_net_hours
                        if hist_resolved.scheduled_net_hours is not None
                        else round(max(0.0, sched_gross - (sched_break_mins / 60.0)), 2)
                    )
                except Exception:
                    sched_break_mins = 0
                    sched_net_hours = round(max(0.0, sched_gross), 2)

            snap_pct = getattr(record, "night_premium_percent", None)
            return ResolvedShift(
                shift_id=record.shift_id,
                shift_version_id=getattr(record, "shift_version_id", None),
                shift_name=record.shift_name or "Unknown",
                source=record.shift_source or "unknown",
                business_date=record.date,
                start_dt=record.scheduled_start,
                end_dt=record.scheduled_end,
                is_overnight=record.scheduled_end.date() > record.scheduled_start.date(),
                grace_period_mins=15,
                break_duration_mins=sched_break_mins,
                scheduled_gross_hours=round(sched_gross, 2),
                scheduled_net_hours=sched_net_hours,
                is_off=record.is_off_day_work,
                off_reason=None,
                is_holiday=record.is_holiday_work,
                holiday_name=None,
                night_shift=record.scheduled_end.date() > record.scheduled_start.date(),
                night_premium_percent=Decimal(str(snap_pct)) if snap_pct is not None else Decimal("0.00"),
                working_days=[],
            )
        resolved, _ = await self.shift_service.resolve_for_timestamp(
            employee, record.check_in_time, tz
        )
        return resolved

    async def check_out_with_face_base64(
        self,
        user_id: uuid.UUID,
        company_id: uuid.UUID,
        image_base64: str,
        location: Optional[dict[str, Any]] = None,
        notes: Optional[str] = None,
        device_info: Optional[str] = None,
        ip_address: Optional[str] = None,
        work_mode: Optional[str] = None,
        challenge_token: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        require_challenge: bool = True,
    ) -> Attendance:
        """Execute AI face verification check-out with row lock, shift snapshot, and idempotency."""
        from app.attendance.services.attendance_security_service import (
            AttendanceSecurityService,
            compute_canonical_request_hash,
            hash_image_fingerprint,
        )
        from app.attendance.services.checkin_service import AttendanceCheckInService
        from app.attendance.utils.biometric_storage import delete_biometric_image

        employee = await self.repo.get_employee_by_user_id(user_id)
        company_tz = await get_company_tz(self.db, str(company_id))
        tz = await get_employee_tz(self.db, employee, fallback_company_tz=company_tz) if employee else company_tz
        today_local = company_today(tz)
        employee = await self.validator.validate_employment_eligibility(
            employee, company_id, business_date=today_local, allow_checkout_open_session=True
        )
        lat_val, lng_val, accuracy_val = AttendanceCheckInService._extract_location_coords(location)

        security_svc = AttendanceSecurityService(self.db)
        req_hash = compute_canonical_request_hash(
            {
                "op": "FACE_CHECK_OUT",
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
            operation="FACE_CHECK_OUT",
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
            if require_challenge or challenge_token is not None:
                consumed_challenge_id = await security_svc.consume_challenge(
                    challenge_token=challenge_token,
                    company_id=company_id,
                    user_id=user_id,
                    employee_id=employee.id,
                    operation="FACE_CHECK_OUT",
                )

            record = await self.repo.get_active_session(employee.id, company_id=company_id, for_update=True)
            if not record or record.check_out_time is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "code": "NO_ACTIVE_CHECKIN",
                        "message": "No active check-in session found. Please check in first.",
                    },
                )

            from app.attendance.services.validation_service import assert_attendance_period_editable
            await assert_attendance_period_editable(self.db, company_id, record.date, action="face check out")
            self.validator.validate_face_enrolled(employee)
            live_embedding, liveness_score = await FaceRecognitionService.decode_and_extract_async(
                image_base64, enforce_liveness=True, for_enrollment=False
            )
            distance = self.validator.validate_face_match(
                employee=employee,
                live_embedding=live_embedding,
                threshold=MATCH_DISTANCE_THRESHOLD,
            )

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

            now_dt = now_utc()
            active_break = await self.break_service.get_active_break_for_attendance(record.id)
            if active_break:
                active_break.break_end = now_dt
                active_break.duration_minutes = round(
                    max(0.0, elapsed_seconds(active_break.break_start, now_dt) / 60.0), 2
                )
                active_break.status = "COMPLETED"
                active_break.notes = (
                    f"{active_break.notes} | Auto-ended at checkout"
                    if active_break.notes
                    else "Auto-ended at checkout"
                )

                all_breaks = await self.break_service.get_all_breaks_for_attendance(record.id)
                total_break_mins = (
                    sum(b.duration_minutes or 0.0 for b in all_breaks if b.id != active_break.id)
                    + active_break.duration_minutes
                )
                record.break_duration = round(total_break_mins / 60.0, 2)

            logged_break_hours = max(0.0, float(record.break_duration or 0.0))
            resolved = await self._resolve_checkout_shift(record, employee, tz)
            eff_policy = await get_effective_roster_policy(
                self.db,
                company_id,
                branch_id=getattr(employee, "branch_id", None),
                department_id=getattr(employee, "department_id", None),
            )
            eval_result: CheckoutEval = self.shift_service.evaluate_checkout(
                resolved, record.check_in_time, now_dt, logged_break_hours, policy=eff_policy
            )

            checkout_image_url = await save_base64_image(image_base64, prefix="checkout")
            uploaded_image_key = checkout_image_url

            # Close the currently open AttendanceSession (if present) and compute cumulative worked hours
            open_session = await self.repo.get_open_attendance_session(record.id, for_update=True)
            if open_session is not None:
                open_session.check_out_time = now_dt
                open_session.duration_minutes = round(
                    max(0.0, elapsed_seconds(open_session.check_in_time, now_dt) / 60.0), 2
                )
                open_session.check_out_latitude = lat_val
                open_session.check_out_longitude = lng_val
                open_session.check_out_location_accuracy = accuracy_val
                open_session.check_out_device_info = device_info
                open_session.check_out_ip_address = ip_address
                open_session.check_out_image_url = checkout_image_url
                open_session.check_out_face_distance = distance
                open_session.check_out_liveness_score = liveness_score
                await self.db.flush()

            all_sessions = await self.repo.get_sessions_for_attendance(record.id)
            if all_sessions:
                total_session_mins = sum(
                    float(s.duration_minutes or 0.0)
                    for s in all_sessions
                    if s.check_out_time is not None
                )
                cumulative_net_hours = round(
                    max(0.0, (total_session_mins / 60.0) - logged_break_hours), 2
                )
            else:
                cumulative_net_hours = max(0.0, float(eval_result.working_hours or 0.0))

            sched_net = float(resolved.scheduled_net_hours or 0.0)
            if all_sessions and sched_net > 0:
                recomputed_ot = max(0.0, round(cumulative_net_hours - sched_net, 2))
            else:
                recomputed_ot = max(0.0, float(eval_result.overtime_hours or 0.0))

            # Re-evaluate daily status from cumulative hours (e.g., Half Day -> Present)
            updated_status = record.status
            if updated_status in ("Present", "Half Day", "HALF_DAY", "PRESENT"):
                half_day_cutoff = (sched_net * 0.6) if sched_net > 0 else 4.5
                updated_status = "Half Day" if cumulative_net_hours < half_day_cutoff else "Present"

            new_notes = f"{record.notes} | Checkout: {notes}" if (record.notes and notes) else (notes or record.notes)
            comp_ot_dec = Decimal(str(recomputed_ot)).quantize(Decimal("0.01"))
            upd = (
                update(Attendance)
                .where(and_(Attendance.id == record.id, Attendance.check_out_time.is_(None)))
                .values(
                    check_out_time=now_dt,
                    checkout_image_url=checkout_image_url,
                    working_hours=cumulative_net_hours,
                    status=updated_status,
                    is_early_checkout=eval_result.is_early_checkout,
                    early_minutes=max(0, int(eval_result.early_minutes or 0)),
                    overtime_hours=recomputed_ot,
                    computed_overtime_hours=comp_ot_dec,
                    attendance_state=AttendanceState.CHECKED_OUT,
                    punch_type="OUT",
                    latitude=lat_val if lat_val is not None else record.latitude,
                    longitude=lng_val if lng_val is not None else record.longitude,
                    location_accuracy=accuracy_val if accuracy_val is not None else record.location_accuracy,
                    notes=new_notes,
                    scheduled_break_minutes=(
                        record.scheduled_break_minutes
                        if record.scheduled_break_minutes is not None
                        else resolved.break_duration_mins
                    ),
                    scheduled_net_hours=(
                        record.scheduled_net_hours
                        if record.scheduled_net_hours is not None
                        else resolved.scheduled_net_hours
                    ),
                )
                .returning(Attendance.id)
            )
            updated_id = (await self.db.execute(upd)).scalar_one_or_none()
            if updated_id is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ALREADY_CHECKED_OUT",
                        "message": "Attendance session was already checked out.",
                    },
                )

            await self.db.flush()

            details = (
                f"Face Check-Out Verified: Date={record.date} | Dist={distance:.3f} | "
                f"Liveness={liveness_score:.2f} | NetHours={max(0.0, float(eval_result.working_hours or 0.0))} "
                f"(Gross={round(elapsed_seconds(record.check_in_time, now_dt) / 3600.0, 2)}h, Break={logged_break_hours:.2f}h) | "
                f"Overtime={max(0.0, float(eval_result.overtime_hours or 0.0))}h | "
                f"Early={eval_result.is_early_checkout} ({max(0, int(eval_result.early_minutes or 0))}m) | "
                f"GPS={lat_val},{lng_val}"
            )
            await write_audit_log(
                self.db, user_id, "FACE_CHECK_OUT", ip_address, details, company_id=company_id, strict=True
            )
            await security_svc.attach_challenge_attendance(consumed_challenge_id, record.id)

            response_snapshot = {
                "id": str(record.id),
                "employee_id": str(record.employee_id),
                "company_id": str(record.company_id),
                "date": record.date.isoformat() if record.date else None,
                "check_in_time": record.check_in_time.isoformat() if record.check_in_time else None,
                "check_out_time": now_dt.isoformat(),
                "status": record.status,
                "attendance_state": AttendanceState.CHECKED_OUT,
                "working_hours": max(0.0, float(eval_result.working_hours or 0.0)),
                "overtime_hours": max(0.0, float(eval_result.overtime_hours or 0.0)),
                "is_early_checkout": bool(eval_result.is_early_checkout),
                "early_minutes": max(0, int(eval_result.early_minutes or 0)),
                "scheduled_break_minutes": resolved.break_duration_mins,
                "scheduled_net_hours": resolved.scheduled_net_hours,
                "liveness_score": liveness_score,
                "face_distance": distance,
            }
            await security_svc.complete_idempotency(
                claim_id, status_code=200, response_body=response_snapshot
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

    async def check_out(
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
        """Multipart checkout route with full face biometric verification."""
        self.validator.validate_image(file)
        file_bytes = await file.read()
        image_b64 = base64.b64encode(file_bytes).decode("utf-8")
        loc_dict = {
            "latitude": latitude,
            "longitude": longitude,
            "accuracy": accuracy,
        }
        return await self.check_out_with_face_base64(
            user_id=user_id,
            company_id=company_id,
            image_base64=image_b64,
            location=loc_dict,
            device_info=device_info,
            ip_address=ip_address,
        )