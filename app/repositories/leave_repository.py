"""Leave Repository: async database queries for Leave Requests and Policies."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, contains_eager, load_only, noload, selectinload

from app.models.department import Department
from app.models.leave import (
    LeaveApproverReassignment,
    LeaveAttachment,
    LeaveRequest,
    LeaveReviewEvent,
)
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.employee import Employee
from app.models.user import User
from app.schemas.leave import (
    ExecutiveLeaveApprovalSummary,
    LeaveAttachmentSummary,
    LeaveRequestDetailResponse,
    LeaveTimelineEvent,
)
from app.services.leave_authorization import (
    build_hr_admin_applicant_clause,
    build_non_hr_admin_applicant_clause,
    employee_display_name,
    safe_profile_photo_url,
)

logger = logging.getLogger(__name__)

# Strictly non-PII columns required by leave workflows, list DTOs, ShiftService, roster reconciliation, and LeaveRequest properties.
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
    Employee.branch_id,
    Employee.branch,
    Employee.work_location,
    Employee.timezone,
    Employee.shift_id,
    Employee.shift,
    Employee.joining_date,
    Employee.probation_end_date,
    Employee.deactivated_at,
    Employee.is_active,
    Employee.status,
    Employee.employment_status,
    Employee.is_deleted,
    Employee.leave_group,
    Employee.role,
    Employee.profile_photo_url,
)

_APPROVER_SAFE_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.employee_id,
    Employee.first_name,
    Employee.last_name,
    Employee.designation,
    Employee.department,
    Employee.profile_photo_url,
    Employee.status,
    Employee.is_active,
    Employee.is_deleted,
)

_AssignedApproverEmp = aliased(Employee, name="assigned_approver_emp")
_ReportingManagerEmp = aliased(Employee, name="reporting_manager_emp")


def _employee_safe_options() -> tuple[Any, ...]:
    return (
        load_only(*_LEAVE_EMPLOYEE_SAFE_COLUMNS),
        selectinload(Employee.department_rel).load_only(
            Department.id,
            Department.department_name,
        ),
        selectinload(Employee.reporting_manager).load_only(*_APPROVER_SAFE_COLUMNS),
        selectinload(Employee.manager).load_only(*_APPROVER_SAFE_COLUMNS),
    )


def _leave_request_load_options() -> tuple[Any, ...]:
    return (
        selectinload(LeaveRequest.employee).options(*_employee_safe_options()),
        selectinload(LeaveRequest.assigned_approver).load_only(*_APPROVER_SAFE_COLUMNS),
        selectinload(LeaveRequest.attachments),
        selectinload(LeaveRequest.reviewed_by)
        .load_only(User.id, User.name, User.role)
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
            .execution_options(populate_existing=True)
        )
        if for_update:
            stmt = stmt.with_for_update(of=LeaveRequest)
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

    async def get_leaves_for_employee_with_count(
        self, employee_id: uuid.UUID, limit: int = 100, offset: int = 0
    ) -> tuple[list[LeaveRequest], int]:
        items = await self.get_leaves_for_employee(employee_id, limit=limit, offset=offset)
        if offset == 0 and len(items) < limit:
            return items, len(items)
        total = await self.count_leaves_for_employee(employee_id)
        return items, total

    async def count_leaves_for_employee(self, employee_id: uuid.UUID) -> int:
        stmt = select(func.count(LeaveRequest.id)).where(LeaveRequest.employee_id == employee_id)
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def get_pending_leaves(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        executive_employee_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[LeaveRequest]:
        conditions = [
            LeaveRequest.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if executive_employee_id is not None:
            conditions.append(build_hr_admin_applicant_clause())
            conditions.append(
                func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == executive_employee_id
            )
        else:
            if exclude_hr_admin:
                conditions.append(build_non_hr_admin_applicant_clause())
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
            .options(
                contains_eager(LeaveRequest.employee).options(*_employee_safe_options()),
                selectinload(LeaveRequest.assigned_approver).load_only(*_APPROVER_SAFE_COLUMNS),
                selectinload(LeaveRequest.attachments),
                selectinload(LeaveRequest.reviewed_by)
                .load_only(User.id, User.name, User.role)
                .noload(User.company),
            )
            .limit(limit)
            .offset(offset)
        )
        res = await self.session.execute(stmt)
        return list(res.scalars().unique().all())

    @staticmethod
    def _row_to_leave_detail_dto(row: Any) -> LeaveRequestDetailResponse:
        first = row.first_name or ""
        last = row.last_name or ""
        emp_name = f"{first} {last}".strip() or "Employee"
        dept_name = row.dept_rel_name or row.emp_department
        rev_name = str(row.reviewed_by_name).strip() if row.reviewed_by_name else None
        if rev_name == "":
            rev_name = None
        rev_role = getattr(row, "reviewed_by_role", None)
        if hasattr(rev_role, "value"):
            rev_role = rev_role.value
        rev_role_str = str(rev_role).lower() if rev_role else None

        exec_id = getattr(row, "assigned_approver_id", None) or getattr(row, "rep_mgr_id", None)
        exec_first = getattr(row, "assigned_exec_first_name", None) or getattr(row, "rep_mgr_first_name", None) or ""
        exec_last = getattr(row, "assigned_exec_last_name", None) or getattr(row, "rep_mgr_last_name", None) or ""
        exec_name = f"{exec_first} {exec_last}".strip() or None
        exec_desig = getattr(row, "assigned_exec_designation", None) or getattr(row, "rep_mgr_designation", None)
        exec_dept = getattr(row, "assigned_exec_department", None) or getattr(row, "rep_mgr_department", None)

        return LeaveRequestDetailResponse.model_construct(
            id=row.id,
            employee_id=row.employee_id,
            employee_name=emp_name,
            employee_code=row.employee_code,
            employee_designation=getattr(row, "employee_designation", None),
            profile_photo_url=safe_profile_photo_url(getattr(row, "profile_photo_url", None)),
            department=dept_name,
            applicant_role=getattr(row, "applicant_role", None) or getattr(row, "employee_role", None),
            assigned_approver_id=exec_id,
            assigned_executive_id=exec_id,
            assigned_executive_name=exec_name,
            assigned_executive_designation=exec_desig,
            assigned_executive_department=exec_dept,
            leave_type=row.leave_type,
            start_date=row.start_date,
            end_date=row.end_date,
            total_days=row.total_days,
            reason=row.reason,
            status=row.status,
            approved_by_id=row.approved_by_id,
            rejection_reason=row.rejection_reason,
            reviewed_by_id=row.reviewed_by_id,
            reviewed_by=rev_name,
            reviewed_by_name=rev_name,
            reviewed_by_role=rev_role_str,
            reviewed_at=row.reviewed_at,
            created_at=row.created_at,
            submitted_at=row.created_at,
            updated_at=row.updated_at,
            duration_type=row.duration_type or "FULL_DAY",
            half_day_dates=row.half_day_dates,
            attachments=[],
            timeline=[],
        )

    @staticmethod
    def _projected_leave_columns() -> tuple[Any, ...]:
        return (
            LeaveRequest.id,
            LeaveRequest.employee_id,
            LeaveRequest.leave_type,
            LeaveRequest.start_date,
            LeaveRequest.end_date,
            LeaveRequest.total_days,
            LeaveRequest.reason,
            LeaveRequest.status,
            LeaveRequest.approved_by_id,
            LeaveRequest.rejection_reason,
            LeaveRequest.reviewed_by_id,
            LeaveRequest.reviewed_at,
            LeaveRequest.created_at,
            LeaveRequest.updated_at,
            LeaveRequest.duration_type,
            LeaveRequest.half_day_dates,
            LeaveRequest.applicant_role,
            LeaveRequest.assigned_approver_id,
            Employee.first_name,
            Employee.last_name,
            Employee.employee_id.label("employee_code"),
            Employee.designation.label("employee_designation"),
            Employee.profile_photo_url.label("profile_photo_url"),
            Employee.role.label("employee_role"),
            Employee.department.label("emp_department"),
            Department.department_name.label("dept_rel_name"),
            User.name.label("reviewed_by_name"),
            User.role.label("reviewed_by_role"),
            _AssignedApproverEmp.first_name.label("assigned_exec_first_name"),
            _AssignedApproverEmp.last_name.label("assigned_exec_last_name"),
            _AssignedApproverEmp.designation.label("assigned_exec_designation"),
            _AssignedApproverEmp.department.label("assigned_exec_department"),
            _ReportingManagerEmp.id.label("rep_mgr_id"),
            _ReportingManagerEmp.first_name.label("rep_mgr_first_name"),
            _ReportingManagerEmp.last_name.label("rep_mgr_last_name"),
            _ReportingManagerEmp.designation.label("rep_mgr_designation"),
            _ReportingManagerEmp.department.label("rep_mgr_department"),
        )

    async def get_leaves_for_employee_dtos_with_count(
        self, employee_id: uuid.UUID, limit: int = 100, offset: int = 0
    ) -> tuple[list[LeaveRequestDetailResponse], int]:
        stmt = (
            select(*self._projected_leave_columns())
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .outerjoin(Department, Employee.department_id == Department.id)
            .outerjoin(User, func.coalesce(LeaveRequest.reviewed_by_id, LeaveRequest.approved_by_id) == User.id)
            .outerjoin(_AssignedApproverEmp, LeaveRequest.assigned_approver_id == _AssignedApproverEmp.id)
            .outerjoin(
                _ReportingManagerEmp,
                func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == _ReportingManagerEmp.id,
            )
            .where(LeaveRequest.employee_id == employee_id)
            .order_by(LeaveRequest.start_date.desc(), LeaveRequest.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        items = [self._row_to_leave_detail_dto(r) for r in rows]
        if offset == 0 and len(items) < limit:
            return items, len(items)
        total = await self.count_leaves_for_employee(employee_id)
        return items, total

    async def get_pending_leave_dtos_with_count(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        executive_employee_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[LeaveRequestDetailResponse], int]:
        conditions = [
            LeaveRequest.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if executive_employee_id is not None:
            conditions.append(build_hr_admin_applicant_clause())
            conditions.append(
                func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == executive_employee_id
            )
        else:
            if exclude_hr_admin:
                conditions.append(build_non_hr_admin_applicant_clause())
            if manager_employee_id:
                conditions.append(
                    or_(
                        Employee.reporting_manager_id == manager_employee_id,
                        Employee.manager_id == manager_employee_id,
                    )
                )
        stmt = (
            select(*self._projected_leave_columns())
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .outerjoin(Department, Employee.department_id == Department.id)
            .outerjoin(User, func.coalesce(LeaveRequest.reviewed_by_id, LeaveRequest.approved_by_id) == User.id)
            .outerjoin(_AssignedApproverEmp, LeaveRequest.assigned_approver_id == _AssignedApproverEmp.id)
            .outerjoin(
                _ReportingManagerEmp,
                func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == _ReportingManagerEmp.id,
            )
            .where(and_(*conditions))
            .order_by(LeaveRequest.start_date.asc(), LeaveRequest.created_at.asc())
            .limit(limit)
            .offset(offset)
        )
        rows = (await self.session.execute(stmt)).all()
        items = [self._row_to_leave_detail_dto(r) for r in rows]
        if offset == 0 and len(items) < limit:
            return items, len(items)
        total = await self.count_pending_leaves(
            company_id=company_id,
            manager_employee_id=manager_employee_id,
            executive_employee_id=executive_employee_id,
            exclude_hr_admin=exclude_hr_admin,
        )
        return items, total

    async def get_pending_leaves_with_count(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        executive_employee_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[LeaveRequest], int]:
        items = await self.get_pending_leaves(
            company_id=company_id,
            manager_employee_id=manager_employee_id,
            executive_employee_id=executive_employee_id,
            exclude_hr_admin=exclude_hr_admin,
            limit=limit,
            offset=offset,
        )
        if offset == 0 and len(items) < limit:
            return items, len(items)
        total = await self.count_pending_leaves(
            company_id=company_id,
            manager_employee_id=manager_employee_id,
            executive_employee_id=executive_employee_id,
            exclude_hr_admin=exclude_hr_admin,
        )
        return items, total

    async def count_pending_leaves(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        executive_employee_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
    ) -> int:
        conditions = [
            LeaveRequest.status == "PENDING",
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if executive_employee_id is not None:
            conditions.append(build_hr_admin_applicant_clause())
            conditions.append(
                func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == executive_employee_id
            )
        else:
            if exclude_hr_admin:
                conditions.append(build_non_hr_admin_applicant_clause())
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

    async def get_pending_leave_days_grouped(self, employee_id: uuid.UUID) -> dict[str, Decimal]:
        """Sum total_days of all PENDING leave requests grouped by leave_type in one query."""
        stmt = (
            select(
                LeaveRequest.leave_type,
                func.coalesce(func.sum(LeaveRequest.total_days), Decimal("0.0")),
            )
            .where(
                LeaveRequest.employee_id == employee_id,
                LeaveRequest.status == "PENDING",
            )
            .group_by(LeaveRequest.leave_type)
        )
        res = await self.session.execute(stmt)
        return {str(ltype): Decimal(str(total or 0.0)) for ltype, total in res.all()}

    async def get_employee_scope_by_user_id(self, user_id: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID | None] | None:
        stmt = select(Employee.id, Employee.company_id).where(
            Employee.user_id == user_id, Employee.is_deleted == False
        )
        res = await self.session.execute(stmt)
        row = res.first()
        return (row[0], row[1]) if row else None

    async def get_employee_id_by_user_id(self, user_id: uuid.UUID) -> uuid.UUID | None:
        stmt = select(Employee.id).where(Employee.user_id == user_id, Employee.is_deleted == False)
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_by_user_id(self, user_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .where(Employee.user_id == user_id, Employee.is_deleted == False)
            .options(*_employee_safe_options())
            .execution_options(populate_existing=True)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_by_id(self, employee_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .where(Employee.id == employee_id, Employee.is_deleted == False)
            .options(*_employee_safe_options())
            .execution_options(populate_existing=True)
        )
        res = await self.session.execute(stmt)
        return res.scalar_one_or_none()

    async def get_employee_for_schedule(self, employee_id: uuid.UUID) -> Employee | None:
        stmt = (
            select(Employee)
            .where(Employee.id == employee_id)
            .options(*_employee_safe_options())
            .execution_options(populate_existing=True)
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

    @staticmethod
    def _executive_scope_clause(executive_employee_id: uuid.UUID, executive_user_id: uuid.UUID | None):
        """Scope strictly to HR Admin leaves assigned to (pending) or reviewed by/assigned to (historical) this Executive."""
        pending_assigned = and_(
            LeaveRequest.status == "PENDING",
            func.coalesce(Employee.reporting_manager_id, Employee.manager_id) == executive_employee_id,
        )
        historical_clauses = [LeaveRequest.assigned_approver_id == executive_employee_id]
        if executive_user_id is not None:
            historical_clauses.append(LeaveRequest.reviewed_by_id == executive_user_id)
            historical_clauses.append(LeaveRequest.approved_by_id == executive_user_id)
        historical_owned = and_(
            LeaveRequest.status != "PENDING",
            or_(*historical_clauses),
        )
        return and_(
            build_hr_admin_applicant_clause(),
            or_(pending_assigned, historical_owned),
        )

    def _build_all_leave_conditions(
        self,
        *,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        team_employee_ids: set[uuid.UUID] | list[uuid.UUID] | None = None,
        executive_employee_id: uuid.UUID | None = None,
        executive_user_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        status: str | None = None,
        department: str | None = None,
        employee_id: uuid.UUID | None = None,
        leave_type: str | None = None,
        search: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> list[Any]:
        conditions: list[Any] = [
            Employee.company_id == company_id,
            Employee.is_deleted == False,
        ]
        if executive_employee_id is not None:
            conditions.append(self._executive_scope_clause(executive_employee_id, executive_user_id))
        else:
            if exclude_hr_admin:
                conditions.append(build_non_hr_admin_applicant_clause())
            if team_employee_ids is not None:
                conditions.append(LeaveRequest.employee_id.in_(list(team_employee_ids)))
            elif manager_employee_id is not None:
                conditions.append(
                    or_(
                        Employee.reporting_manager_id == manager_employee_id,
                        Employee.manager_id == manager_employee_id,
                    )
                )
        if status:
            norm_status = status.strip().upper()
            if norm_status == "HISTORY":
                conditions.append(LeaveRequest.status.in_(["APPROVED", "REJECTED", "CANCELLED"]))
            elif norm_status != "ALL":
                conditions.append(LeaveRequest.status == norm_status)
        if department:
            conditions.append(Employee.department.ilike(f"%{department.strip()}%"))
        if leave_type:
            conditions.append(LeaveRequest.leave_type.ilike(f"%{leave_type.strip()}%"))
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
                    Employee.designation.ilike(pat),
                    Employee.department.ilike(pat),
                    LeaveRequest.leave_type.ilike(pat),
                )
            )
        return conditions

    async def get_all_leave_requests(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        team_employee_ids: set[uuid.UUID] | list[uuid.UUID] | None = None,
        executive_employee_id: uuid.UUID | None = None,
        executive_user_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        status: str | None = None,
        department: str | None = None,
        employee_id: uuid.UUID | None = None,
        leave_type: str | None = None,
        search: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> list[LeaveRequest]:
        """Get leave requests scoped to caller role with filters."""
        if team_employee_ids is not None and len(team_employee_ids) == 0:
            return []
        conditions = self._build_all_leave_conditions(
            company_id=company_id,
            manager_employee_id=manager_employee_id,
            team_employee_ids=team_employee_ids,
            executive_employee_id=executive_employee_id,
            executive_user_id=executive_user_id,
            exclude_hr_admin=exclude_hr_admin,
            status=status,
            department=department,
            employee_id=employee_id,
            leave_type=leave_type,
            search=search,
            from_date=from_date,
            to_date=to_date,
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
        return list(res.scalars().unique().all())

    async def count_all_leave_requests(
        self,
        company_id: uuid.UUID,
        manager_employee_id: uuid.UUID | None = None,
        team_employee_ids: set[uuid.UUID] | list[uuid.UUID] | None = None,
        executive_employee_id: uuid.UUID | None = None,
        executive_user_id: uuid.UUID | None = None,
        exclude_hr_admin: bool = False,
        status: str | None = None,
        department: str | None = None,
        employee_id: uuid.UUID | None = None,
        leave_type: str | None = None,
        search: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
    ) -> int:
        """Count leave requests scoped to caller role with filters."""
        if team_employee_ids is not None and len(team_employee_ids) == 0:
            return 0
        conditions = self._build_all_leave_conditions(
            company_id=company_id,
            manager_employee_id=manager_employee_id,
            team_employee_ids=team_employee_ids,
            executive_employee_id=executive_employee_id,
            executive_user_id=executive_user_id,
            exclude_hr_admin=exclude_hr_admin,
            status=status,
            department=department,
            employee_id=employee_id,
            leave_type=leave_type,
            search=search,
            from_date=from_date,
            to_date=to_date,
        )
        stmt = (
            select(func.count(LeaveRequest.id))
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(and_(*conditions))
        )
        res = await self.session.execute(stmt)
        return res.scalar() or 0

    async def get_executive_leave_approval_summary(
        self,
        company_id: uuid.UUID,
        executive_employee_id: uuid.UUID,
        executive_user_id: uuid.UUID,
    ) -> ExecutiveLeaveApprovalSummary:
        """Compute real KPI metrics for the Executive Leave Approvals dashboard."""
        from datetime import timezone as _tz
        now = datetime.now(_tz.utc)
        month_start = datetime(now.year, now.month, 1, tzinfo=_tz.utc)
        scope_cond = self._executive_scope_clause(executive_employee_id, executive_user_id)
        stmt = (
            select(
                func.sum(case((LeaveRequest.status == "PENDING", 1), else_=0)).label("pending_count"),
                func.sum(
                    case(
                        (
                            and_(
                                LeaveRequest.status == "APPROVED",
                                func.coalesce(LeaveRequest.reviewed_at, LeaveRequest.updated_at) >= month_start,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("approved_month"),
                func.sum(
                    case(
                        (
                            and_(
                                LeaveRequest.status == "REJECTED",
                                func.coalesce(LeaveRequest.reviewed_at, LeaveRequest.updated_at) >= month_start,
                            ),
                            1,
                        ),
                        else_=0,
                    )
                ).label("rejected_month"),
                func.count(LeaveRequest.id).label("total_count"),
            )
            .select_from(LeaveRequest)
            .join(Employee, LeaveRequest.employee_id == Employee.id)
            .where(
                and_(
                    Employee.company_id == company_id,
                    Employee.is_deleted == False,
                    scope_cond,
                )
            )
        )
        row = (await self.session.execute(stmt)).first()
        return ExecutiveLeaveApprovalSummary(
            pending_approvals=int((row.pending_count if row else 0) or 0),
            approved_this_month=int((row.approved_month if row else 0) or 0),
            rejected_this_month=int((row.rejected_month if row else 0) or 0),
            total_requests=int((row.total_count if row else 0) or 0),
        )

    async def get_leave_timeline_events(
        self,
        leave: LeaveRequest,
        company_id: uuid.UUID,
    ) -> list[LeaveTimelineEvent]:
        """Build chronological lifecycle timeline for a leave request."""
        events: list[LeaveTimelineEvent] = []
        applicant_name = leave.employee_name
        events.append(
            LeaveTimelineEvent(
                event_type="SUBMITTED",
                title="Leave request submitted",
                actor_name=applicant_name,
                actor_role=leave.applicant_role or getattr(leave.employee, "role", None),
                new_status="PENDING",
                reason=None,
                timestamp=leave.created_at,
            )
        )

        # Load reassignments
        reassignments = list(
            (
                await self.session.execute(
                    select(LeaveApproverReassignment)
                    .where(
                        LeaveApproverReassignment.company_id == company_id,
                        LeaveApproverReassignment.leave_request_id == leave.id,
                    )
                    .order_by(LeaveApproverReassignment.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        emp_ids: set[uuid.UUID] = set()
        user_ids: set[uuid.UUID] = set()
        for r in reassignments:
            if r.previous_executive_id:
                emp_ids.add(r.previous_executive_id)
            if r.new_executive_id:
                emp_ids.add(r.new_executive_id)
            if r.changed_by_user_id:
                user_ids.add(r.changed_by_user_id)

        # Load review events
        review_events = list(
            (
                await self.session.execute(
                    select(LeaveReviewEvent)
                    .where(
                        LeaveReviewEvent.company_id == company_id,
                        LeaveReviewEvent.leave_request_id == leave.id,
                    )
                    .order_by(LeaveReviewEvent.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        for ev in review_events:
            if ev.actor_id:
                user_ids.add(ev.actor_id)

        emp_map: dict[uuid.UUID, str] = {}
        if emp_ids:
            emp_rows = (
                await self.session.execute(
                    select(Employee.id, Employee.first_name, Employee.last_name).where(Employee.id.in_(emp_ids))
                )
            ).all()
            emp_map = {
                row.id: f"{row.first_name or ''} {row.last_name or ''}".strip() or "Executive"
                for row in emp_rows
            }

        user_map: dict[uuid.UUID, tuple[str, str | None]] = {}
        if user_ids:
            user_rows = (
                await self.session.execute(
                    select(User.id, User.name, User.role).where(User.id.in_(user_ids))
                )
            ).all()
            for row in user_rows:
                role_val = row.role.value if hasattr(row.role, "value") else row.role
                user_map[row.id] = (row.name or "User", str(role_val).lower() if role_val else None)

        for r in reassignments:
            actor_name, actor_role = user_map.get(r.changed_by_user_id, (None, None)) if r.changed_by_user_id else (None, None)
            prev_name = emp_map.get(r.previous_executive_id) if r.previous_executive_id else None
            new_name = emp_map.get(r.new_executive_id) if r.new_executive_id else None
            events.append(
                LeaveTimelineEvent(
                    event_type="REASSIGNED",
                    title=(
                        f"Reassigned from {prev_name or 'Unassigned'} to {new_name}"
                        if new_name
                        else f"Reporting Executive removed ({prev_name or 'Previous'})"
                    ),
                    actor_name=actor_name,
                    actor_role=actor_role,
                    previous_status="PENDING",
                    new_status="PENDING",
                    reason=r.reason,
                    previous_executive_name=prev_name,
                    new_executive_name=new_name,
                    timestamp=r.created_at,
                )
            )

        if review_events:
            for ev in review_events:
                actor_name, actor_role = user_map.get(ev.actor_id, (None, None))
                events.append(
                    LeaveTimelineEvent(
                        event_type=ev.outcome.upper(),
                        title=f"Leave request {ev.outcome.lower()}",
                        actor_name=actor_name or leave.reviewed_by_name,
                        actor_role=ev.reviewer_role or actor_role,
                        previous_status=ev.previous_status or "PENDING",
                        new_status=ev.new_status or ev.outcome.upper(),
                        reason=ev.reason,
                        timestamp=ev.created_at,
                    )
                )
        elif leave.status in ("APPROVED", "REJECTED"):
            events.append(
                LeaveTimelineEvent(
                    event_type=leave.status,
                    title=f"Leave request {leave.status.lower()}",
                    actor_name=leave.reviewed_by_name,
                    previous_status="PENDING",
                    new_status=leave.status,
                    reason=leave.rejection_reason,
                    timestamp=leave.reviewed_at or leave.updated_at,
                )
            )
        elif leave.status == "CANCELLED":
            events.append(
                LeaveTimelineEvent(
                    event_type="CANCELLED",
                    title="Leave request cancelled",
                    actor_name=applicant_name,
                    previous_status="PENDING",
                    new_status="CANCELLED",
                    timestamp=leave.updated_at,
                )
            )

        events.sort(key=lambda item: item.timestamp or datetime.min)
        return events

    def serialize_leave_detail(
        self,
        leave: LeaveRequest,
        *,
        timeline: list[LeaveTimelineEvent] | None = None,
        include_attachments: bool = True,
    ) -> LeaveRequestDetailResponse:
        """Build full LeaveRequestDetailResponse including safe attachments and optional timeline."""
        dto = LeaveRequestDetailResponse.model_validate(leave)
        dto.submitted_at = leave.created_at
        if leave.reviewed_by is not None:
            role_val = getattr(leave.reviewed_by, "role", None)
            if hasattr(role_val, "value"):
                role_val = role_val.value
            dto.reviewed_by_role = str(role_val).lower() if role_val else None
            if not dto.reviewed_by:
                rev_user_name = getattr(leave.reviewed_by, "name", None)
                dto.reviewed_by = str(rev_user_name).strip() if rev_user_name else None
        if not dto.reviewed_by and dto.reviewed_by_name:
            dto.reviewed_by = dto.reviewed_by_name
        if include_attachments:
            attachments_list = leave.__dict__.get("attachments") or []
            dto.attachments = [
                LeaveAttachmentSummary(
                    id=att.id,
                    original_filename=att.original_filename,
                    mime_type=att.mime_type,
                    file_size=att.file_size,
                    description=att.description,
                    is_medical=bool(att.is_medical),
                    created_at=att.created_at,
                    download_url=f"/api/v1/leaves/{leave.id}/attachments/{att.id}/download",
                )
                for att in attachments_list
            ]
        if timeline is not None:
            dto.timeline = timeline
        return dto

    async def create_leave_request(self, **kwargs) -> LeaveRequest:
        leave = LeaveRequest(**kwargs)
        self.session.add(leave)
        return leave
