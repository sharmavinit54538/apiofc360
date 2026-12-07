"""Leave Repository: async database queries for Leave Requests and Policies."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, noload, selectinload

from app.models.department import Department
from app.models.leave import LeaveRequest
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.employee import Employee
from app.models.user import User

logger = logging.getLogger(__name__)

# Strictly non-PII columns required by leave workflows, list DTOs, and LeaveRequest properties.
_LEAVE_EMPLOYEE_SAFE_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.department,
    Employee.department_id,
    Employee.designation,
    Employee.reporting_manager_id,
    Employee.manager_id,
)


def _employee_safe_options() -> tuple[Any, ...]:
    return (
        load_only(*_LEAVE_EMPLOYEE_SAFE_COLUMNS),
        selectinload(Employee.department_rel).load_only(
            Department.id,
            Department.department_name,
        ),
    )


def _leave_request_load_options() -> tuple[Any, ...]:
    return (
        selectinload(LeaveRequest.employee).options(*_employee_safe_options()),
        selectinload(LeaveRequest.reviewed_by)
        .load_only(User.id, User.name)
        .noload(User.company),
    )


class LeaveRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_leave_by_id(self, leave_id: uuid.UUID, for_update: bool = False) -> LeaveRequest | None:
        stmt = (
            select(LeaveRequest)
            .where(LeaveRequest.id == leave_id)
            .options(*_leave_request_load_options())
        )
        if for_update:
            stmt = stmt.with_for_update()
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_leaves_for_employee(
        self, employee_id: uuid.UUID, limit: int = 100, offset: int = 0
    ) -> list[LeaveRequest]:
        stmt = (
            select(LeaveRequest)
            .where(LeaveRequest.employee_id == employee_id)
            .options(*_leave_request_load_options())
            .order_by(LeaveRequest.start_date.desc(), LeaveRequest.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def count_leaves_for_employee(self, employee_id: uuid.UUID) -> int:
        stmt = select(func.count(LeaveRequest.id)).where(LeaveRequest.employee_id == employee_id)
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def get_pending_leaves(
        self, company_id: uuid.UUID, manager_employee_id: uuid.UUID | None = None, limit: int = 100, offset: int = 0
    ) -> list[LeaveRequest]:
        conditions = [
            LeaveRequest.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if manager_employee_id:
            conditions.append(
                or_(
                    Employee.reporting_manager_id == manager_employee_id,
                    Employee.manager_id == manager_employee_id,
                )
            )

        stmt = (
            select(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*conditions))
            .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.asc())
            .options(*_leave_request_load_options())
            .limit(limit)
            .offset(offset)
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def count_pending_leaves(self, company_id: uuid.UUID, manager_employee_id: uuid.UUID | None = None) -> int:
        conditions = [
            LeaveRequest.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if manager_employee_id:
            conditions.append(
                or_(
                    Employee.reporting_manager_id == manager_employee_id,
                    Employee.manager_id == manager_employee_id,
                )
            )

        stmt = (
            select(func.count(LeaveRequest.id))
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*conditions))
        )
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def check_leave_overlap(
        self, employee_id: uuid.UUID, start_date: date, end_date: date, exclude_leave_id: uuid.UUID | None = None,
        duration_type: str = "FULL_DAY",
    ) -> bool:
        stmt = (
            select(LeaveRequest.start_date, LeaveRequest.end_date, LeaveRequest.duration_type)
            .where(
                and_(
                    LeaveRequest.employee_id == employee_id,
                    LeaveRequest.status.in_(["PENDING", "APPROVED"]),
                    LeaveRequest.start_date <= end_date,
                    LeaveRequest.end_date >= start_date,
                )
            )
        )
        if exclude_leave_id:
            stmt = stmt.where(LeaveRequest.id != exclude_leave_id)
        res = await self.session.execute(stmt)
        # HALF_DAY has no side in the legacy contract, so it occupies the first
        # half. Mixed multi-day half_day_dates have no side either; they
        # conservatively occupy their entire calendar range.
        def bounds(first: date, last: date, kind: str) -> tuple[int, int]:
            lower = (first - date(2000, 1, 1)).days * 2
            upper = (last - date(2000, 1, 1)).days * 2 + 2
            if first == last and kind in ("HALF_DAY", "FIRST_HALF"):
                upper = lower + 1
            elif first == last and kind == "SECOND_HALF":
                lower += 1
            return lower, upper

        requested_start, requested_end = bounds(start_date, end_date, duration_type)
        for row in res:
            occupied_start, occupied_end = bounds(row.start_date, row.end_date, row.duration_type)
            if requested_start < occupied_end and occupied_start < requested_end:
                return True
        return False

    async def get_employee_leave_policies(self, employee_id: uuid.UUID) -> list[EmployeeLeavePolicy]:
        stmt = select(EmployeeLeavePolicy).where(EmployeeLeavePolicy.employee_id == employee_id)
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def get_employee_leave_policy_by_type(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        target_date: date | None = None,
        for_update: bool = False,
    ) -> EmployeeLeavePolicy | None:
        conditions = [
            EmployeeLeavePolicy.employee_id == employee_id,
            EmployeeLeavePolicy.leave_type == leave_type,
        ]
        if target_date:
            conditions.extend([
                or_(EmployeeLeavePolicy.effective_from == None, EmployeeLeavePolicy.effective_from <= target_date),
                or_(EmployeeLeavePolicy.effective_to == None, EmployeeLeavePolicy.effective_to >= target_date),
            ])

        stmt = select(EmployeeLeavePolicy).where(and_(*conditions))
        if for_update:
            stmt = stmt.with_for_update()
        # Prefer the policy active on target_date (effective_from <= target_date <= effective_to)
        # If multiple, prefer the one with latest effective_from
        stmt = stmt.order_by(
            EmployeeLeavePolicy.effective_from.desc().nullslast(),
            EmployeeLeavePolicy.created_at.desc()
        ).limit(1)

        res = await self.session.execute(stmt)
        return res.scalars().first()

    async def get_employee_leave_policy_by_type_for_date(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        target_date: date,
        for_update: bool = False,
    ) -> EmployeeLeavePolicy | None:
        """Get policy that is active on target_date (effective_from <= target_date <= effective_to)."""
        conditions = [
            EmployeeLeavePolicy.employee_id == employee_id,
            EmployeeLeavePolicy.leave_type == leave_type,
            or_(EmployeeLeavePolicy.effective_from == None, EmployeeLeavePolicy.effective_from <= target_date),
            or_(EmployeeLeavePolicy.effective_to == None, EmployeeLeavePolicy.effective_to >= target_date),
        ]

        stmt = select(EmployeeLeavePolicy).where(and_(*conditions))
        if for_update:
            stmt = stmt.with_for_update()
        stmt = stmt.order_by(
            EmployeeLeavePolicy.effective_from.desc().nullslast(),
            EmployeeLeavePolicy.created_at.desc()
        ).limit(1)

        res = await self.session.execute(stmt)
        return res.scalars().first()

    async def ensure_employee_leave_policy(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        total_days: Decimal,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> EmployeeLeavePolicy:
        """Insert default policy with ON CONFLICT DO NOTHING, then retrieve it."""
        bind = getattr(self.session, "bind", None)
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "postgresql")

        if dialect_name == "postgresql":
            stmt = (
                pg_insert(EmployeeLeavePolicy)
                .values(
                    id=uuid.uuid4(),
                    employee_id=employee_id,
                    leave_type=leave_type,
                    total_days=total_days,
                    used_days=Decimal("0.0"),
                    carry_forward=False,
                    effective_from=effective_from,
                    effective_to=effective_to,
                )
                .on_conflict_do_nothing(index_elements=["employee_id", "leave_type", "effective_from"])
            )
            await self.session.execute(stmt)
            await self.session.flush()
        else:
            # SQLite or mock engine fallback
            existing = await self.get_employee_leave_policy_by_type(employee_id, leave_type, target_date=effective_from)
            if not existing:
                try:
                    stmt = (
                        sqlite_insert(EmployeeLeavePolicy)
                        .values(
                            id=uuid.uuid4(),
                            employee_id=employee_id,
                            leave_type=leave_type,
                            total_days=total_days,
                            used_days=Decimal("0.0"),
                            carry_forward=False,
                            effective_from=effective_from,
                            effective_to=effective_to,
                        )
                        .on_conflict_do_nothing(index_elements=["employee_id", "leave_type", "effective_from"])
                    )
                    await self.session.execute(stmt)
                    await self.session.flush()
                except Exception:
                    policy = EmployeeLeavePolicy(
                        id=uuid.uuid4(),
                        employee_id=employee_id,
                        leave_type=leave_type,
                        total_days=total_days,
                        used_days=Decimal("0.0"),
                        carry_forward=False,
                        effective_from=effective_from,
                        effective_to=effective_to,
                    )
                    self.session.add(policy)
                    try:
                        await self.session.flush()
                    except Exception:
                        pass

        # Select and return the policy row
        policy = await self.get_employee_leave_policy_by_type(employee_id, leave_type, target_date=effective_from)
        if not policy:
            # Fallback query without target_date filter
            policy = await self.get_employee_leave_policy_by_type(employee_id, leave_type)
        return policy

    async def ensure_employee_leave_policies_bulk(
        self,
        employee_id: uuid.UUID,
        allocations: list[dict[str, Any]],
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> None:
        """Bulk-insert multiple default leave policies in one round-trip with ON CONFLICT DO NOTHING."""
        if not allocations:
            return
        rows = [
            {
                "id": uuid.uuid4(),
                "employee_id": employee_id,
                "leave_type": alloc["leave_type"],
                "total_days": alloc["total_days"],
                "used_days": Decimal("0.0"),
                "carry_forward": False,
                "effective_from": effective_from,
                "effective_to": effective_to,
            }
            for alloc in allocations
        ]
        bind = getattr(self.session, "bind", None)
        dialect_name = getattr(getattr(bind, "dialect", None), "name", "postgresql")
        if dialect_name == "postgresql":
            stmt = (
                pg_insert(EmployeeLeavePolicy)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["employee_id", "leave_type", "effective_from"])
            )
            await self.session.execute(stmt)
        elif dialect_name == "sqlite":
            stmt = (
                sqlite_insert(EmployeeLeavePolicy)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["employee_id", "leave_type", "effective_from"])
            )
            await self.session.execute(stmt)
        else:
            for alloc in allocations:
                await self.ensure_employee_leave_policy(
                    employee_id=employee_id,
                    leave_type=alloc["leave_type"],
                    total_days=alloc["total_days"],
                    effective_from=effective_from,
                    effective_to=effective_to,
                )
            return
        await self.session.flush()

    async def get_pending_leave_days_by_type(
        self, employee_id: uuid.UUID, leave_type: str, exclude_leave_id: uuid.UUID | None = None
    ) -> Decimal:
        """Sum total_days of all PENDING leave requests for this employee and leave type."""
        stmt = select(func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0"))).where(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.leave_type == leave_type,
            LeaveRequest.status == "PENDING",
        )
        if exclude_leave_id:
            stmt = stmt.where(LeaveRequest.id != exclude_leave_id)
        res = await self.session.execute(stmt)
        val = res.scalar()
        return Decimal(str(val or 0.0))

    async def get_employee_id_by_user_id(self, user_id: uuid.UUID) -> uuid.UUID | None:
        stmt = select(Employee.id).where(Employee.user_id == user_id, Employee.is_deleted == False)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_by_user_id(self, user_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .where(Employee.user_id == user_id, Employee.is_deleted == False)
            .options(*_employee_safe_options())
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_by_id(self, employee_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .where(Employee.id == employee_id, Employee.is_deleted == False)
            .options(*_employee_safe_options())
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_company_employees(
        self, company_id: uuid.UUID, search: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[Employee]:
        stmt = (
            select(Employee)
            .options(
                load_only(
                    Employee.id,
                    Employee.company_id,
                    Employee.employee_id,
                    Employee.first_name,
                    Employee.last_name,
                    Employee.department,
                    Employee.department_id,
                    Employee.designation,
                ),
                selectinload(Employee.department_rel).load_only(
                    Department.id,
                    Department.department_name,
                ),
            )
            .where(Employee.company_id == company_id, Employee.is_deleted == False)
        )
        if search and search.strip():
            pat = f"%{search.strip()}%"
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(pat),
                    Employee.last_name.ilike(pat),
                    Employee.employee_id.ilike(pat),
                    Employee.department.ilike(pat),
                    Employee.designation.ilike(pat),
                )
            )
        stmt = stmt.order_by(Employee.first_name.asc(), Employee.last_name.asc()).limit(limit).offset(offset)
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def get_all_leave_requests(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        status: str | None = None,
        department: str | None = None,
        employee_id: uuid.UUID | None = None,
        search: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[LeaveRequest]:
        """Get all leave requests for a company with filters (HR Admin view)."""
        conditions = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if manager_employee_id is not None:
            conditions.append(or_(Employee.reporting_manager_id == manager_employee_id, Employee.manager_id == manager_employee_id))
        if status:
            conditions.append(LeaveRequest.status == status.upper())
        if department:
            conditions.append(Employee.department.ilike(f"%{department}%"))
        if employee_id:
            conditions.append(LeaveRequest.employee_id == employee_id)
        if from_date:
            conditions.append(LeaveRequest.end_date >= from_date)
        if to_date:
            conditions.append(LeaveRequest.start_date <= to_date)
        if search and search.strip():
            pat = f"%{search.strip()}%"
            conditions.append(
                or_(
                    Employee.first_name.ilike(pat),
                    Employee.last_name.ilike(pat),
                    Employee.employee_id.ilike(pat),
                )
            )

        stmt = (
            select(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*conditions))
            .order_by(LeaveRequest.created_at.desc(), LeaveRequest.id.desc())
            .options(*_leave_request_load_options())
            .limit(limit)
            .offset(offset)
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().all())

    async def count_all_leave_requests(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        status: str | None = None,
        department: str | None = None,
        employee_id: uuid.UUID | None = None,
        search: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> int:
        """Count all leave requests for a company with filters."""
        conditions = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if manager_employee_id is not None:
            conditions.append(or_(Employee.reporting_manager_id == manager_employee_id, Employee.manager_id == manager_employee_id))
        if status:
            conditions.append(LeaveRequest.status == status.upper())
        if department:
            conditions.append(Employee.department.ilike(f"%{department}%"))
        if employee_id:
            conditions.append(LeaveRequest.employee_id == employee_id)
        if from_date:
            conditions.append(LeaveRequest.end_date >= from_date)
        if to_date:
            conditions.append(LeaveRequest.start_date <= to_date)
        if search and search.strip():
            pat = f"%{search.strip()}%"
            conditions.append(
                or_(
                    Employee.first_name.ilike(pat),
                    Employee.last_name.ilike(pat),
                    Employee.employee_id.ilike(pat),
                )
            )

        stmt = (
            select(func.count(LeaveRequest.id))
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*conditions))
        )
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def create_leave_request(self, **kwargs) -> LeaveRequest:
        leave = LeaveRequest(**kwargs)
        self.session.add(leave)
        return leave
