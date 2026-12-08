"""Timesheet management business logic layer."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundException, BadRequestException, ConflictException, ForbiddenException
from app.models.employee import Employee
from app.models.timesheet import Timesheet
from app.repositories.timesheet_repository import TimesheetRepository
from app.schemas.timesheet import TimesheetEntryCreate

logger = logging.getLogger(__name__)


class TimesheetService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = TimesheetRepository(session)

    @staticmethod
    def _validate_week(week_start_date: date) -> None:
        if week_start_date.weekday() != 0:
            raise BadRequestException(message="Week start date must be a Monday.")

    @staticmethod
    def _validate_entries(entries_data: list[TimesheetEntryCreate]) -> None:
        totals = [Decimal("0")] * 7
        projects: set[str] = set()
        for entry in entries_data:
            project = entry.project_id.strip()
            if not project or project in projects:
                raise BadRequestException(message="Each project must appear once per week.")
            projects.add(project)
            for index, hours in enumerate((entry.monday_hours, entry.tuesday_hours, entry.wednesday_hours,
                                            entry.thursday_hours, entry.friday_hours, entry.saturday_hours,
                                            entry.sunday_hours)):
                if not hours.is_finite() or hours < 0 or hours > 24:
                    raise BadRequestException(message="Daily hours must be between 0 and 24.")
                totals[index] += hours
        if any(hours > 24 for hours in totals):
            raise BadRequestException(message="Combined project hours cannot exceed 24 per day.")

    async def get_or_create_weekly_timesheet(
        self,
        employee_id: uuid.UUID,
        week_start_date: date,
        company_id: uuid.UUID
    ) -> Timesheet:
        self._validate_week(week_start_date)
        # Verify employee belongs to company
        emp_stmt = select(Employee).where(
            Employee.id == employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False
        ).with_for_update(of=Employee)
        emp_res = await self.session.execute(emp_stmt)
        employee = emp_res.scalar_one_or_none()
        if not employee:
            raise NotFoundException(message="Employee not found in this company.")

        timesheet = await self.repo.get_timesheet_by_week(employee_id, week_start_date, company_id)
        if not timesheet:
            timesheet = await self.repo.create_timesheet(
                employee_id=employee_id,
                week_start_date=week_start_date,
                status="DRAFT"
            )
            await self.session.commit()
            await self.session.refresh(timesheet)
        return timesheet

    @staticmethod
    def _daily_totals_from_entries(entries_data: Sequence[Any]) -> list[Decimal]:
        fields = (
            "monday_hours",
            "tuesday_hours",
            "wednesday_hours",
            "thursday_hours",
            "friday_hours",
            "saturday_hours",
            "sunday_hours",
        )
        return [
            sum((Decimal(str(getattr(entry, fld) or 0)) for entry in entries_data), Decimal("0"))
            for fld in fields
        ]

    async def _validate_roster_and_shift_bounds(
        self,
        employee: Employee,
        company_id: uuid.UUID,
        week_start_date: date,
        daily_totals: Sequence[Decimal],
    ) -> None:
        """Validate timesheet hours against canonical roster, holidays, leave & policy limits (R39)."""
        if not isinstance(self.session, AsyncSession):
            return

        from app.attendance.models.attendance import Attendance
        from app.attendance.services.roster_compliance_service import get_effective_roster_policy
        from app.attendance.services.shift_service import ShiftService

        week_end_date = week_start_date + timedelta(days=6)
        resolved_map = await ShiftService(self.session).resolve_for_employees_range(
            company_id,
            [employee],
            week_start_date,
            week_end_date,
        )
        resolved_by_date = {r.business_date: r for r in resolved_map.get(employee.id, [])}
        policy = await get_effective_roster_policy(
            self.session,
            company_id,
            branch_id=getattr(employee, "branch_id", None),
            department_id=getattr(employee, "department_id", None),
        )

        att_stmt = select(Attendance).where(
            Attendance.company_id == company_id,
            Attendance.employee_id == employee.id,
            Attendance.date >= week_start_date,
            Attendance.date <= week_end_date,
            Attendance.verified.is_(True),
        )
        att_rows = (await self.session.execute(att_stmt)).scalars().all()
        verified_work_dates: set[date] = set()
        verified_hours_by_date: dict[date, Decimal] = {}
        for att in att_rows:
            status_upper = str(getattr(att, "status", "") or "").upper()
            punch_type = str(getattr(att, "punch_type", "") or "").upper()
            if punch_type == "LEAVE" or status_upper in {"ABSENT", "LOP", "UNPAID"}:
                continue
            verified_work_dates.add(att.date)
            verified_hours_by_date[att.date] = max(
                verified_hours_by_date.get(att.date, Decimal("0")),
                Decimal(str(getattr(att, "working_hours", 0) or 0)),
            )

        for idx, day_hours in enumerate(daily_totals):
            if day_hours <= Decimal("0"):
                continue
            target_d = week_start_date + timedelta(days=idx)
            rs = resolved_by_date.get(target_d)
            if rs is not None:
                if rs.off_reason in {"PRE_JOINING", "POST_EXIT", "INACTIVE"}:
                    raise BadRequestException(
                        message=(
                            f"Cannot log timesheet hours on {target_d.isoformat()}: "
                            f"employee is not active on this date ({rs.off_reason})."
                        )
                    )
                if (
                    rs.source == "APPROVED_LEAVE"
                    and str(rs.leave_duration_type or "FULL_DAY").upper()
                    not in {"HALF_DAY", "FIRST_HALF", "SECOND_HALF", "PARTIAL_DAY", "HOURLY"}
                    and target_d not in verified_work_dates
                ):
                    raise BadRequestException(
                        message=f"Cannot log timesheet hours on {target_d.isoformat()}: employee is on approved leave."
                    )
                if (
                    (rs.is_holiday and not rs.is_holiday_work_override)
                    or (rs.is_off and rs.off_reason in {"WEEKLY_OFF", "OFF"})
                ) and target_d not in verified_work_dates:
                    day_kind = "holiday" if rs.is_holiday else "scheduled weekly off"
                    raise BadRequestException(
                        message=(
                            f"Cannot log timesheet hours on {target_d.isoformat()}: "
                            f"{day_kind} has no verified attendance or work override."
                        )
                    )
                if policy.max_daily_hours is not None:
                    allowed_daily = max(
                        Decimal(str(policy.max_daily_hours)),
                        Decimal(str(rs.scheduled_net_hours or 0)),
                        verified_hours_by_date.get(target_d, Decimal("0")),
                    )
                    if day_hours > allowed_daily:
                        raise BadRequestException(
                            message=(
                                f"Logged hours ({day_hours}) on {target_d.isoformat()} "
                                f"exceed maximum permitted daily hours ({allowed_daily})."
                            )
                        )

        if policy.max_weekly_hours is not None:
            total_week_hours = sum(daily_totals, Decimal("0"))
            allowed_weekly = max(
                Decimal(str(policy.max_weekly_hours)),
                sum(verified_hours_by_date.values(), Decimal("0")),
            )
            if total_week_hours > allowed_weekly:
                raise BadRequestException(
                    message=(
                        f"Total weekly hours ({total_week_hours}) exceed maximum permitted weekly limit "
                        f"({allowed_weekly})."
                    )
                )

    async def save_timesheet_entries(
        self,
        employee_id: uuid.UUID,
        week_start_date: date,
        entries_data: list[TimesheetEntryCreate],
        company_id: uuid.UUID
    ) -> Timesheet:
        self._validate_week(week_start_date)
        self._validate_entries(entries_data)
        # Verify employee belongs to company
        emp_stmt = select(Employee).where(
            Employee.id == employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False
        ).with_for_update(of=Employee)
        emp_res = await self.session.execute(emp_stmt)
        employee = emp_res.scalar_one_or_none()
        if not employee:
            raise NotFoundException(message="Employee not found in this company.")

        await self._validate_roster_and_shift_bounds(
            employee,
            company_id,
            week_start_date,
            self._daily_totals_from_entries(entries_data),
        )

        timesheet = await self.repo.get_timesheet_by_week(employee_id, week_start_date, company_id, for_update=True)
        if not timesheet:
            timesheet = await self.repo.create_timesheet(
                employee_id=employee_id,
                week_start_date=week_start_date,
                status="DRAFT"
            )
            # Fetch back or flush to ensure timesheet.id is generated
            await self.session.flush()
        else:
            if timesheet.status not in ("DRAFT", "REJECTED"):
                raise ConflictException(message="Cannot edit timesheet after submission.")

            # Delete old entries
            await self.repo.delete_timesheet_entries(timesheet.id, company_id)

        # Create new entries
        for entry in entries_data:
            await self.repo.create_timesheet_entry(
                timesheet_id=timesheet.id,
                project_id=entry.project_id,
                monday_hours=entry.monday_hours,
                tuesday_hours=entry.tuesday_hours,
                wednesday_hours=entry.wednesday_hours,
                thursday_hours=entry.thursday_hours,
                friday_hours=entry.friday_hours,
                saturday_hours=entry.saturday_hours,
                sunday_hours=entry.sunday_hours,
                description=entry.description
            )

        timesheet.status = "DRAFT"
        await self.session.commit()
        await self.session.refresh(timesheet)
        return timesheet

    async def submit_timesheet(
        self,
        employee_id: uuid.UUID,
        week_start_date: date,
        company_id: uuid.UUID
    ) -> Timesheet:
        self._validate_week(week_start_date)
        # Verify employee belongs to company
        emp_stmt = select(Employee).where(
            Employee.id == employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False
        )
        emp_res = await self.session.execute(emp_stmt)
        employee = emp_res.scalar_one_or_none()
        if not employee:
            raise NotFoundException(message="Employee not found in this company.")

        await self._validate_roster_and_shift_bounds(
            employee,
            company_id,
            week_start_date,
            self._daily_totals_from_entries(entries_data),
        )

        timesheet = await self.repo.get_timesheet_by_week(employee_id, week_start_date, company_id, for_update=True)
        if not timesheet:
            raise NotFoundException(message="Timesheet not found.")

        if timesheet.status not in ("DRAFT", "REJECTED"):
            raise ConflictException(message="Timesheet is already submitted or approved.")

        # Validate total hours > 0
        total_hours = Decimal("0")
        daily_totals = [Decimal("0")] * 7
        projects: set[str] = set()
        for entry in timesheet.entries:
            if entry.project_id in projects:
                raise BadRequestException(message="Duplicate project entry.")
            projects.add(entry.project_id)
            for index, hours in enumerate((entry.monday_hours, entry.tuesday_hours, entry.wednesday_hours,
                                            entry.thursday_hours, entry.friday_hours, entry.saturday_hours,
                                            entry.sunday_hours)):
                daily_totals[index] += hours
            total_hours += (
                entry.monday_hours + entry.tuesday_hours + entry.wednesday_hours +
                entry.thursday_hours + entry.friday_hours + entry.saturday_hours +
                entry.sunday_hours
            )

        if any(hours < 0 or hours > 24 for hours in daily_totals):
            raise BadRequestException(message="Combined project hours must be between 0 and 24 per day.")
        if total_hours == 0:
            raise BadRequestException(message="Cannot submit an empty timesheet.")

        await self._validate_roster_and_shift_bounds(
            employee,
            company_id,
            week_start_date,
            daily_totals,
        )

        timesheet.status = "PENDING"
        timesheet.submitted_at = datetime.now(timezone.utc)
        await self.session.commit()
        await self.session.refresh(timesheet)
        return timesheet

    async def get_employee_timesheet_history(
        self,
        employee_id: uuid.UUID,
        company_id: uuid.UUID
    ) -> list[Timesheet]:
        # Verify employee belongs to company
        emp_stmt = select(Employee).where(
            Employee.id == employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted == False
        )
        emp_res = await self.session.execute(emp_stmt)
        employee = emp_res.scalar_one_or_none()
        if not employee:
            raise NotFoundException(message="Employee not found in this company.")

        return await self.repo.get_timesheets_for_employee(employee_id, company_id)

    async def get_pending_timesheets_for_review(
        self,
        company_id: uuid.UUID,
        reviewer_employee_id: uuid.UUID,
        reviewer_role: str
    ) -> list[Timesheet]:
        return await self.repo.get_timesheets_for_review(
            company_id=company_id,
            reviewer_employee_id=reviewer_employee_id,
            reviewer_role=reviewer_role
        )

    async def get_pending_timesheets_page(self, company_id: uuid.UUID, reviewer_employee_id: uuid.UUID,
                                          reviewer_role: str, offset: int, limit: int) -> tuple[list[Timesheet], int]:
        rows = await self.repo.get_timesheets_for_review(company_id, reviewer_employee_id, reviewer_role,
                                                         offset=offset, limit=limit)
        total = await self.repo.count_pending_timesheets(company_id, reviewer_employee_id, reviewer_role)
        return rows, total

    async def review_timesheet(
        self,
        timesheet_id: uuid.UUID,
        status: str,
        approved_by_id: uuid.UUID,
        rejection_reason: str | None = None,
        company_id: uuid.UUID | None = None,
        reviewer_employee_id: uuid.UUID | None = None,
        reviewer_role: str | None = None
    ) -> Timesheet:
        if not company_id or not reviewer_employee_id or reviewer_role not in ("hr_admin", "manager"):
            raise ForbiddenException(message="Timesheet review access denied.")
        # Fetch with tenant isolation
        timesheet = await self.repo.get_timesheet_by_id(timesheet_id, company_id, for_update=True)
        if not timesheet:
            raise NotFoundException(message="Timesheet not found.")

        # Verify the timesheet's employee belongs to the company
        emp_stmt = select(Employee).where(
            Employee.id == timesheet.employee_id,
            Employee.company_id == company_id,
            Employee.is_deleted.is_(False),
            Employee.is_active.is_(True),
        )
        emp_res = await self.session.execute(emp_stmt)
        target_employee = emp_res.scalar_one_or_none()
        if not target_employee:
            raise NotFoundException(message="Timesheet not found in this company.")

        if timesheet.status != "PENDING":
            raise ConflictException(message="Timesheet is not in PENDING state.")

        # Prevent self-approval
        if reviewer_employee_id and timesheet.employee_id == reviewer_employee_id:
            raise ForbiddenException(message="Cannot approve or reject your own timesheet.")

        # Validate reviewer authority
        if reviewer_role == "manager" and not (
            target_employee.manager_id == reviewer_employee_id or
            target_employee.reporting_manager_id == reviewer_employee_id
        ):
            raise ForbiddenException(message="Not authorized to review this employee's timesheet.")

        # Validate status
        if status not in ("APPROVED", "REJECTED"):
            raise BadRequestException(message="Invalid review status. Must be APPROVED or REJECTED.")

        if status == "REJECTED" and not rejection_reason:
            raise BadRequestException(message="Rejection reason is required.")

        timesheet.status = status
        if status == "APPROVED":
            timesheet.approved_by_id = approved_by_id
            timesheet.rejection_reason = None
        elif status == "REJECTED":
            timesheet.rejection_reason = rejection_reason
            timesheet.approved_by_id = None

        await self.session.commit()
        await self.session.refresh(timesheet)
        return timesheet
