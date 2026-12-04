"""Timesheet Repository: async database operations for timesheets."""

from __future__ import annotations

import logging
import uuid
from datetime import date

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.timesheet import Timesheet, TimesheetEntry
from app.models.employee import Employee

logger = logging.getLogger(__name__)


class TimesheetRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_timesheet_by_id(self, timesheet_id: uuid.UUID, company_id: uuid.UUID, *, for_update: bool = False) -> Timesheet | None:
        stmt = (
            select(Timesheet)
            .join(Employee, Timesheet.employee_id == Employee.id)
            .where(Timesheet.id == timesheet_id)
            .options(selectinload(Timesheet.entries))
        )
        stmt = stmt.where(Employee.company_id == company_id, Employee.is_deleted.is_(False))
        if for_update:
            stmt = stmt.with_for_update(of=Timesheet)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_timesheet_by_week(self, employee_id: uuid.UUID, week_start_date: date, company_id: uuid.UUID, *, for_update: bool = False) -> Timesheet | None:
        stmt = (
            select(Timesheet)
            .join(Employee, Timesheet.employee_id == Employee.id)
            .where(
                and_(
                    Timesheet.employee_id == employee_id,
                    Timesheet.week_start_date == week_start_date
                )
            )
            .options(selectinload(Timesheet.entries))
        )
        stmt = stmt.where(Employee.company_id == company_id, Employee.is_deleted.is_(False))
        if for_update:
            stmt = stmt.with_for_update(of=Timesheet)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_timesheets_for_employee(self, employee_id: uuid.UUID, company_id: uuid.UUID) -> list[Timesheet]:
        stmt = (
            select(Timesheet)
            .join(Employee, Timesheet.employee_id == Employee.id)
            .where(Timesheet.employee_id == employee_id)
            .order_by(Timesheet.week_start_date.desc())
            .options(selectinload(Timesheet.entries))
        )
        stmt = stmt.where(Employee.company_id == company_id, Employee.is_deleted.is_(False))
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def get_pending_timesheets(self, company_id: uuid.UUID, manager_employee_id: uuid.UUID | None = None, role: str | None = None, *, offset: int = 0, limit: int | None = None) -> list[Timesheet]:
        """Get pending timesheets with tenant isolation and role-based filtering.
        
        Args:
            company_id: Company UUID for tenant isolation
            manager_employee_id: Employee ID of the manager (for manager role filtering)
            role: Authorized reviewer role (hr_admin or manager).
        """
        stmt = (
            select(Timesheet)
            .join(Employee, Timesheet.employee_id == Employee.id)
            .where(
                and_(
                    Timesheet.status == "PENDING",
                    Employee.company_id == company_id,
                    Employee.is_deleted.is_(False),
                    Employee.is_active.is_(True),
                )
            )
            .order_by(Timesheet.week_start_date.desc(), Timesheet.id)
            .options(
                selectinload(Timesheet.entries),
                selectinload(Timesheet.employee)
            )
        )

        if manager_employee_id is not None:
            stmt = stmt.where(Employee.id != manager_employee_id)
        if role == "manager":
            if manager_employee_id is None:
                return []
            # The employee model stores both direct reporting links.
            stmt = stmt.where(
                or_(
                    Employee.manager_id == manager_employee_id,
                    Employee.reporting_manager_id == manager_employee_id
                )
            )
        elif role != "hr_admin":
            return []

        if limit is not None:
            stmt = stmt.offset(offset).limit(limit)
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def count_pending_timesheets(self, company_id: uuid.UUID, reviewer_employee_id: uuid.UUID, role: str) -> int:
        if role not in ("hr_admin", "manager"):
            return 0
        stmt = select(func.count(Timesheet.id)).join(Employee, Timesheet.employee_id == Employee.id).where(
            Timesheet.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted.is_(False),
            Employee.is_active.is_(True),
            Employee.id != reviewer_employee_id,
        )
        if role == "manager":
            stmt = stmt.where(or_(Employee.manager_id == reviewer_employee_id,
                                  Employee.reporting_manager_id == reviewer_employee_id))
        return (await self.session.execute(stmt)).scalar_one()

    async def create_timesheet(self, **kwargs) -> Timesheet:
        timesheet = Timesheet(**kwargs)
        self.session.add(timesheet)
        return timesheet

    async def create_timesheet_entry(self, **kwargs) -> TimesheetEntry:
        entry = TimesheetEntry(**kwargs)
        self.session.add(entry)
        return entry

    async def delete_timesheet_entries(self, timesheet_id: uuid.UUID, company_id: uuid.UUID) -> None:
        from sqlalchemy import delete
        await self.session.execute(
            delete(TimesheetEntry).where(
                TimesheetEntry.timesheet_id == timesheet_id,
                TimesheetEntry.timesheet_id.in_(
                    select(Timesheet.id).join(Employee, Timesheet.employee_id == Employee.id)
                    .where(Employee.company_id == company_id)
                ),
            )
        )

    async def get_timesheets_for_review(
        self,
        company_id: uuid.UUID,
        reviewer_employee_id: uuid.UUID,
        reviewer_role: str,
        *,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[Timesheet]:
        """Get timesheets that the reviewer is authorized to review."""
        if reviewer_role == "hr_admin":
            return await self.get_pending_timesheets(company_id=company_id, manager_employee_id=reviewer_employee_id, role=reviewer_role, offset=offset, limit=limit)
        elif reviewer_role.lower() == "manager":
            # Manager can only review their team's timesheets
            return await self.get_pending_timesheets(
                company_id=company_id,
                manager_employee_id=reviewer_employee_id,
                role="manager",
                offset=offset,
                limit=limit,
            )
        return []
