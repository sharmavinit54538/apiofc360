"""Attendance service implementing full business logic for all attendance endpoints."""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, Query
from sqlalchemy import desc, func, select, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.attendance.models.attendance import Attendance, AttendanceState
from app.models.core_modules import AttendanceRegularizationRequest
from app.models.employee import Employee
from app.attendance.services.roster_compliance_service import get_effective_roster_policy
from app.attendance.services.shift_service import ShiftService
from app.attendance.services.validation_service import (
    assert_attendance_period_editable, attendance_period_block_reason,
)
from app.attendance.utils.timezone import company_today, elapsed_seconds, get_company_tz, get_employee_tz
from app.attendance.utils.helpers import write_audit_log
from app.schemas.core_modules.attendance import (
    AttendanceCheckInRequest,
    AttendanceCheckOutRequest,
    AttendanceManualUpdateRequest,
    AttendanceRegularizationCreateRequest,
)

logger = logging.getLogger(__name__)


_ATTENDANCE_EMPLOYEE_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.reporting_manager_id,
    Employee.manager_id,
    Employee.department,
    Employee.branch,
    Employee.branch_id,
    Employee.work_location,
    Employee.state_code,
    Employee.shift,
    Employee.shift_id,
    Employee.is_deleted,
    Employee.is_active,
    Employee.status,
    Employee.employment_status,
    Employee.joining_date,
    Employee.deactivated_at,
)


class AttendanceCoreService:
    """Service handling check-in, check-out, face punch, regularization, and analytics."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _get_employee_non_pii(self, employee_id: uuid.UUID) -> Employee | None:
        """Load attendance-relevant Employee columns without touching encrypted PII."""
        stmt = (
            select(Employee)
            .options(load_only(*_ATTENDANCE_EMPLOYEE_COLUMNS))
            .where(Employee.id == employee_id)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_by_user_id(self, user_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .options(load_only(*_ATTENDANCE_EMPLOYEE_COLUMNS))
            .where(Employee.user_id == user_id, Employee.is_deleted == False)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_today_record(self, employee_id: uuid.UUID, target_date: date | None = None) -> Attendance | None:
        if target_date is not None:
            t_date = target_date
        else:
            emp = await self._get_employee_non_pii(employee_id)
            tz = await get_employee_tz(self.session, emp) if emp else await get_company_tz(self.session, "")
            t_date = company_today(tz)
        stmt = select(Attendance).where(
            Attendance.employee_id == employee_id,
            Attendance.date == t_date,
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def _locked_employee(self, employee_id, company_id):
        from app.attendance.repositories.attendance_repository import AttendanceRepository
        emp = await AttendanceRepository(self.session).get_employee_by_id_for_update(employee_id, company_id)
        if emp is None:
            raise HTTPException(404, "Employee not found")
        return emp

    async def _verify_geofence(self, emp, company_id, payload):
        from app.attendance.services.geofence_service import GeofenceService
        result = await GeofenceService(self.session).verify_geofence(
            emp, company_id, payload.latitude, payload.longitude, payload.accuracy, payload.work_mode
        )
        if not result.get("inside_geofence") or result.get("status") == "ACCURACY_LOW":
            raise HTTPException(403, detail={"code": result.get("status"), "message": result.get("message")})

    async def check_in(
        self,
        employee_id: uuid.UUID,
        company_id: uuid.UUID | None,
        payload: AttendanceCheckInRequest,
        source: str = "app",
    ) -> Attendance:
        now = datetime.now(UTC)
        
        # Get employee to access company_id and shift without decrypting PII
        emp = await self._get_employee_non_pii(employee_id)
        if not emp:
            raise ValueError("Employee not found")
        
        actual_company_id = company_id or emp.company_id
        if not actual_company_id:
            raise ValueError("Company context required")

        from app.attendance.services.validation_service import AttendanceValidationService
        from app.attendance.services.policy_service import requires_daily_face
        from app.attendance.services.checkin_service import AttendanceCheckInService
        from app.attendance.repositories.attendance_repository import AttendanceRepository
        validator = AttendanceValidationService(AttendanceRepository(self.session))
        validator.validate_employee(emp, actual_company_id)
        face_required = await requires_daily_face(self.session, actual_company_id)
        if payload.image_base64:
            return await AttendanceCheckInService(self.session).check_in_with_face_base64(
                user_id=emp.user_id, company_id=actual_company_id,
                image_base64=payload.image_base64,
                location={"latitude": payload.latitude, "longitude": payload.longitude, "accuracy": payload.accuracy},
                notes=payload.notes, device_info=payload.device_info, ip_address=payload.ip_address,
                challenge_token=payload.challenge_token, require_challenge=True,
                idempotency_key=payload.idempotency_key, work_mode=payload.work_mode,
            )
        if face_required:
            raise HTTPException(status_code=403, detail={
                "code": "DAILY_FACE_VERIFICATION_REQUIRED",
                "message": "Verify your face for today's attendance before checking in.",
            })
        
        emp = await self._locked_employee(employee_id, actual_company_id)
        await self._verify_geofence(emp, actual_company_id, payload)
        # Use shift service for proper shift handling (including night shifts)
        shift_service = ShiftService(self.session)
        company_tz = await get_company_tz(self.session, str(actual_company_id))
        tz = await get_employee_tz(self.session, emp, fallback_company_tz=company_tz)
        resolved, business_date = await shift_service.resolve_for_timestamp(emp, now, tz)
        await validator.validate_employment_eligibility(emp, actual_company_id, business_date)
        await assert_attendance_period_editable(self.session, actual_company_id, business_date, action="check in")
        active = await validator.repo.get_active_session(employee_id, company_id=actual_company_id, for_update=True)
        if active:
            raise HTTPException(409, detail={"code": "ALREADY_CHECKED_IN"})
        eval_result = shift_service.evaluate_checkin(resolved, now)
        
        # Check for existing record on business date
        from app.attendance.services.leave_punch import half_day_placeholder, merge_half_day_punch
        placeholder = await half_day_placeholder(self.session, employee_id, actual_company_id, business_date)

        record = Attendance(
            id=uuid.uuid4(),
            employee_id=employee_id,
            company_id=actual_company_id,
            date=business_date,
            check_in_time=now,
            status="Present" if not eval_result.is_late else "Late",
            punch_type="IN",
            verified=False,
            punch_verified_by=source.upper(),
            attendance_state=AttendanceState.CHECKED_IN,
            latitude=payload.latitude,
            longitude=payload.longitude,
            ip_address=payload.ip_address,
            device_info=payload.device_info,
            notes=payload.notes,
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
        )
        record = merge_half_day_punch(placeholder, record)
        self.session.add(record)

        if eval_result.is_late:
            try:
                from app.services import notification_service
                recipients = []
                if emp.user_id:
                    recipients.append(emp.user_id)
                if emp.reporting_manager_id or emp.manager_id:
                    mgr = await self._get_employee_non_pii(emp.reporting_manager_id or emp.manager_id)
                    if mgr and mgr.user_id:
                        recipients.append(mgr.user_id)
                if recipients:
                    await notification_service.notify(
                        self.session,
                        company_id=actual_company_id,
                        recipient_ids=recipients,
                        type="attendance.late_arrival",
                        category="attendance",
                        module="attendance",
                        title="Late Arrival Recorded",
                        body=f"{emp.first_name if emp else 'Employee'} checked in {eval_result.late_minutes} min late on {business_date.isoformat()}.",
                        link="/dashboard/attendance",
                        priority="normal",
                        entity={"type": "attendance", "id": str(record.id)},
                        dedupe_key=f"attendance:{record.id}:late",
                    )
            except Exception as e:
                logger.warning("Failed to emit late attendance notification: %s", e)

        await self.session.flush()
        await write_audit_log(
            self.session,
            emp.user_id,
            "CHECK_IN",
            payload.ip_address,
            f"Check-In: Date={business_date} | Source={source} | Late={eval_result.is_late} ({eval_result.late_minutes}m) | GPS={payload.latitude},{payload.longitude}",
            company_id=actual_company_id,
            strict=True,
        )
        await self.session.commit()
        await self.session.refresh(record)

        return record

    async def notify_missed_checkout(self, attendance_id: uuid.UUID) -> None:
        """Emit notification for missed check-out."""
        from app.models.employee import Employee
        from app.services import notification_service
        record = await self.session.get(Attendance, attendance_id)
        if not record or not record.company_id:
            return
        emp = await self._get_employee_non_pii(record.employee_id)
        recipients = []
        if emp and emp.user_id:
            recipients.append(emp.user_id)
        if emp and (emp.reporting_manager_id or emp.manager_id):
            mgr = await self._get_employee_non_pii(emp.reporting_manager_id or emp.manager_id)
            if mgr and mgr.user_id:
                recipients.append(mgr.user_id)
        if recipients:
            await notification_service.notify(
                self.session,
                company_id=record.company_id,
                recipient_ids=recipients,
                type="attendance.missed_checkout",
                category="attendance",
                module="attendance",
                title="Missed Check-Out Detected",
                body=f"Missed check-out recorded for {record.date.isoformat()}.",
                link="/dashboard/attendance",
                priority="normal",
                entity={"type": "attendance", "id": str(record.id)},
                dedupe_key=f"attendance:{record.id}:missed_checkout",
            )
            await self.session.commit()

    async def check_out(
        self,
        employee_id: uuid.UUID,
        company_id: uuid.UUID | None,
        payload: AttendanceCheckOutRequest,
    ) -> Attendance:
        now = datetime.now(UTC)
        
        # Get employee to access company_id and shift without decrypting PII
        emp = await self._get_employee_non_pii(employee_id)
        if not emp:
            raise ValueError("Employee not found")
        
        actual_company_id = company_id or emp.company_id
        if not actual_company_id:
            raise ValueError("Company context required")
        
        from app.attendance.services.policy_service import requires_daily_face
        from app.attendance.services.checkout_service import AttendanceCheckOutService
        from app.attendance.services.validation_service import AttendanceValidationService
        from app.attendance.repositories.attendance_repository import AttendanceRepository
        validator = AttendanceValidationService(AttendanceRepository(self.session))
        validator.validate_employee(emp, actual_company_id, allow_checkout_open_session=True)
        if payload.image_base64:
            return await AttendanceCheckOutService(self.session).check_out_with_face_base64(
                user_id=emp.user_id, company_id=actual_company_id, image_base64=payload.image_base64,
                location={"latitude": payload.latitude, "longitude": payload.longitude, "accuracy": payload.accuracy},
                notes=payload.notes, device_info=payload.device_info, ip_address=payload.ip_address,
                challenge_token=payload.challenge_token, require_challenge=True,
                idempotency_key=payload.idempotency_key, work_mode=payload.work_mode,
            )
        if await requires_daily_face(self.session, actual_company_id):
            raise HTTPException(403, detail={"code": "DAILY_FACE_VERIFICATION_REQUIRED"})
        emp = await self._locked_employee(employee_id, actual_company_id)
        await self._verify_geofence(emp, actual_company_id, payload)
        company_tz = await get_company_tz(self.session, str(actual_company_id))
        tz = await get_employee_tz(self.session, emp, fallback_company_tz=company_tz)
        record = await validator.repo.get_active_session(employee_id, company_id=actual_company_id, for_update=True)
        if not record or not record.check_in_time or record.check_out_time is not None:
            raise HTTPException(409, detail={"code": "NO_ACTIVE_CHECKIN"})
        await validator.validate_employment_eligibility(emp, actual_company_id, record.date, allow_checkout_open_session=True)
        await assert_attendance_period_editable(self.session, actual_company_id, record.date, action="check out")
        shift_service = ShiftService(self.session)
        if record:
            # Evaluate checkout using shift snapshot from check-in
            logged_break_hours = record.break_duration or 0.0
            if record.scheduled_start and record.scheduled_end:
                from app.attendance.services.shift_service import ResolvedShift
                snap_pct = getattr(record, "night_premium_percent", None)
                resolved = ResolvedShift(
                    shift_id=record.shift_id,
                    shift_version_id=getattr(record, "shift_version_id", None),
                    shift_name=record.shift_name or "Unknown",
                    source=record.shift_source or "unknown",
                    business_date=record.date,
                    start_dt=record.scheduled_start,
                    end_dt=record.scheduled_end,
                    is_overnight=record.scheduled_end.date() > record.scheduled_start.date(),
                    grace_period_mins=15,
                    break_duration_mins=(
                        int(record.scheduled_break_minutes)
                        if record.scheduled_break_minutes is not None
                        else 0
                    ),
                    scheduled_gross_hours=round(elapsed_seconds(record.scheduled_start, record.scheduled_end) / 3600.0, 2),
                    scheduled_net_hours=(
                        float(record.scheduled_net_hours)
                        if record.scheduled_net_hours is not None
                        else round(max(0.0, elapsed_seconds(record.scheduled_start, record.scheduled_end) / 3600.0), 2)
                    ),
                    is_off=record.is_off_day_work,
                    off_reason=None,
                    is_holiday=record.is_holiday_work,
                    holiday_name=None,
                    night_shift=record.scheduled_end.date() > record.scheduled_start.date(),
                    night_premium_percent=Decimal(str(snap_pct)) if snap_pct is not None else Decimal("0.00"),
                    working_days=[],
                )
            else:
                # Re-resolve if no snapshot
                resolved, _ = await shift_service.resolve_for_timestamp(emp, record.check_in_time, tz)

            eff_policy = (
                await get_effective_roster_policy(
                    self.session,
                    actual_company_id,
                    branch_id=getattr(emp, "branch_id", None),
                    department_id=getattr(emp, "department_id", None),
                )
                if actual_company_id
                else None
            )
            eval_result = shift_service.evaluate_checkout(
                resolved, record.check_in_time, now, logged_break_hours, policy=eff_policy
            )

            record.check_out_time = now
            record.punch_type = "OUT"
            record.punch_verified_by = "MANUAL"
            record.verified = False
            record.attendance_state = AttendanceState.CHECKED_OUT
            record.working_hours = eval_result.working_hours
            record.is_early_checkout = eval_result.is_early_checkout
            record.early_minutes = eval_result.early_minutes
            record.overtime_hours = eval_result.overtime_hours
            record.computed_overtime_hours = Decimal(str(eval_result.computed_overtime_hours or 0.0)).quantize(Decimal("0.01"))
            if payload.latitude is not None:
                record.latitude = payload.latitude
            if payload.longitude is not None:
                record.longitude = payload.longitude
            if payload.notes:
                record.notes = f"{record.notes or ''}; Out: {payload.notes}"

        await self.session.flush()
        user_id_for_audit = emp.user_id if emp else None
        await write_audit_log(
            self.session,
            user_id_for_audit,
            "CHECK_OUT",
            payload.ip_address,
            f"Check-Out: Date={record.date} | NetHours={eval_result.working_hours} | Overtime={eval_result.overtime_hours}h | Early={eval_result.is_early_checkout} ({eval_result.early_minutes}m) | GPS={payload.latitude},{payload.longitude}",
            company_id=actual_company_id,
            strict=True,
        )
        await self.session.commit()
        await self.session.refresh(record)

        return record

    @staticmethod
    def _validate_times(start, end):
        if any(t is not None and t.utcoffset() is None for t in (start, end)):
            raise HTTPException(422, "Punch timestamps must include timezone offsets")
        if start and end and end < start:
            raise HTTPException(422, "Checkout cannot precede check-in")

    async def update_attendance(
        self,
        attendance_id: uuid.UUID,
        payload: AttendanceManualUpdateRequest,
        editor_id: uuid.UUID | None = None,
        requester_company_id: uuid.UUID | None = None,
    ) -> Attendance:
        stmt = select(Attendance).where(Attendance.id == attendance_id).with_for_update()
        res = await self.session.execute(stmt)
        record = res.scalar_one_or_none()
        if not record:
            raise HTTPException(404, "Attendance record not found")
        
        # Validate company ownership
        if requester_company_id is not None and record.company_id != requester_company_id:
            raise HTTPException(404, "Attendance record not found")
        
        await assert_attendance_period_editable(
            self.session, record.company_id, record.date, action="modify locked attendance"
        )

        if record.leave_request_id:
            raise HTTPException(409, "Reconcile leave-linked attendance through an approved workflow")
        start = payload.check_in_time or record.check_in_time
        end = payload.check_out_time or record.check_out_time
        self._validate_times(start, end)
        if payload.status is not None and payload.status.lower() not in {"present", "late", "absent", "half_day"}:
            raise HTTPException(422, "Unsupported manual attendance status")
        before = (record.check_in_time, record.check_out_time, record.status, record.working_hours)
        record.check_in_time, record.check_out_time = start, end
        if end:
            from app.attendance.services.checkout_service import AttendanceCheckOutService
            emp = await self._get_employee_non_pii(record.employee_id)
            tz = await get_employee_tz(self.session, emp, fallback_company_tz=await get_company_tz(self.session, str(record.company_id)))
            _, effective_date = await ShiftService(self.session).resolve_for_timestamp(emp, start, tz)
            if effective_date != record.date:
                raise HTTPException(422, "Punch falls outside the attendance business date")
            shift = await AttendanceCheckOutService(self.session)._resolve_checkout_shift(record, emp, tz)
            result = ShiftService(self.session).evaluate_checkout(shift, start, end, record.break_duration or 0.0)
            record.working_hours = result.working_hours
            record.overtime_hours = result.overtime_hours
            record.is_early_checkout = result.is_early_checkout
            record.early_minutes = result.early_minutes
        else:
            record.working_hours = 0.0
            record.overtime_hours = 0.0
        if payload.status is not None:
            record.status = payload.status
        record.attendance_state = AttendanceState.CORRECTED if end else AttendanceState.CHECKED_IN
        record.verified = False
        record.punch_verified_by = "MANUAL"
        await write_audit_log(self.session, editor_id, "ATTENDANCE_UPDATE", None,
            f"ID={attendance_id} Before={before} After={(start, end, record.status, record.working_hours)} Reason={payload.audit_reason[:350]}",
            company_id=record.company_id, strict=True)
        await self.session.commit()
        await self.session.refresh(record)
        return record

    async def delete_attendance(self, attendance_id, requester_company_id=None) -> bool:
        raise HTTPException(409, "Historical attendance cannot be deleted; use an authorized correction")

    async def list_records(
        self,
        company_id: uuid.UUID | None = None,
        employee_id: uuid.UUID | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        status: str | None = None,
        page: int = 1,
        limit: int = 20,
        employee_ids: list[uuid.UUID] | None = None,
        exception: str | None = None,
    ) -> dict[str, Any]:
        stmt = select(Attendance)
        if not company_id and not employee_id:
            return {"total": 0, "page": page, "limit": limit, "items": []}
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        if employee_id:
            stmt = stmt.where(Attendance.employee_id == employee_id)
        if employee_ids is not None:
            stmt = stmt.where(Attendance.employee_id.in_(employee_ids))
        if exception == "late":
            stmt = stmt.where(or_(Attendance.is_late.is_(True), func.lower(Attendance.status) == "late"))
        elif exception == "early":
            stmt = stmt.where(Attendance.is_early_checkout.is_(True))
        elif exception == "missing":
            stmt = stmt.where(Attendance.check_out_time.is_(None), Attendance.scheduled_end < datetime.now(UTC))
        elif exception == "overtime":
            stmt = stmt.where(Attendance.overtime_hours > 0)
        if from_date:
            stmt = stmt.where(Attendance.date >= from_date)
        if to_date:
            stmt = stmt.where(Attendance.date <= to_date)
        if status:
            stmt = stmt.where(Attendance.status.ilike(status))

        total_col = func.count(Attendance.id).over().label("_total_count")
        paged_stmt = (
            stmt.add_columns(total_col)
            .order_by(desc(Attendance.date), Attendance.id)
            .offset((page - 1) * limit)
            .limit(limit)
        )
        raw_rows = (await self.session.execute(paged_stmt)).all()
        if raw_rows:
            items = [r[0] for r in raw_rows]
            total = int(raw_rows[0][1] or 0)
        elif page > 1:
            items = []
            count_stmt = stmt.with_only_columns(func.count(Attendance.id)).order_by(None)
            total = int((await self.session.execute(count_stmt)).scalar() or 0)
        else:
            items = []
            total = 0

        return {
            "total": total,
            "page": page,
            "limit": limit,
            "items": [
                {
                    "id": str(i.id),
                    "employee_id": str(i.employee_id),
                    "date": i.date.isoformat(),
                    "check_in_time": i.check_in_time.isoformat() if i.check_in_time else None,
                    "check_out_time": i.check_out_time.isoformat() if i.check_out_time else None,
                    "status": i.status,
                    "is_late": i.is_late or False,
                    "late_minutes": i.late_minutes or 0,
                    "working_hours": float(i.working_hours or 0.0),
                    "notes": i.notes,
                }
                for i in items
            ],
        }

    async def get_analytics(self, company_id: uuid.UUID | None, target_date: date | None = None) -> dict[str, Any]:
        t_date = target_date or company_today(await get_company_tz(self.session, str(company_id or "")))
        
        # Get total active employees for the company
        from app.models.employee import Employee
        from sqlalchemy import and_
        emp_stmt = select(func.count(Employee.id)).where(
            and_(Employee.company_id == company_id, Employee.is_deleted == False, Employee.status == "ACTIVE")
        ) if company_id else select(func.count(Employee.id))
        emp_res = await self.session.execute(emp_stmt)
        total_active = emp_res.scalar() or 0
        
        # Get attendance records for the date
        stmt = select(Attendance).where(Attendance.date == t_date)
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        records = (await self.session.execute(stmt)).scalars().all()

        total_marked = len(records)
        present = sum(1 for r in records if (r.status or "").lower() in ("present", "late"))
        late = sum(1 for r in records if r.is_late or (r.status or "").lower() == "late")
        avg_hours = sum(float(r.working_hours or 0) for r in records) / total_marked if total_marked > 0 else 0.0
        
        # Attendance rate should be based on total active employees, not just marked
        attendance_rate = round((present / total_active) * 100, 2) if total_active > 0 else 0.0
        
        # Calculate absent employees
        absent = sum(1 for r in records if (r.status or "").lower() == "absent")

        return {
            "date": t_date.isoformat(),
            "total_active_employees": total_active,
            "total_marked": total_marked,
            "present": present,
            "absent": absent,
            "late": late,
            "average_working_hours": round(avg_hours, 2),
            "attendance_rate": attendance_rate,
        }

    async def create_regularization(
        self,
        employee_id: uuid.UUID,
        company_id: uuid.UUID | None,
        payload: AttendanceRegularizationCreateRequest,
    ) -> AttendanceRegularizationRequest:
        await self._locked_employee(employee_id, company_id)
        await assert_attendance_period_editable(
            self.session, company_id, payload.request_date, action="submit attendance regularisation"
        )
        target = (await self.session.execute(select(Attendance).where(
            Attendance.employee_id == employee_id, Attendance.company_id == company_id,
            Attendance.date == payload.request_date,
        ).with_for_update())).scalar_one_or_none()
        if payload.attendance_id and (target is None or target.id != payload.attendance_id):
            raise HTTPException(404, "Attendance record not found")
        pending = (await self.session.execute(select(AttendanceRegularizationRequest.id).where(
            AttendanceRegularizationRequest.company_id == company_id,
            AttendanceRegularizationRequest.employee_id == employee_id,
            AttendanceRegularizationRequest.request_date == payload.request_date,
            AttendanceRegularizationRequest.status == "PENDING",
        ).limit(1))).scalar_one_or_none()
        if pending:
            raise HTTPException(409, "A pending correction already exists")
        if not (payload.requested_check_in or payload.requested_check_out):
            raise HTTPException(422, "At least one requested punch is required")
        self._validate_times(payload.requested_check_in, payload.requested_check_out)

        req = AttendanceRegularizationRequest(
            id=uuid.uuid4(),
            attendance_id=target.id if target else None,
            employee_id=employee_id,
            company_id=company_id,
            request_date=payload.request_date,
            requested_check_in=payload.requested_check_in,
            requested_check_out=payload.requested_check_out,
            reason=payload.reason,
            status="PENDING",
        )
        self.session.add(req)
        
        # Update attendance record state to CORRECTION_PENDING
        # Pending correction is tracked by its own record; do not change punch state.
        
        await self.session.commit()
        await self.session.refresh(req)
        return req

    async def review_regularization(
        self,
        regularization_id: uuid.UUID,
        *,
        decision: str,
        reviewer_id: uuid.UUID | None = None,
        reviewer_role: str = "hr_admin",
        reviewer_company_id: uuid.UUID | None = None,
        remarks: str | None = None,
        delta_days=1,
        amount_paise: int | None = None,
    ) -> AttendanceRegularizationRequest:
        """Review a pending correction. Closed periods require a separate authorized arrears workflow."""
        from app.attendance.services.access_scope import HR_ROLES
        if reviewer_role not in HR_ROLES | {"manager"} or not reviewer_id or not reviewer_company_id:
            raise HTTPException(403, "Unauthorized attendance reviewer")
        req = (await self.session.execute(select(AttendanceRegularizationRequest).where(
            AttendanceRegularizationRequest.id == regularization_id,
            AttendanceRegularizationRequest.company_id == reviewer_company_id,
        ).with_for_update())).scalar_one_or_none()
        if req is None:
            raise HTTPException(404, "Regularization not found")
        if req.status != "PENDING":
            raise HTTPException(409, "Regularization already reviewed")
        employee = await self._locked_employee(req.employee_id, reviewer_company_id)
        reviewer = await self.get_employee_by_user_id(reviewer_id)
        if employee.user_id == reviewer_id:
            raise HTTPException(403, "Self-review is not permitted")
        if reviewer_role == "manager" and (not reviewer or reviewer.company_id != reviewer_company_id or reviewer.id not in {employee.manager_id, employee.reporting_manager_id}):
            raise HTTPException(403, "Employee outside reporting scope")
        decision = decision.upper()
        if decision not in {"APPROVED", "REJECTED"}:
            raise HTTPException(422, "Invalid decision")
        await assert_attendance_period_editable(self.session, req.company_id, req.request_date, action="review attendance correction")
        record = (await self.session.execute(select(Attendance).where(
            Attendance.employee_id == req.employee_id, Attendance.company_id == req.company_id,
            Attendance.date == req.request_date,
        ).with_for_update())).scalar_one_or_none()
        if req.attendance_id and (record is None or record.id != req.attendance_id):
            raise HTTPException(409, "Correction target changed")
        before = None if not record else (record.check_in_time, record.check_out_time, record.status, record.working_hours)
        if decision == "APPROVED":
            if record and record.leave_request_id:
                raise HTTPException(409, "Leave-linked correction requires reconciliation")
            start = req.requested_check_in or (record.check_in_time if record else None)
            end = req.requested_check_out or (record.check_out_time if record else None)
            if not start or not end:
                raise HTTPException(422, "Both effective punch timestamps are required")
            self._validate_times(start, end)
            tz = await get_employee_tz(self.session, employee, fallback_company_tz=await get_company_tz(self.session, str(req.company_id)))
            shift_service = ShiftService(self.session)
            if record:
                from app.attendance.services.checkout_service import AttendanceCheckOutService
                shift = await AttendanceCheckOutService(self.session)._resolve_checkout_shift(record, employee, tz)
            else:
                shift = await shift_service.resolve_for_date(employee, req.request_date, tz)
                record = Attendance(id=uuid.uuid4(), employee_id=req.employee_id, company_id=req.company_id,
                    date=req.request_date, status="Present", check_in_time=start, check_out_time=end,
                    shift_id=shift.shift_id, shift_name=shift.shift_name, shift_source=shift.source,
                    scheduled_start=shift.start_dt, scheduled_end=shift.end_dt,
                    scheduled_net_hours=shift.scheduled_net_hours, scheduled_break_minutes=shift.break_duration_mins)
                self.session.add(record)
            resolved, effective_date = await shift_service.resolve_for_timestamp(employee, start, tz)
            if effective_date != req.request_date:
                raise HTTPException(422, "Check-in does not belong to requested business date")
            result = shift_service.evaluate_checkout(shift, start, end, record.break_duration or 0.0)
            record.check_in_time, record.check_out_time = start, end
            record.working_hours = result.working_hours
            record.overtime_hours = result.overtime_hours
            record.is_early_checkout, record.early_minutes = result.is_early_checkout, result.early_minutes
            checkin = shift_service.evaluate_checkin(shift, start)
            record.is_late, record.late_minutes = checkin.is_late, checkin.late_minutes
            record.status = "Late" if checkin.is_late else "Present"
            record.verified = False
            record.punch_verified_by = "MANUAL"
            record.punch_type = "OUT"
            record.attendance_state = AttendanceState.CORRECTED
            req.attendance_id = record.id
        elif record and record.attendance_state == AttendanceState.CORRECTION_PENDING:
            record.attendance_state = AttendanceState.CHECKED_OUT if record.check_out_time else AttendanceState.CHECKED_IN
        req.status = decision
        req.approver_id = reviewer_id
        req.approved_at = datetime.now(UTC)
        req.remarks = remarks
        await write_audit_log(self.session, reviewer_id, "ATTENDANCE_CORRECTION_REVIEW", None,
            f"Request={req.id} Decision={decision} Before={before} After={None if not record else (record.check_in_time, record.check_out_time, record.status, record.working_hours)}",
            company_id=req.company_id, strict=True)
        await self.session.commit()
        await self.session.refresh(req)
        return req

    async def list_regularizations(
        self,
        company_id: uuid.UUID | None = None,
        employee_id: uuid.UUID | None = None,
        status: str | None = None,
        page: int = 1,
        limit: int = 20,
        employee_ids: list[uuid.UUID] | None = None,
    ) -> dict[str, Any]:
        stmt = select(AttendanceRegularizationRequest)
        if employee_ids is not None:
            stmt = stmt.where(AttendanceRegularizationRequest.employee_id.in_(employee_ids))
        if company_id:
            stmt = stmt.where(AttendanceRegularizationRequest.company_id == company_id)
        if employee_id:
            stmt = stmt.where(AttendanceRegularizationRequest.employee_id == employee_id)
        if status:
            stmt = stmt.where(AttendanceRegularizationRequest.status == status)

        total_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await self.session.execute(total_stmt)).scalar() or 0

        stmt = stmt.order_by(desc(AttendanceRegularizationRequest.created_at)).offset((page - 1) * limit).limit(limit)
        items = (await self.session.execute(stmt)).scalars().all()

        return {
            "total": total,
            "page": page,
            "limit": limit,
            "items": [
                {
                    "id": str(i.id),
                    "employee_id": str(i.employee_id),
                    "request_date": i.request_date.isoformat(),
                    "requested_check_in": i.requested_check_in.isoformat() if i.requested_check_in else None,
                    "requested_check_out": i.requested_check_out.isoformat() if i.requested_check_out else None,
                    "reason": i.reason,
                    "status": i.status,
                    "created_at": i.created_at.isoformat(),
                }
                for i in items
            ],
        }

    async def get_analytics_trends(
        self,
        company_id: uuid.UUID | None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> dict[str, Any]:
        """Get attendance trends over a date range (daily attendance rates)."""
        to_d = to_date or date.today()
        from_d = from_date or (to_d - timedelta(days=29))
        stmt = select(Attendance).where(Attendance.date >= from_d, Attendance.date <= to_d)
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        records = (await self.session.execute(stmt)).scalars().all()

        # Group by date
        from collections import defaultdict
        daily_data = defaultdict(lambda: {"total": 0, "present": 0, "late": 0, "hours": 0.0})
        for r in records:
            d = r.date.isoformat()
            daily_data[d]["total"] += 1
            if (r.status or "").lower() in ("present", "late"):
                daily_data[d]["present"] += 1
            if r.is_late or (r.status or "").lower() == "late":
                daily_data[d]["late"] += 1
            daily_data[d]["hours"] += float(r.working_hours or 0)

        trends = []
        for d in sorted(daily_data.keys()):
            data = daily_data[d]
            rate = round((data["present"] / data["total"]) * 100, 2) if data["total"] > 0 else 0.0
            trends.append({
                "date": d,
                "total_marked": data["total"],
                "present": data["present"],
                "late": data["late"],
                "attendance_rate": rate,
                "average_working_hours": round(data["hours"] / data["total"], 2) if data["total"] > 0 else 0.0,
            })

        return {
            "from_date": from_d.isoformat(),
            "to_date": to_d.isoformat(),
            "trends": trends,
        }

    async def get_analytics_rate(
        self,
        company_id: uuid.UUID | None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> dict[str, Any]:
        """Get overall attendance rate for a date range."""
        to_d = to_date or date.today()
        from_d = from_date or (to_d - timedelta(days=29))
        stmt = select(Attendance).where(Attendance.date >= from_d, Attendance.date <= to_d)
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        records = (await self.session.execute(stmt)).scalars().all()

        total = len(records)
        present = sum(1 for r in records if (r.status or "").lower() in ("present", "late"))
        late = sum(1 for r in records if r.is_late or (r.status or "").lower() == "late")
        avg_hours = sum(float(r.working_hours or 0) for r in records) / total if total > 0 else 0.0

        return {
            "from_date": from_d.isoformat(),
            "to_date": to_d.isoformat(),
            "total_records": total,
            "present": present,
            "late": late,
            "absent": total - present,
            "attendance_rate": round((present / total) * 100, 2) if total > 0 else 0.0,
            "average_working_hours": round(avg_hours, 2),
        }

    async def get_analytics_weekly(
        self,
        company_id: uuid.UUID | None,
        weeks: int = Query(4, ge=1, le=12),
    ) -> dict[str, Any]:
        """Get weekly aggregated attendance data."""
        to_d = date.today()
        from_d = to_d - timedelta(weeks=weeks)
        stmt = select(Attendance).where(Attendance.date >= from_d, Attendance.date <= to_d)
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        records = (await self.session.execute(stmt)).scalars().all()

        # Group by ISO week
        from collections import defaultdict
        weekly_data = defaultdict(lambda: {"total": 0, "present": 0, "late": 0, "hours": 0.0, "days": set()})
        for r in records:
            iso_week = r.date.isocalendar()
            week_key = f"{iso_week.year}-W{iso_week.week:02d}"
            weekly_data[week_key]["total"] += 1
            weekly_data[week_key]["days"].add(r.date)
            if (r.status or "").lower() in ("present", "late"):
                weekly_data[week_key]["present"] += 1
            if r.is_late or (r.status or "").lower() == "late":
                weekly_data[week_key]["late"] += 1
            weekly_data[week_key]["hours"] += float(r.working_hours or 0)

        weekly = []
        for wk in sorted(weekly_data.keys()):
            data = weekly_data[wk]
            working_days = len(data["days"])
            rate = round((data["present"] / data["total"]) * 100, 2) if data["total"] > 0 else 0.0
            weekly.append({
                "week": wk,
                "working_days": working_days,
                "total_records": data["total"],
                "present": data["present"],
                "late": data["late"],
                "attendance_rate": rate,
                "average_working_hours": round(data["hours"] / data["total"], 2) if data["total"] > 0 else 0.0,
            })

        return {
            "weeks": weeks,
            "from_date": from_d.isoformat(),
            "to_date": to_d.isoformat(),
            "weekly": weekly,
        }

    async def get_calendar(
        self,
        company_id: uuid.UUID,
        month: int,
        year: int,
    ) -> dict[str, Any]:
        """Calculate actual calendar data for a given month/year."""
        from calendar import monthrange
        from datetime import date, timedelta
        from sqlalchemy import select, and_
        from app.models.calendar.holiday import HolidayCalendar
        from app.models.employee import Employee
        from app.models.shift import Shift
        from app.attendance.models.attendance import Attendance
        from app.attendance.services.shift_service import ShiftService
        from app.attendance.utils.timezone import company_today, elapsed_seconds, get_company_tz, get_employee_tz
        
        # Get company timezone
        tz = await get_company_tz(self.session, str(company_id))
        
        # Calculate date range for the month
        first_day = date(year, month, 1)
        last_day_num = monthrange(year, month)[1]
        last_day = date(year, month, last_day_num)
        
        from app.services.calendar_service import project_holiday_date
        # Get mandatory non-archived holidays for this company/month (including recurring)
        holiday_stmt = select(HolidayCalendar).where(
            and_(
                HolidayCalendar.company_id == company_id,
                HolidayCalendar.is_archived == False,  # noqa: E712
                HolidayCalendar.is_optional == False,  # noqa: E712
            )
        )
        holiday_res = await self.session.execute(holiday_stmt)
        all_holidays = holiday_res.scalars().all()
        holiday_dates: set[date] = set()
        holiday_names: dict[date, str] = {}
        for h in all_holidays:
            eff_date = (
                project_holiday_date(h.holiday_date, year)
                if h.is_recurring and h.holiday_date.year <= year
                else h.holiday_date
            )
            if first_day <= eff_date <= last_day:
                holiday_dates.add(eff_date)
                holiday_names.setdefault(eff_date, h.holiday_name)
        
        # Get default shift for company to determine working days
        shift_service = ShiftService(self.session)
        default_shift = await shift_service._get_default_shift(company_id)
        
        working_days = 0
        holiday_count = len(holiday_dates)
        daily_data = []
        
        current = first_day
        while current <= last_day:
            is_weekend = current.weekday() >= 5  # Sat=5, Sun=6
            is_holiday = current in holiday_dates
            
            # Determine if it's a working day
            is_working_day = False
            if default_shift:
                weekday_abbr = current.strftime("%a")
                is_working_day = weekday_abbr in default_shift.working_days and not is_holiday
            else:
                # Fallback: Mon-Fri, not holiday
                is_working_day = not is_weekend and not is_holiday
            
            if is_working_day:
                working_days += 1
            
            daily_data.append({
                "date": current.isoformat(),
                "day": current.strftime("%a"),
                "is_working_day": is_working_day,
                "is_holiday": is_holiday,
                "holiday_name": holiday_names.get(current),
                "is_weekend": is_weekend,
            })
            
            current += timedelta(days=1)
        
        return {
            "month": month,
            "year": year,
            "working_days": working_days,
            "holidays": holiday_count,
            "total_days": last_day_num,
            "daily": daily_data,
            "calendar_summary": f"Calculated from company shifts and {holiday_count} holidays",
        }
