"""Database repository for daily Face Attendance session checks."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select, and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.attendance.models.attendance import Attendance, AttendanceState
from app.attendance.models.attendance_session import AttendanceSession
from app.models.employee import Employee

# Restrict Employee projections in attendance paths to non-PII operational columns
# so daily check-in/today/history/team endpoints never touch encrypted national IDs.
_ATTENDANCE_EMPLOYEE_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.profile_photo_url,
    Employee.department,
    Employee.department_id,
    Employee.designation,
    Employee.branch,
    Employee.branch_id,
    Employee.work_location,
    Employee.timezone,
    Employee.state_code,
    Employee.work_mode,
    Employee.shift,
    Employee.shift_id,
    Employee.status,
    Employee.employment_status,
    Employee.joining_date,
    Employee.deactivated_at,
    Employee.role_metadata,
    Employee.is_active,
    Employee.is_deleted,
    Employee.manager_id,
    Employee.reporting_manager_id,
    Employee.is_face_enrolled,
    Employee.face_embedding,
    Employee.face_enrolled_at,
    Employee.verification_status,
)


class AttendanceRepository:
    """Encapsulates session check database operations for Daily Face Attendance."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_active_session(
        self,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        for_update: bool = False,
    ) -> Optional[Attendance]:
        """Finds the most recent check-in record without a checkout timestamp.

        Orders by check_in_time DESC to handle legacy duplicates gracefully.
        """
        conditions = [Attendance.employee_id == employee_id, Attendance.check_out_time.is_(None)]
        if company_id is not None:
            conditions.append(Attendance.company_id == company_id)
        stmt = select(Attendance).where(and_(*conditions)).order_by(Attendance.check_in_time.desc())
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_record_by_id(
        self,
        attendance_id: uuid.UUID,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        for_update: bool = False,
    ) -> Optional[Attendance]:
        """Finds an attendance record by ID scoped to employee and company."""
        conditions = [Attendance.id == attendance_id, Attendance.employee_id == employee_id]
        if company_id is not None:
            conditions.append(Attendance.company_id == company_id)
        stmt = select(Attendance).where(and_(*conditions))
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_active_session_with_details(self, employee_id: uuid.UUID) -> Optional[dict]:
        """Finds the most recent active session and returns detailed info for frontend sync."""
        stmt = select(Attendance).where(
            and_(Attendance.employee_id == employee_id, Attendance.check_out_time.is_(None))
        ).order_by(Attendance.check_in_time.desc())
        res = await self.db.execute(stmt)
        session = res.scalars().first()
        if not session:
            return None
        return {
            "session_id": str(session.id),
            "check_in_time": session.check_in_time.isoformat() if session.check_in_time else None,
            "status": session.status,
            "date": session.date.isoformat() if session.date else None,
            "shift_name": session.shift_name,
            "is_late": session.is_late,
            "scheduled_start": session.scheduled_start.isoformat() if session.scheduled_start else None,
            "scheduled_end": session.scheduled_end.isoformat() if session.scheduled_end else None,
            "scheduled_break_minutes": session.scheduled_break_minutes,
            "scheduled_net_hours": session.scheduled_net_hours,
        }

    async def auto_close_stale_session(
        self,
        employee_id: uuid.UUID,
        company_tz,
        max_shift_hours: Optional[int] = None,
        company_id: Optional[uuid.UUID] = None,
        company_settings: Optional[dict] = None,
    ) -> Optional[Attendance]:
        """Auto-close an expired active session using shift schedule + grace policy.

        Replaces naive previous-day checks so overnight shifts stay open across
        midnight until shift completion + configured grace window, and acquires a
        row lock so concurrent checkouts cannot race. Does not fabricate worked hours.
        """
        from app.attendance.utils.session_expiry import (
            compute_session_expiry_utc,
            resolve_auto_close_policy,
        )

        policy = resolve_auto_close_policy(company_settings)
        if not policy["enabled"]:
            return None

        active_session = await self.get_active_session(
            employee_id, company_id=company_id, for_update=True
        )
        if not active_session or active_session.check_out_time is not None:
            return None

        now_utc = datetime.now(timezone.utc)
        check_in_utc = (
            active_session.check_in_time.astimezone(timezone.utc)
            if active_session.check_in_time and active_session.check_in_time.tzinfo
            else (active_session.check_in_time.replace(tzinfo=timezone.utc) if active_session.check_in_time else now_utc)
        )
        check_in_local = check_in_utc.astimezone(company_tz)
        session_date = check_in_local.date()

        effective_max_hours = (
            max_shift_hours if max_shift_hours is not None else policy["max_shift_hours"]
        )
        expiry_utc = compute_session_expiry_utc(
            check_in_time=check_in_utc,
            scheduled_end=active_session.scheduled_end,
            company_tz=company_tz,
            max_shift_hours=effective_max_hours,
            post_shift_grace_hours=policy["post_shift_grace_hours"],
        )

        if now_utc <= expiry_utc:
            return None

        from app.attendance.services.validation_service import assert_attendance_period_editable
        await assert_attendance_period_editable(self.db, active_session.company_id, active_session.date, action="auto close attendance")
        auto_close_time = min(now_utc, expiry_utc)
        if active_session.scheduled_end:
            scheduled_end_utc = (
                active_session.scheduled_end.astimezone(timezone.utc)
                if active_session.scheduled_end.tzinfo
                else active_session.scheduled_end.replace(tzinfo=timezone.utc)
            )
            if check_in_utc <= scheduled_end_utc <= now_utc:
                auto_close_time = scheduled_end_utc

        stmt = (
            update(Attendance)
            .where(and_(Attendance.id == active_session.id, Attendance.check_out_time.is_(None)))
            .values(
                check_out_time=auto_close_time,
                working_hours=0.0,
                overtime_hours=0.0,
                is_early_checkout=False,
                early_minutes=0,
                status="Auto-Checked Out",
                attendance_state=AttendanceState.AUTO_CHECKED_OUT,
                notes=(active_session.notes or "")
                + f" [Auto-closed: stale session from {session_date.isoformat()}; hours=0 pending regularization]",
                auto_closed=True,
                auto_closed_at=now_utc,
            )
            .returning(Attendance.id)
        )
        updated_id = (await self.db.execute(stmt)).scalar_one_or_none()
        if not updated_id:
            return None
        await self.db.flush()
        await self.db.refresh(active_session)
        return active_session

    async def get_employee_by_id_for_update(
        self,
        employee_id: uuid.UUID,
        company_id: uuid.UUID,
    ) -> Optional[Employee]:
        """Locks employee row with FOR UPDATE for serialized enrollment/check-in state."""
        stmt = (
            select(Employee)
            .where(
                and_(
                    Employee.id == employee_id,
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                )
            )
            .options(load_only(*_ATTENDANCE_EMPLOYEE_COLUMNS))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_open_attendance_session(
        self,
        attendance_id: uuid.UUID,
        for_update: bool = False,
    ) -> Optional[AttendanceSession]:
        """Return the currently open AttendanceSession (check_out_time IS NULL) for an attendance row."""
        stmt = (
            select(AttendanceSession)
            .where(
                and_(
                    AttendanceSession.attendance_id == attendance_id,
                    AttendanceSession.check_out_time.is_(None),
                )
            )
            .order_by(AttendanceSession.session_number.desc())
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_open_session_for_employee(
        self,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        for_update: bool = False,
    ) -> Optional[AttendanceSession]:
        """Return the currently open AttendanceSession for an employee."""
        conditions = [
            AttendanceSession.employee_id == employee_id,
            AttendanceSession.check_out_time.is_(None),
        ]
        if company_id is not None:
            conditions.append(AttendanceSession.company_id == company_id)
        stmt = (
            select(AttendanceSession)
            .where(and_(*conditions))
            .order_by(AttendanceSession.check_in_time.desc())
        )
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_sessions_for_attendance(
        self,
        attendance_id: uuid.UUID,
    ) -> list[AttendanceSession]:
        """Return all AttendanceSession rows for a daily attendance record ordered by session_number."""
        stmt = (
            select(AttendanceSession)
            .where(AttendanceSession.attendance_id == attendance_id)
            .order_by(AttendanceSession.session_number.asc())
        )
        res = await self.db.execute(stmt)
        return list(res.scalars().all())

    async def get_record_by_date(self, employee_id: uuid.UUID, dt: date) -> Optional[Attendance]:
        """Finds attendance record for a specific employee on a specific date."""
        stmt = select(Attendance).where(
            and_(Attendance.employee_id == employee_id, Attendance.date == dt)
        )
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_employee_by_user_id(self, user_id: uuid.UUID) -> Optional[Employee]:
        """Finds employee profile linked to user account ID."""
        stmt = (
            select(Employee)
            .where(and_(Employee.user_id == user_id, Employee.is_deleted == False))
            .options(load_only(*_ATTENDANCE_EMPLOYEE_COLUMNS))
        )
        res = await self.db.execute(stmt)
        return res.scalars().first()

    async def get_team_reporting_employees(self, manager_id: uuid.UUID, company_id: uuid.UUID) -> list[Employee]:
        """Gets active employees reporting directly to manager."""
        stmt = (
            select(Employee)
            .where(
                and_(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    or_(Employee.manager_id == manager_id, Employee.reporting_manager_id == manager_id),
                )
            )
            .options(load_only(*_ATTENDANCE_EMPLOYEE_COLUMNS))
        )
        res = await self.db.execute(stmt)
        return list(res.scalars().all())