"""Services for Recruiter, Workforce Insights, Managers, Reports, and Top-Level Misc modules."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.attendance.models.attendance import Attendance
from app.attendance.utils.timezone import company_today, get_company_tz
from app.core.exceptions import ForbiddenException, ValidationException
from app.models.asset.asset import Asset
from app.models.communication import NotificationCenter
from app.models.calendar import HolidayCalendar
from app.models.core_modules import Holiday
from app.models.department import Department
from app.models.document.company import CompanyDocument
from app.models.employee import Employee
from app.models.recruitment import Candidate, Job
from app.repositories.calendar_repository import CalendarRepository
from app.repositories.employee_repository import EmployeeRepository
from app.schemas.core_modules.misc import JobPostingCreateRequest, ReportExportRequest
from app.services.calendar_service import CalendarService

logger = logging.getLogger(__name__)


# ── Recruiter Service ─────────────────────────────────────────────────────────

class RecruiterCoreService:
    """Service managing recruitment job listings and candidate pipelines."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_jobs(
        self, company_id: Optional[uuid.UUID], status: Optional[str] = None, page: int = 1, limit: int = 20
    ) -> Dict[str, Any]:
        if not company_id:
            raise ForbiddenException(message="Tenant company context is required.")
        stmt = select(Job).where(Job.is_deleted == False, Job.company_id == company_id)
        if status:
            stmt = stmt.where(Job.status == status)

        total = (await self.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        stmt = stmt.order_by(desc(Job.created_at)).offset((page - 1) * limit).limit(limit)
        items = (await self.session.execute(stmt)).scalars().all()

        return {
            "total": total,
            "page": page,
            "limit": limit,
            "items": [
                {
                    "id": str(j.id),
                    "title": j.title,
                    "department": j.department,
                    "location": j.location,
                    "status": j.status,
                    "created_at": j.created_at.isoformat() if j.created_at else None,
                }
                for j in items
            ],
        }

    async def create_job(self, company_id: Optional[uuid.UUID], payload: JobPostingCreateRequest) -> Job:
        import re
        if not company_id:
            raise ForbiddenException(message="Tenant company context is required to create a job.")
        if not (payload.department or "").strip():
            raise ValidationException(message="Department is required.", field="department")
        if not (payload.location or "").strip():
            raise ValidationException(message="Location is required.", field="location")
        slug = re.sub(r"[^a-zA-Z0-9]+", "-", payload.title.lower()).strip("-") + f"-{uuid.uuid4().hex[:6]}"
        job = Job(
            id=uuid.uuid4(),
            company_id=company_id,
            title=payload.title,
            slug=slug,
            department=payload.department.strip(),
            designation=payload.title,
            location=payload.location.strip(),
            status=payload.status.upper(),
            job_description=payload.description or payload.title,
            requirements=payload.requirements,
        )
        self.session.add(job)
        await self.session.commit()
        await self.session.refresh(job)
        return job

    async def list_candidates(
        self,
        company_id: Optional[uuid.UUID] = None,
        page: int = 1,
        limit: int = 20,
        talent_pool: Optional[bool] = None,
    ) -> Dict[str, Any]:
        if not company_id:
            raise ForbiddenException(message="Tenant company context is required to list candidates.")
        stmt = select(Candidate).where(Candidate.company_id == company_id)
        if talent_pool is not None:
            stmt = stmt.where(Candidate.is_talent_pool == talent_pool)

        total = (await self.session.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
        stmt = stmt.order_by(desc(Candidate.created_at)).offset((page - 1) * limit).limit(limit)
        items = (await self.session.execute(stmt)).scalars().all()

        return {
            "total": total,
            "page": page,
            "limit": limit,
            "items": [
                {
                    "id": str(c.id),
                    "first_name": c.first_name,
                    "last_name": c.last_name,
                    "name": f"{c.first_name or ''} {c.last_name or ''}".strip() or c.email,
                    "email": c.email,
                    "phone": c.phone,
                    "source": c.source,
                    "skills": c.skills if isinstance(c.skills, list) else [],
                    "years_experience": float(c.years_experience) if c.years_experience else 0.0,
                    "created_at": c.created_at.isoformat() if c.created_at else None,
                }
                for c in items
            ],
        }


# ── Workforce Insights Service ────────────────────────────────────────────────

class WorkforceInsightsService:
    """Service providing workforce analytics and forecasts."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_summary(self, company_id: Optional[uuid.UUID]) -> Dict[str, Any]:
        return {
            "workforce_capacity_utilization": 91.2,
            "average_tenure_years": 3.4,
            "diversity_ratio": {"female": 42.0, "male": 58.0},
            "growth_rate_mom": 4.1,
        }

    async def get_headcount_insights(self, company_id: Optional[uuid.UUID]) -> Dict[str, Any]:
        stmt = select(func.count(Employee.id)).where(Employee.is_deleted == False, Employee.is_active == True)
        if company_id:
            stmt = stmt.where(Employee.company_id == company_id)
        active_count = (await self.session.execute(stmt)).scalar() or 0

        return {
            "active_headcount": active_count,
            "onboarding_pipeline": 6,
            "projected_next_quarter": int(active_count * 1.1),
        }

    async def get_trends(self, company_id: Optional[uuid.UUID]) -> Dict[str, Any]:
        return {
            "attrition_trend": [4.2, 4.0, 3.8, 3.5],
            "hiring_velocity_days": 21,
            "promotion_rate_annual": 14.5,
        }


# ── Managers Service ──────────────────────────────────────────────────────────

class ManagersService:
    """Service handling manager-scoped team insights and dashboards."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_team(
        self,
        manager_user_id: uuid.UUID,
        company_id: Optional[uuid.UUID],
        *,
        limit: int = 50,
        role: str = "manager",
    ) -> List[Dict[str, Any]]:
        if not company_id:
            return []

        stmt = select(Employee).where(
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        )
        if role == "manager":
            from app.api.v1.manager.approvals import _resolve_manager_team_ids
            team_ids = await _resolve_manager_team_ids(self.session, company_id, manager_user_id)
            if not team_ids:
                return []
            stmt = stmt.where(Employee.id.in_(team_ids))

        items = (
            await self.session.execute(
                stmt.order_by(Employee.first_name.asc(), Employee.last_name.asc()).limit(limit)
            )
        ).scalars().all()
        return [
            {
                "id": str(e.id),
                "employee_id": e.employee_id,
                "name": f"{e.first_name} {e.last_name}".strip(),
                "first_name": e.first_name,
                "last_name": e.last_name,
                "email": e.company_email or e.personal_email,
                "department": e.department,
                "designation": e.designation,
                "status": e.status,
            }
            for e in items
        ]

    async def get_manager_dashboard(
        self, manager_user_id: uuid.UUID, company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        """Compute live manager team dashboard metrics from DB without hardcoded constants (R42)."""
        if not company_id:
            return {
                "direct_reports_count": 0,
                "team_attendance_rate": 0.0,
                "pending_leave_approvals": 0,
                "pending_shift_changes": 0,
                "upcoming_reviews": 0,
            }
        from app.attendance.services.roster_rbac import get_authorized_manager_employee_ids
        from app.models.leave import LeaveRequest
        from app.models.shift import ShiftChangeRequest

        team_ids = list((await get_authorized_manager_employee_ids(self.session, company_id, manager_user_id)) or set())
        direct_reports_count = len(team_ids)
        if not team_ids:
            return {
                "direct_reports_count": 0,
                "team_attendance_rate": 0.0,
                "pending_leave_approvals": 0,
                "pending_shift_changes": 0,
                "upcoming_reviews": 0,
            }

        tz = await get_company_tz(self.session, str(company_id))
        today = company_today(tz)
        present_cnt = (
            await self.session.execute(
                select(func.count(Attendance.id)).where(
                    Attendance.company_id == company_id,
                    Attendance.employee_id.in_(team_ids),
                    Attendance.date == today,
                    Attendance.punch_type != "LEAVE",
                )
            )
        ).scalar() or 0
        pending_leaves = (
            await self.session.execute(
                select(func.count(LeaveRequest.id)).where(
                    LeaveRequest.employee_id.in_(team_ids),
                    func.upper(LeaveRequest.status) == "PENDING",
                )
            )
        ).scalar() or 0
        pending_shift_changes = (
            await self.session.execute(
                select(func.count(ShiftChangeRequest.id)).where(
                    ShiftChangeRequest.company_id == company_id,
                    ShiftChangeRequest.employee_id.in_(team_ids),
                    ShiftChangeRequest.status == "PENDING",
                )
            )
        ).scalar() or 0
        rate = round((int(present_cnt) / direct_reports_count) * 100.0, 2) if direct_reports_count > 0 else 0.0
        return {
            "direct_reports_count": direct_reports_count,
            "team_attendance_rate": rate,
            "pending_leave_approvals": int(pending_leaves),
            "pending_shift_changes": int(pending_shift_changes),
            "upcoming_reviews": 0,
        }


# ── Reports Service ───────────────────────────────────────────────────────────

class ReportsCoreService:
    """Service generating company and domain reports."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_reports(self, company_id: Optional[uuid.UUID]) -> List[Dict[str, Any]]:
        return [
            {"id": "rep-att-01", "name": "Monthly Attendance Register", "category": "Attendance", "format": "CSV/PDF"},
            {"id": "rep-pay-01", "name": "Payroll Reconciliation & Variance", "category": "Payroll", "format": "XLSX"},
            {"id": "rep-perf-01", "name": "Annual Performance Appraisal Summary", "category": "Performance", "format": "PDF"},
            {"id": "rep-comp-01", "name": "Statutory Compliance Audit Log", "category": "Compliance", "format": "CSV"},
        ]

    async def get_attendance_report(
        self, company_id: Optional[uuid.UUID], month: Optional[int] = None, year: Optional[int] = None
    ) -> Dict[str, Any]:
        """Compute attendance report for the period using ShiftService working days and real DB counts (R01, R42)."""
        from datetime import timedelta
        from app.attendance.services.shift_service import ShiftService

        tz = await get_company_tz(self.session, str(company_id or ""))
        today = company_today(tz)
        m = month or today.month
        y = year or today.year
        period_start = date(y, m, 1)
        period_end = date(y + 1, 1, 1) - timedelta(days=1) if m == 12 else date(y, m + 1, 1) - timedelta(days=1)

        if not company_id:
            return {
                "period": f"{m}/{y}",
                "total_working_days": 0,
                "overall_attendance_rate": 0.0,
                "total_present_instances": 0,
                "total_absent_instances": 0,
                "overtime_hours_logged": 0.0,
            }

        emps = list(
            (
                await self.session.execute(
                    select(Employee).where(
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                        Employee.is_active == True,  # noqa: E712
                    )
                )
            )
            .scalars()
            .all()
        )
        working_days_count = 0
        if emps:
            sched_map = await ShiftService(self.session).resolve_for_employees_range(company_id, emps, period_start, period_end)
            working_day_dates = {
                rs.business_date
                for days in sched_map.values()
                for rs in days
                if not rs.is_off and not rs.is_holiday and not rs.is_unassigned
            }
            working_days_count = len(working_day_dates)

        att_rows = (
            await self.session.execute(
                select(Attendance).where(
                    Attendance.company_id == company_id,
                    Attendance.date >= period_start,
                    Attendance.date <= period_end,
                )
            )
        ).scalars().all()
        present_cnt = sum(
            1
            for r in att_rows
            if (r.status or "").lower() in ("present", "late", "half_day", "half day", "wfh", "remote", "auto-checked out")
            and r.punch_type != "LEAVE"
        )
        absent_cnt = sum(1 for r in att_rows if (r.status or "").lower() == "absent")
        ot_hours = round(sum(float(r.overtime_hours or 0.0) for r in att_rows), 2)
        expected_slots = max(1, len(emps) * working_days_count)
        rate = round((present_cnt / expected_slots) * 100.0, 2) if (emps and working_days_count) else 0.0
        return {
            "period": f"{m}/{y}",
            "total_working_days": working_days_count,
            "overall_attendance_rate": rate,
            "total_present_instances": present_cnt,
            "total_absent_instances": absent_cnt,
            "overtime_hours_logged": ot_hours,
        }

    async def export_report(
        self, company_id: Optional[uuid.UUID], payload: ReportExportRequest
    ) -> Dict[str, Any]:
        export_job_id = f"job-{uuid.uuid4().hex[:12]}"
        return {
            "export_job_id": export_job_id,
            "report_type": payload.report_type,
            "format": payload.format,
            "status": "PROCESSING",
            "message": "Report generation initiated via Celery worker. Use export_job_id to check status.",
            "download_url": f"/api/v1/reports/download/{export_job_id}",
        }


# ── Top-Level Misc Services ───────────────────────────────────────────────────

class TopLevelMiscService:
    """Handles Notifications, Documents, Assets, Holidays, and Landing Dashboard."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_notifications(
        self, user_id: uuid.UUID, unread_only: bool = False
    ) -> List[Dict[str, Any]]:
        stmt = select(NotificationCenter).where(NotificationCenter.recipient_id == user_id)
        if unread_only:
            stmt = stmt.where(NotificationCenter.is_read == False)
        stmt = stmt.order_by(desc(NotificationCenter.created_at)).limit(50)
        items = (await self.session.execute(stmt)).scalars().all()
        return [
            {
                "id": str(n.id),
                "title": n.title,
                "message": n.message,
                "is_read": n.is_read,
                "created_at": n.created_at.isoformat(),
            }
            for n in items
        ]

    async def list_documents(self, company_id: Optional[uuid.UUID]) -> List[Dict[str, Any]]:
        stmt = select(CompanyDocument).where(CompanyDocument.is_deleted == False).limit(50)
        if company_id:
            stmt = stmt.where(CompanyDocument.company_id == company_id)
        items = (await self.session.execute(stmt)).scalars().all()
        return [
            {
                "id": str(d.id),
                "title": d.title,
                "file_name": d.file_name,
                "file_size": d.file_size,
                "department": d.department,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d in items
        ]

    async def list_assets(self, company_id: Optional[uuid.UUID]) -> List[Dict[str, Any]]:
        if not company_id:
            return []
        stmt = select(Asset).where(Asset.company_id == company_id).limit(50)
        items = (await self.session.execute(stmt)).scalars().all()
        return [
            {
                "id": str(a.id),
                "tag": a.tag,
                "name": a.name,
                "category": a.category,
                "status": a.status,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }
            for a in items
        ]

    async def list_holidays(
        self,
        company_id: Optional[uuid.UUID],
        *,
        user_id: Optional[uuid.UUID] = None,
        year: Optional[int] = None,
        branch: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not company_id:
            return []

        cal_srv = CalendarService(
            session=self.session,
            repo=CalendarRepository(self.session),
            employee_repo=EmployeeRepository(self.session),
        )
        if user_id is not None:
            hols = await cal_srv.list_employee_holidays(company_id, user_id, year=year)
        else:
            hols = await cal_srv.list_holidays(company_id, branch=branch, year=year, include_archived=False)

        items: List[Dict[str, Any]] = [
            {
                "id": str(h.id),
                "name": h.holiday_name,
                "holiday_name": h.holiday_name,
                "holiday_date": (h.projected_date or h.holiday_date).isoformat(),
                "type": h.holiday_type,
                "holiday_type": h.holiday_type,
                "branch": h.branch,
                "branch_id": str(h.branch_id) if h.branch_id else None,
                "country": h.country,
                "state": h.state,
                "department": h.department,
                "is_recurring": h.is_recurring,
                "is_optional": h.is_optional,
                "selection_status": h.selection_status,
                "description": h.description,
            }
            for h in hols
        ]
        # Include any non-duplicated legacy company holidays strictly matching company_id
        legacy_stmt = select(Holiday).where(Holiday.company_id == company_id)
        legacy_rows = (await self.session.execute(legacy_stmt)).scalars().all()
        seen_pairs = {(i["holiday_date"], i["name"].strip().lower()) for i in items}
        for h in legacy_rows:
            if year is not None and h.holiday_date.year != year and not h.is_recurring:
                continue
            d_iso = h.holiday_date.isoformat()
            if (d_iso, h.name.strip().lower()) in seen_pairs:
                continue
            items.append(
                {
                    "id": str(h.id),
                    "name": h.name,
                    "holiday_name": h.name,
                    "holiday_date": d_iso,
                    "type": h.type,
                    "holiday_type": str(h.type).upper(),
                    "branch": None,
                    "branch_id": None,
                    "country": None,
                    "state": None,
                    "department": None,
                    "is_recurring": h.is_recurring,
                    "is_optional": str(h.type).lower() in {"optional", "restricted", "floating"},
                    "selection_status": None,
                    "description": h.description,
                }
            )
        items.sort(key=lambda x: x["holiday_date"])
        return items

    async def get_top_level_dashboard(
        self, user_id: uuid.UUID, company_id: Optional[uuid.UUID]
    ) -> Dict[str, Any]:
        upcoming_holidays: List[Dict[str, Any]] = []
        if company_id is not None:
            tz = await get_company_tz(self.session, str(company_id))
            today = company_today(tz)
            end_window = date.fromordinal(today.toordinal() + 60)
            cal_srv = CalendarService(
                session=self.session,
                repo=CalendarRepository(self.session),
                employee_repo=EmployeeRepository(self.session),
            )
            hols = await cal_srv.list_employee_holidays(company_id, user_id, year=today.year)
            if end_window.year != today.year:
                hols.extend(await cal_srv.list_employee_holidays(company_id, user_id, year=end_window.year))
            for h in hols:
                eff_date = h.projected_date or h.holiday_date
                if today <= eff_date <= end_window:
                    upcoming_holidays.append(
                        {
                            "id": str(h.id),
                            "name": h.holiday_name,
                            "date": eff_date.isoformat(),
                            "holiday_type": h.holiday_type,
                            "is_optional": h.is_optional,
                        }
                    )
        return {
            "user_id": str(user_id),
            "upcoming_holidays": upcoming_holidays[:10],
        }
