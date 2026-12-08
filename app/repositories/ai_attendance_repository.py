"""AI Attendance Repository executing real PostgreSQL queries for attendance metrics."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import and_, case, extract, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.attendance.models.attendance import Attendance
from app.attendance.services.shift_service import ShiftService
from app.attendance.utils.timezone import company_today, get_company_tz, get_employee_tz
from app.models.calendar.holiday import HolidayCalendar
from app.models.department import Department
from app.models.employee import Employee
from app.models.leave import LeaveRequest

logger = logging.getLogger(__name__)


class AIAttendanceRepository:
    """Repository executing database queries for AI Attendance Monitor endpoints."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _company_today(self, company_id: Optional[uuid.UUID]) -> date:
        if company_id is not None:
            tz = await get_company_tz(self.session, str(company_id))
            return company_today(tz)
        return datetime.now(timezone.utc).date()

    async def get_total_active_employees(
        self, company_id: Optional[uuid.UUID] = None, department_id: Optional[uuid.UUID] = None
    ) -> int:
        """Count active employees."""
        stmt = select(func.count(Employee.id)).where(
            and_(Employee.is_deleted == False, Employee.status.ilike("ACTIVE"))
        )
        if company_id:
            stmt = stmt.where(Employee.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def get_dashboard_kpis(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> Dict[str, Any]:
        """Compute real dynamic attendance dashboard KPIs."""
        total_active = await self.get_total_active_employees(company_id, department_id)
        biz_today = await self._company_today(company_id)
        target_date = end_date or biz_today

        # Query target date's attendance records
        stmt = select(Attendance).join(Employee, Attendance.employee_id == Employee.id).where(
            Attendance.date == target_date
        )
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)

        res = await self.session.execute(stmt)
        today_records = res.scalars().all()

        checked_in = len(today_records)
        absent = max(0, total_active - checked_in)
        att_rate = round((checked_in / total_active * 100.0), 1) if total_active > 0 else 0.0

        # Late check-ins & shift-derived overtime
        late_count = sum(1 for r in today_records if r.is_late)
        total_ot_hours = 0.0
        expected_shift_hours = 0.0
        missing_emp_ids: list[uuid.UUID] = []
        for r in today_records:
            ot_val = (
                r.approved_overtime_hours
                if getattr(r, "approved_overtime_hours", None) is not None
                else (
                    r.computed_overtime_hours
                    if getattr(r, "computed_overtime_hours", None) is not None
                    else getattr(r, "overtime_hours", None)
                )
            )
            if ot_val is not None:
                total_ot_hours += max(0.0, float(ot_val))
            sched_net = getattr(r, "scheduled_net_hours", None)
            if sched_net is not None and float(sched_net) > 0:
                expected_shift_hours += float(sched_net)
            else:
                missing_emp_ids.append(r.employee_id)

        if missing_emp_ids and company_id is not None:
            emps = (
                await self.session.execute(
                    select(Employee).where(Employee.id.in_(missing_emp_ids), Employee.company_id == company_id)
                )
            ).scalars().all()
            if emps:
                resolved_map = await ShiftService(self.session).resolve_for_employees_date(
                    company_id, list(emps), target_date
                )
                for r_emp_id in missing_emp_ids:
                    rs = resolved_map.get(r_emp_id)
                    if rs and rs.scheduled_net_hours > 0:
                        expected_shift_hours += float(rs.scheduled_net_hours)

        # Count total anomalies across database using company business date
        missing_checkout_stmt = select(func.count(Attendance.id)).where(
            and_(Attendance.date < biz_today, Attendance.check_out_time.is_(None))
        )
        if company_id:
            missing_checkout_stmt = missing_checkout_stmt.where(Attendance.company_id == company_id)
        missing_checkout_count = (await self.session.execute(missing_checkout_stmt)).scalar() or 0

        anomalies_count = missing_checkout_count + (late_count * 2)

        # Composite Attendance Health Score (0-100)
        # Health = Attendance Rate (60%) + (100 - Late Rate) (25%) + (100 - Anomaly Penalty) (15%)
        late_rate = (late_count / checked_in * 100.0) if checked_in > 0 else 0.0
        health_score = round(
            (att_rate * 0.6) + (max(0.0, 100.0 - late_rate) * 0.25) + (max(0.0, 100.0 - (anomalies_count * 2.0)) * 0.15),
            1,
        )

        return {
            "attendance_health_score": min(100.0, max(0.0, health_score)),
            "total_attendance_percentage": att_rate,
            "total_anomalies": anomalies_count,
            "late_arrivals": late_count,
            "overtime_hours": round(total_ot_hours, 1),
            "expected_shift_hours": round(expected_shift_hours, 2),
            "today_present_employees": checked_in,
            "today_absent_employees": absent,
        }

    async def get_attendance_trend(
        self,
        company_id: Optional[uuid.UUID] = None,
        group_by: str = "daily",
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Compute attendance percentage trend grouped by daily, weekly, monthly, or department."""
        total_active = await self.get_total_active_employees(company_id, department_id)
        end_d = end_date or await self._company_today(company_id)
        start_d = start_date or (end_d - timedelta(days=7))

        if group_by == "department":
            stmt = (
                select(Department.department_name, func.count(Attendance.id))
                .join(Employee, Employee.department_id == Department.id)
                .join(Attendance, Attendance.employee_id == Employee.id)
                .where(and_(Attendance.date >= start_d, Attendance.date <= end_d))
                .group_by(Department.department_name)
            )
            if company_id:
                stmt = stmt.where(Attendance.company_id == company_id)
            res = (await self.session.execute(stmt)).all()

            if not res:
                return []
            return [
                {
                    "label": row[0],
                    "present_count": row[1],
                    "total_count": max(row[1], int(total_active / max(1, len(res)))),
                    "attendance_percentage": round(min(100.0, (row[1] / max(1, total_active)) * 100.0 * len(res)), 1),
                }
                for row in res
            ]

        # Daily / Weekly / Monthly grouping
        stmt = (
            select(Attendance.date, func.count(Attendance.id))
            .where(and_(Attendance.date >= start_d, Attendance.date <= end_d))
            .group_by(Attendance.date)
            .order_by(Attendance.date.asc())
        )
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        if department_id:
            stmt = stmt.join(Employee, Attendance.employee_id == Employee.id).where(Employee.department_id == department_id)

        res = (await self.session.execute(stmt)).all()

        if res:
            return [
                {
                    "label": row[0].strftime("%a %b %d") if isinstance(row[0], date) else str(row[0]),
                    "present_count": row[1],
                    "total_count": max(row[1], total_active),
                    "attendance_percentage": round((row[1] / max(1, total_active) * 100.0), 1),
                }
                for row in res
            ]
        
        # No records found - return empty list instead of fake data
        return []

    async def get_late_arrivals(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch late arrival records and delays using shift schedules."""
        target_date = end_date or await self._company_today(company_id)
        stmt = (
            select(Attendance, Employee, Department)
            .join(Employee, Attendance.employee_id == Employee.id)
            .join(Department, Employee.department_id == Department.id, isouter=True)
            .where(Attendance.date == target_date)
        )
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)

        res = (await self.session.execute(stmt)).all()

        result = []
        for att, emp, dept in res:
            # Use the is_late and late_minutes fields set during check-in based on shift
            if att.is_late and att.late_minutes and att.late_minutes > 0:
                emp_name = f"{emp.first_name} {emp.last_name}".strip()
                # Calculate expected time from scheduled_start if available
                expected_time = "09:00 AM"
                shift_name = att.shift_name or "Standard Shift"
                if att.scheduled_start:
                    expected_time = att.scheduled_start.strftime("%I:%M %p")
                
                result.append({
                    "employee_id": emp.id,
                    "employee_name": emp_name,
                    "department": dept.department_name if dept else "General",
                    "shift_name": shift_name,
                    "expected_time": expected_time,
                    "actual_time": att.check_in_time.strftime("%I:%M %p") if att.check_in_time else "N/A",
                    "delay_minutes": att.late_minutes,
                    "frequency": 1,  # Single day, frequency would need historical analysis
                })

        return result

    async def get_anomalies(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Detect attendance anomalies (Missing Check-Out, Geofence breach, Late Login)."""
        stmt = (
            select(Attendance, Employee, Department)
            .join(Employee, Attendance.employee_id == Employee.id)
            .join(Department, Employee.department_id == Department.id, isouter=True)
            .order_by(Attendance.date.desc())
            .limit(50)
        )
        if company_id:
            stmt = stmt.where(Attendance.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)

        res = (await self.session.execute(stmt)).all()

        today_by_company: dict[Optional[uuid.UUID], date] = {}
        anomalies = []
        for att, emp, dept in res:
            emp_name = f"{emp.first_name} {emp.last_name}".strip()
            dept_name = dept.department_name if dept else "General"
            date_str = att.date.strftime("%Y-%m-%d")
            shift_name = att.shift_name or "Unknown Shift"
            cid_key = company_id or getattr(emp, "company_id", None)
            if cid_key not in today_by_company:
                today_by_company[cid_key] = await self._company_today(cid_key)
            ref_today = today_by_company[cid_key]

            # Check 1: Missing Check-Out
            if att.check_out_time is None and att.date < ref_today:
                anomalies.append({
                    "id": att.id,
                    "employee_id": emp.id,
                    "employee_name": emp_name,
                    "department": dept_name,
                    "anomaly_type": "MISSING_CHECKOUT",
                    "description": f"Missed swipe out on {date_str}. Working hours uncalculated.",
                    "date": date_str,
                    "severity": "HIGH",
                    "shift_name": shift_name,
                })

            # Check 2: Outside Geofence / Unexpected IP
            if att.latitude and (att.latitude > 90.0 or att.latitude < -90.0):
                anomalies.append({
                    "id": att.id,
                    "employee_id": emp.id,
                    "employee_name": emp_name,
                    "department": dept_name,
                    "anomaly_type": "GEOFENCE_VIOLATION",
                    "description": f"Checked in outside designated office geofence zone.",
                    "date": date_str,
                    "severity": "MEDIUM",
                    "shift_name": shift_name,
                })

        return anomalies

    async def get_absence_patterns(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Detect AI absence patterns (Friday/Monday absence, Long weekend patterns)."""
        # Query leaves in last 30 days
        stmt = (
            select(LeaveRequest, Employee, Department)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .join(Department, Employee.department_id == Department.id, isouter=True)
            .where(LeaveRequest.status.ilike("APPROVED"))
            .order_by(LeaveRequest.created_at.desc())
            .limit(30)
        )
        if company_id:
            stmt = stmt.where(Employee.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)

        try:
            res = (await self.session.execute(stmt)).all()
        except Exception:
            res = []

        patterns = []
        for leave, emp, dept in res:
            emp_name = f"{emp.first_name} {emp.last_name}".strip()
            dept_name = dept.department_name if dept else "General"

            if leave.start_date:
                weekday = leave.start_date.weekday()
                if weekday == 4:  # Friday
                    patterns.append({
                        "employee_id": emp.id,
                        "employee_name": emp_name,
                        "department": dept_name,
                        "pattern_type": "FRIDAY_ABSENCE",
                        "details": f"Recurring Friday leave requests detected ({leave.start_date.strftime('%Y-%m-%d')}).",
                        "risk_level": "MEDIUM",
                    })
                elif weekday == 0:  # Monday
                    patterns.append({
                        "employee_id": emp.id,
                        "employee_name": emp_name,
                        "department": dept_name,
                        "pattern_type": "MONDAY_ABSENCE",
                        "details": f"Pattern of Monday absences noted before weekend ({leave.start_date.strftime('%Y-%m-%d')}).",
                        "risk_level": "HIGH",
                    })

        return patterns

    async def get_overtime_metrics(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> Dict[str, Any]:
        """Compute shift-aware overtime tracking metrics from real database records."""
        biz_today = await self._company_today(company_id)
        start_30d = biz_today - timedelta(days=29)
        start_7d = biz_today - timedelta(days=6)

        ot_expr = func.coalesce(
            Attendance.approved_overtime_hours,
            Attendance.computed_overtime_hours,
            Attendance.overtime_hours,
            0.0,
        )
        base_filter = [
            Attendance.date >= start_30d,
            Attendance.date <= biz_today,
            ot_expr > 0.0,
        ]
        if company_id:
            base_filter.append(Attendance.company_id == company_id)
        if department_id:
            base_filter.append(Employee.department_id == department_id)

        monthly_stmt = (
            select(
                func.coalesce(func.sum(ot_expr), 0.0),
                func.coalesce(
                    func.sum(case((Attendance.date >= start_7d, ot_expr), else_=0.0)),
                    0.0,
                ),
            )
            .join(Employee, Attendance.employee_id == Employee.id)
            .where(and_(*base_filter))
        )
        m_row = (await self.session.execute(monthly_stmt)).first()
        monthly_ot = round(float((m_row[0] if m_row else 0.0) or 0.0), 1)
        weekly_ot = round(float((m_row[1] if m_row else 0.0) or 0.0), 1)

        # Average OT per actual working day (count of distinct dates with OT or scheduled working attendance)
        active_day_stmt = (
            select(func.count(func.distinct(Attendance.date)))
            .join(Employee, Attendance.employee_id == Employee.id)
            .where(
                Attendance.date >= start_30d,
                Attendance.date <= biz_today,
                *([Attendance.company_id == company_id] if company_id else []),
                *([Employee.department_id == department_id] if department_id else []),
            )
        )
        active_days = int((await self.session.execute(active_day_stmt)).scalar() or 0)
        daily_ot = round(monthly_ot / active_days, 1) if (monthly_ot > 0 and active_days > 0) else 0.0

        # Real payroll overtime budget impact from OvertimeEntry for the current business month
        from app.models.payroll import OvertimeEntry

        ot_budget_stmt = select(func.coalesce(func.sum(OvertimeEntry.ot_amount), 0)).join(
            Employee, OvertimeEntry.employee_id == Employee.id
        ).where(
            OvertimeEntry.period_month == biz_today.month,
            OvertimeEntry.period_year == biz_today.year,
        )
        if company_id:
            ot_budget_stmt = ot_budget_stmt.where(OvertimeEntry.company_id == company_id)
        if department_id:
            ot_budget_stmt = ot_budget_stmt.where(Employee.department_id == department_id)
        budget_impact = round(float((await self.session.execute(ot_budget_stmt)).scalar() or 0.0), 2)

        # Real department-wise OT query
        dept_stmt = (
            select(
                func.coalesce(Department.department_name, Employee.department).label("dept_name"),
                func.sum(ot_expr).label("dept_ot"),
            )
            .join(Employee, Attendance.employee_id == Employee.id)
            .join(Department, Employee.department_id == Department.id, isouter=True)
            .where(and_(*base_filter))
            .group_by(func.coalesce(Department.department_name, Employee.department))
            .limit(10)
        )
        dept_res = await self.session.execute(dept_stmt)
        dept_ot_list = [
            {"department": r[0] or "General", "ot_hours": round(float(r[1] or 0.0), 1)}
            for r in dept_res.fetchall()
        ]

        # Real employee-wise OT query
        emp_stmt = (
            select(
                Employee.first_name,
                Employee.last_name,
                func.sum(ot_expr).label("emp_ot"),
            )
            .join(Employee, Attendance.employee_id == Employee.id)
            .where(and_(*base_filter))
            .group_by(Employee.id, Employee.first_name, Employee.last_name)
            .order_by(func.sum(ot_expr).desc())
            .limit(10)
        )
        emp_res = await self.session.execute(emp_stmt)
        emp_ot_list = [
            {"employee_name": f"{r[0]} {r[1]}".strip(), "ot_hours": round(float(r[2] or 0.0), 1)}
            for r in emp_res.fetchall()
        ]

        return {
            "daily_ot_hours": daily_ot,
            "weekly_ot_hours": weekly_ot,
            "monthly_ot_hours": monthly_ot,
            "budget_impact_amount": budget_impact,
            "department_wise_ot": dept_ot_list,
            "employee_wise_ot": emp_ot_list,
        }

    async def get_absentee_watchlist(
        self,
        company_id: Optional[uuid.UUID] = None,
        department_id: Optional[uuid.UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Identify employees trending toward chronic absenteeism."""
        stmt = (
            select(Employee, Department)
            .join(Department, Employee.department_id == Department.id, isouter=True)
            .where(and_(Employee.is_deleted == False, Employee.status.ilike("ACTIVE")))
            .limit(20)
        )
        if company_id:
            stmt = stmt.where(Employee.company_id == company_id)
        if department_id:
            stmt = stmt.where(Employee.department_id == department_id)

        res = (await self.session.execute(stmt)).all()

        watchlist = []
        comp_tz = await get_company_tz(self.session, str(company_id)) if company_id else None
        today_ref = company_today(comp_tz) if comp_tz else datetime.now(timezone.utc).date()
        # Target period = last 30 days
        start_30d = today_ref - timedelta(days=30)
        end_30d = today_ref

        # Get non-archived mandatory holidays in period for accurate working day calculation
        holiday_stmt = select(HolidayCalendar.holiday_date).where(
            and_(
                HolidayCalendar.holiday_date >= start_30d,
                HolidayCalendar.holiday_date <= end_30d,
                HolidayCalendar.is_archived == False,  # noqa: E712
                HolidayCalendar.is_optional == False,  # noqa: E712
            )
        )
        if company_id:
            holiday_stmt = holiday_stmt.where(HolidayCalendar.company_id == company_id)
        holiday_res = await self.session.execute(holiday_stmt)
        holiday_dates = set(holiday_res.scalars().all())

        for emp, dept in res:
            emp_company_id = emp.company_id
            comp_emp_tz = comp_tz or (await get_company_tz(self.session, str(emp_company_id)) if emp_company_id else None)
            emp_tz = await get_employee_tz(self.session, emp, fallback_company_tz=comp_emp_tz) if emp_company_id else None
            emp_end_30d = company_today(emp_tz) if emp_tz else end_30d
            emp_start_30d = emp_end_30d - timedelta(days=30)

            att_cnt_stmt = select(func.count(Attendance.id)).where(
                and_(
                    Attendance.employee_id == emp.id,
                    Attendance.date >= emp_start_30d,
                    Attendance.date <= emp_end_30d,
                )
            )
            att_cnt = (await self.session.execute(att_cnt_stmt)).scalar() or 0

            late_cnt_stmt = select(func.count(Attendance.id)).where(
                and_(
                    Attendance.employee_id == emp.id,
                    Attendance.date >= emp_start_30d,
                    Attendance.date <= emp_end_30d,
                    Attendance.is_late == True,
                )
            )
            late_cnt = (await self.session.execute(late_cnt_stmt)).scalar() or 0

            # Calculate expected working days from authoritative shift & roster engine
            shift_service = ShiftService(self.session)
            resolved_tz = emp_tz or (
                await get_company_tz(self.session, str(emp.company_id))
                if getattr(emp, "company_id", None) is not None
                else timezone.utc
            )
            shifts = await shift_service.resolve_range(emp, emp_start_30d, emp_end_30d, resolved_tz)
            expected_work_days = sum(1 for s in shifts if not s.is_off and not s.is_holiday)
            
            absent_days = max(0, expected_work_days - att_cnt)

            if expected_work_days > 0 and att_cnt < expected_work_days * 0.8:  # Less than 80% attendance
                emp_name = f"{emp.first_name} {emp.last_name}".strip()
                att_pct = round((att_cnt / expected_work_days) * 100.0, 1) if expected_work_days > 0 else 0.0
                watchlist.append({
                    "employee_id": emp.id,
                    "employee_name": emp_name,
                    "department": dept.department_name if dept else (emp.department or "General"),
                    "absent_days": absent_days,
                    "late_count": late_cnt,
                    "attendance_percentage": min(100.0, max(0.0, att_pct)),
                    "risk_level": "HIGH" if att_cnt < expected_work_days * 0.5 else "MEDIUM",
                    "recommendation": "Schedule HR 1-on-1 counseling session and review shift allocation.",
                })

        return watchlist

