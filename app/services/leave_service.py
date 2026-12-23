"""Leave request business logic layer."""

from __future__ import annotations

import logging
import hashlib
import json
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError, InvalidRequestError

from app.core.exceptions import AppException, BadRequestException, ConflictException, NotFoundException
from app.models.employee import Employee
from app.attendance.services.validation_service import (
    assert_attendance_period_editable, attendance_period_block_reason,
)
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Company
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave import LeaveBalanceTransaction, LeaveRequest, LeaveReviewEvent
from app.models.leave_balance import LeaveBalance
from app.services.leave_policy_assignment_service import LeavePolicyAssignmentService
from app.models.onboarding import LeavePolicy
from app.models.shift import Shift
from app.repositories.leave_repository import LeaveRepository
from app.schemas.leave import (
    ExecutiveLeaveApprovalSummary,
    LeaveApproverContextResponse,
    LeaveBalanceDetailResponse,
    LeaveBalanceResponse,
    LeaveEmployeeItem,
    LeaveRequestCreate,
    LeaveRequestDetailResponse,
    ReportingExecutiveInfo,
)
from app.services.leave_authorization import (
    MISSING_REPORTING_EXECUTIVE_MESSAGE,
    authorize_leave_review,
    authorize_leave_view,
    employee_display_name,
    format_leave_days,
    is_employee_and_user_active,
    normalize_leave_role,
    resolve_assigned_executive_for_hr_admin,
    resolve_authoritative_role,
    safe_profile_photo_url,
)

logger = logging.getLogger(__name__)

# Configurable constant for backdated leave allowance (calendar days)
LEAVE_BACKDATE_DAYS = 30

# Canonical leave types mapping
CANONICAL_LEAVE_TYPES = {
    "SICK": "Sick Leave",
    "CASUAL": "Casual Leave",
    "VACATION": "Vacation Leave",
    "BEREAVEMENT": "Bereavement Leave",
    "COMP_OFF": "Compensatory Off",
    "MATERNITY": "Maternity Leave",
    "PATERNITY": "Paternity Leave",
    "MARRIAGE": "Marriage Leave",
    "UNPAID": "Unpaid Leave",
}

# Legacy/alternative spellings that map to canonical types
LEAVE_TYPE_ALIASES = {
    "sick": "Sick Leave",
    "sick_leave": "Sick Leave",
    "casual": "Casual Leave",
    "casual_leave": "Casual Leave",
    "vacation": "Vacation Leave",
    "vacation_leave": "Vacation Leave",
    "privilege": "Vacation Leave",
    "privilege_leave": "Vacation Leave",
    "pl": "Vacation Leave",
    "bereavement": "Bereavement Leave",
    "bereavement_leave": "Bereavement Leave",
    "comp_off": "Compensatory Off",
    "compensatory_off": "Compensatory Off",
    "compensatory": "Compensatory Off",
    "maternity": "Maternity Leave",
    "maternity_leave": "Maternity Leave",
    "paternity": "Paternity Leave",
    "paternity_leave": "Paternity Leave",
    "marriage": "Marriage Leave",
    "marriage_leave": "Marriage Leave",
    "unpaid": "Unpaid Leave",
    "unpaid_leave": "Unpaid Leave",
    "lop": "Unpaid Leave",
    "loss_of_pay": "Unpaid Leave",
}

# Leave duration types
LeaveDurationType = Literal["FULL_DAY", "HALF_DAY", "FIRST_HALF", "SECOND_HALF"]

DURATION_TYPE_VALUES = {"FULL_DAY": Decimal("1.0"), "HALF_DAY": Decimal("0.5"), "FIRST_HALF": Decimal("0.5"), "SECOND_HALF": Decimal("0.5")}


def normalize_leave_type(leave_type: str) -> str:
    """Normalize leave type to canonical form.

    Handles case-insensitive matching, ignores spaces, underscores, and trailing 'leave' suffix.
    """
    if not leave_type:
        return leave_type

    # Strip and normalize
    normalized = leave_type.strip().lower()
    # Remove spaces and underscores
    normalized = normalized.replace(" ", "").replace("_", "")
    # Remove trailing 'leave' if present
    if normalized.endswith("leave"):
        normalized = normalized[:-5]

    # Check aliases first
    if normalized in LEAVE_TYPE_ALIASES:
        return LEAVE_TYPE_ALIASES[normalized]

    # Check canonical keys
    upper_key = normalized.upper()
    if upper_key in CANONICAL_LEAVE_TYPES:
        return CANONICAL_LEAVE_TYPES[upper_key]

    # If already a canonical display name, return as-is (case-insensitive match)
    for canonical in CANONICAL_LEAVE_TYPES.values():
        if canonical.lower() == leave_type.strip().lower():
            return canonical

    # Return original if no mapping found (will be validated later)
    return leave_type.strip()


async def get_employee_shift_calendar(
    session: AsyncSession,
    employee_id: uuid.UUID,
    target_date: date,
) -> Shift | None:
    """Get the employee's shift for a specific date."""
    from sqlalchemy import select
    from app.models.shift import EmployeeShiftAssignment

    stmt = (
        select(Shift)
        .join(EmployeeShiftAssignment, Shift.id == EmployeeShiftAssignment.shift_id)
        .where(
            EmployeeShiftAssignment.employee_id == employee_id,
            EmployeeShiftAssignment.effective_from <= target_date,
            or_(EmployeeShiftAssignment.effective_to.is_(None), EmployeeShiftAssignment.effective_to >= target_date),
            Shift.is_active.is_(True),
        )
        .order_by(EmployeeShiftAssignment.effective_from.desc())
        .limit(1)
    )
    result = await session.execute(stmt)
    return result.scalars().first()


async def is_working_day(
    session: AsyncSession,
    company_id: uuid.UUID,
    employee_id: uuid.UUID,
    check_date: date,
    leave_type: str,
    employee: Employee | None = None,
) -> bool:
    """Determine if a date is a working day using the canonical roster & shift resolution service."""
    from app.attendance.services.shift_service import ShiftService

    emp = employee or await LeaveRepository(session).get_employee_for_schedule(employee_id)
    if emp is not None and emp.company_id == company_id:
        resolved = await ShiftService(session).resolve_for_date(
            emp,
            check_date,
            respect_finalized_attendance=False,
        )
        # Outside joining / exit eligibility boundaries is not a working day
        if resolved.off_reason in {"PRE_JOINING", "POST_EXIT", "INACTIVE", "NO_SHIFT"}:
            return False

        if resolved.is_holiday and not resolved.is_holiday_work_override:
            policy_stmt = select(EmployeeLeavePolicy).where(
                EmployeeLeavePolicy.employee_id == employee_id,
                EmployeeLeavePolicy.leave_type == leave_type,
                or_(EmployeeLeavePolicy.effective_from.is_(None), EmployeeLeavePolicy.effective_from <= check_date),
                or_(EmployeeLeavePolicy.effective_to.is_(None), EmployeeLeavePolicy.effective_to >= check_date),
            )
            policy = (await session.execute(policy_stmt.limit(1))).scalars().first()
            return bool(policy and policy.sandwich_rule_enabled)

        if resolved.is_off:
            return False

        return True

    return False


async def calculate_leave_duration(
    session: AsyncSession,
    employee_id: uuid.UUID,
    company_id: uuid.UUID,
    leave_type: str,
    start_date: date,
    end_date: date,
    duration_type: LeaveDurationType = "FULL_DAY",
    half_day_dates: list[date] | None = None,
) -> Decimal:
    """Calculate leave duration considering working days, holidays, half-days, and sandwich policy.

    Args:
        session: Database session
        employee_id: Employee UUID
        company_id: Company UUID
        leave_type: Normalized leave type
        start_date: Leave start date
        end_date: Leave end date
        duration_type: FULL_DAY, HALF_DAY, FIRST_HALF, SECOND_HALF
        half_day_dates: Specific dates that are half-days (for multi-day leaves with mixed durations)

    Returns:
        Total leave days as Decimal
    """
    if start_date > end_date:
        return Decimal("0.0")

    # Get leave policy for sandwich rule and holiday handling
    policy_stmt = select(EmployeeLeavePolicy).where(
        EmployeeLeavePolicy.employee_id == employee_id,
        EmployeeLeavePolicy.leave_type == leave_type,
        or_(EmployeeLeavePolicy.effective_from.is_(None), EmployeeLeavePolicy.effective_from <= start_date),
        or_(EmployeeLeavePolicy.effective_to.is_(None), EmployeeLeavePolicy.effective_to >= end_date),
    )
    policy_result = await session.execute(policy_stmt.limit(1))
    policy = policy_result.scalars().first()

    sandwich_enabled = policy.sandwich_rule_enabled if policy else False

    emp = await LeaveRepository(session).get_employee_for_schedule(employee_id)
    workday_by_date: dict[date, bool] = {}
    if emp is not None and emp.company_id == company_id:
        from app.attendance.services.shift_service import ShiftService
        resolved_days = await ShiftService(session).resolve_range(
            emp,
            start_date,
            end_date,
            respect_finalized_attendance=False,
        )
        for resolved in resolved_days:
            if resolved.off_reason in {"PRE_JOINING", "POST_EXIT", "INACTIVE", "NO_SHIFT"}:
                workday_by_date[resolved.business_date] = False
            elif resolved.is_holiday and not resolved.is_holiday_work_override:
                workday_by_date[resolved.business_date] = bool(sandwich_enabled)
            elif resolved.is_off:
                workday_by_date[resolved.business_date] = False
            else:
                workday_by_date[resolved.business_date] = True

    total_days = Decimal("0.0")
    current_date = start_date

    while current_date <= end_date:
        is_workday = workday_by_date.get(current_date, False)

        if is_workday:
            # Check if this specific date is a half-day
            if half_day_dates and current_date in half_day_dates:
                total_days += Decimal("0.5")
            elif duration_type in ("HALF_DAY", "FIRST_HALF", "SECOND_HALF") and start_date == end_date:
                total_days += Decimal("0.5")
            else:
                total_days += Decimal("1.0")
        elif sandwich_enabled:
            prev_date = current_date - timedelta(days=1)
            next_date = current_date + timedelta(days=1)

            prev_workday = start_date <= prev_date <= end_date and workday_by_date.get(prev_date, False)
            next_workday = start_date <= next_date <= end_date and workday_by_date.get(next_date, False)

            if prev_workday and next_workday:
                total_days += Decimal("1.0")

        current_date += timedelta(days=1)

    return total_days


async def _reconcile_published_roster_for_approved_leave(
    session: AsyncSession,
    *,
    leave: LeaveRequest,
    employee: Optional[Employee],
    company_id: uuid.UUID,
    actor_user_id: Optional[uuid.UUID],
) -> None:
    """Reconcile active published roster entries when leave is approved post-publication (R15)."""
    from app.models.shift_plan import ShiftPlanEntry, ShiftPlanRevision, ShiftType
    from app.attendance.services.roster_compliance_service import (
        enqueue_roster_notification,
        get_effective_roster_policy,
        record_roster_audit,
    )

    emp_obj = employee or await session.get(Employee, leave.employee_id)
    if emp_obj is None:
        return

    policy = await get_effective_roster_policy(
        session,
        company_id,
        branch_id=getattr(emp_obj, "branch_id", None),
        department_id=getattr(emp_obj, "department_id", None),
    )
    action = str(policy.post_publish_leave_action or "MARK_ON_LEAVE").upper()

    entries = list(
        (
            await session.execute(
                select(ShiftPlanEntry)
                .where(
                    ShiftPlanEntry.company_id == company_id,
                    ShiftPlanEntry.employee_id == leave.employee_id,
                    ShiftPlanEntry.shift_date >= leave.start_date,
                    ShiftPlanEntry.shift_date <= leave.end_date,
                    ShiftPlanEntry.is_published_active == True,  # noqa: E712
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not entries:
        return

    half_dates: set[date] = set()
    for raw_d in (getattr(leave, "half_day_dates", None) or []):
        if isinstance(raw_d, date):
            half_dates.add(raw_d)
        elif isinstance(raw_d, str):
            try:
                half_dates.add(date.fromisoformat(raw_d[:10]))
            except ValueError:
                pass
    dur_type = str(getattr(leave, "duration_type", None) or "FULL_DAY").upper()
    is_single_half = (
        leave.start_date == leave.end_date
        and (
            dur_type in {"HALF_DAY", "FIRST_HALF", "SECOND_HALF", "PARTIAL_DAY"}
            or Decimal(str(getattr(leave, "total_days", 0) or 0)) == Decimal("0.5")
        )
    )

    rev_res = await session.execute(
        select(func.coalesce(func.max(ShiftPlanRevision.revision_number), 0)).where(
            ShiftPlanRevision.plan_id.in_(list({e.plan_id for e in entries}))
        )
    )
    next_rev = int(rev_res.scalar() or 0)

    affected_dates: list[str] = []
    for entry in entries:
        is_partial = (entry.shift_date in half_dates) or is_single_half
        prev_val = {
            "shift_type": entry.shift_type.value if hasattr(entry.shift_type, "value") else str(entry.shift_type),
            "is_published_active": bool(entry.is_published_active),
            "shift_id": str(entry.shift_id) if entry.shift_id else None,
        }
        if is_partial:
            if action == "REVOKE_ROSTER_ENTRY":
                entry.is_published_active = False
            tag = "[HALF_DAY_LEAVE]"
            entry.notes = f"{entry.notes} | {tag}".strip(" |") if entry.notes else tag
        else:
            if action == "MARK_ON_LEAVE":
                entry.shift_type = ShiftType.LEAVE
                entry.is_published_active = False
                entry.notes = (
                    f"{entry.notes} | [LEAVE_APPROVED:{leave.leave_type}]".strip(" |")
                    if entry.notes
                    else f"[LEAVE_APPROVED:{leave.leave_type}]"
                )
            elif action == "REVOKE_ROSTER_ENTRY":
                entry.is_published_active = False
                entry.notes = (
                    f"{entry.notes} | [ROSTER_REVOKED_ON_LEAVE:{leave.leave_type}]".strip(" |")
                    if entry.notes
                    else f"[ROSTER_REVOKED_ON_LEAVE:{leave.leave_type}]"
                )
            else:
                tag = f"[LEAVE_CONFLICT:{leave.leave_type}]"
                entry.notes = f"{entry.notes} | {tag}".strip(" |") if entry.notes else tag

        next_rev += 1
        session.add(
            ShiftPlanRevision(
                id=uuid.uuid4(),
                plan_id=entry.plan_id,
                entry_id=entry.id,
                company_id=company_id,
                revision_number=next_rev,
                action="LEAVE_POST_PUBLISH_RECONCILIATION",
                changed_by=actor_user_id,
                reason=f"Leave {leave.id} approved ({action}; partial={is_partial})",
                previous_value=prev_val,
                new_value={
                    "shift_type": entry.shift_type.value if hasattr(entry.shift_type, "value") else str(entry.shift_type),
                    "is_published_active": bool(entry.is_published_active),
                    "policy_action": action,
                    "partial_day": is_partial,
                },
            )
        )
        affected_dates.append(entry.shift_date.isoformat())

    record_roster_audit(
        session,
        company_id=company_id,
        actor_id=actor_user_id,
        entity_type="leave_roster_reconciliation",
        entity_id=str(leave.id),
        action="LEAVE_POST_PUBLISH_RECONCILIATION",
        new_values={
            "employee_id": str(leave.employee_id),
            "policy_action": action,
            "affected_dates": affected_dates,
        },
        reason="Post-publication approved leave conflict resolution",
    )

    recipient_ids: list[uuid.UUID] = []
    if getattr(emp_obj, "user_id", None):
        recipient_ids.append(emp_obj.user_id)
    if getattr(emp_obj, "manager_id", None):
        mgr = await session.get(Employee, emp_obj.manager_id)
        if mgr and getattr(mgr, "user_id", None):
            recipient_ids.append(mgr.user_id)
    if recipient_ids:
        await enqueue_roster_notification(
            session,
            company_id=company_id,
            recipient_user_ids=recipient_ids,
            event_type="ROSTER_LEAVE_CONFLICT_RECONCILED",
            title="Published roster updated due to approved leave",
            body=f"Roster entries on {', '.join(affected_dates)} reconciled per {action} policy.",
            payload={
                "leave_id": str(leave.id),
                "employee_id": str(leave.employee_id),
                "policy_action": action,
                "affected_dates": affected_dates,
            },
            dedupe_key=f"leave-roster:{leave.id}:{action}",
        )


def calculate_leave_days(start_date: date, end_date: date) -> Decimal:
    """Calculate inclusive calendar days between start_date and end_date (legacy simple calculation)."""
    if start_date > end_date:
        return Decimal("0.0")
    days = (end_date - start_date).days + 1
    return Decimal(str(days))


class LeaveBalanceCalculator:
    """Authoritative leave balance calculation service."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = LeaveRepository(session)

    async def calculate_comprehensive_balance(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        as_of_date: date | None = None,
    ) -> LeaveBalanceDetailResponse:
        """Calculate comprehensive leave balance for one leave type."""
        if as_of_date is None:
            as_of_date = date.today()

        employee = await self.repo.get_employee_for_schedule(employee_id)
        if not employee:
            return self._empty_balance_detail(leave_type)

        assignment_service = LeavePolicyAssignmentService(self.session)
        assignments = await assignment_service.resolve_applicable_policies(
            employee_id, as_of_date, auto_create=False, employee=employee
        )
        policies = await self.repo.get_employee_leave_policies(employee_id)
        settings = await self._load_leave_settings(employee.company_id)

        leave_year_start = self._get_leave_year_start(employee.company_id, as_of_date)
        prev_year = leave_year_start.year - 1 if as_of_date >= leave_year_start else leave_year_start.year - 2
        balances_by_type_year = await self._load_leave_balances(employee_id, [prev_year, leave_year_start.year])
        pending_days = await self.repo.get_pending_leave_days_by_type(employee_id, leave_type)

        return self._compute_balance_detail(
            employee=employee,
            leave_type=leave_type,
            as_of_date=as_of_date,
            leave_year_start=leave_year_start,
            prev_year=prev_year,
            assignments=assignments,
            direct_policies=policies,
            balances_by_type_year=balances_by_type_year,
            settings=settings,
            pending_days=pending_days,
        )

    @staticmethod
    def _empty_balance_detail(leave_type: str) -> LeaveBalanceDetailResponse:
        return LeaveBalanceDetailResponse(
            leave_type=leave_type,
            opening_balance=Decimal("0"),
            annual_entitlement=Decimal("0"),
            accrued_leaves=Decimal("0"),
            carry_forward_balance=Decimal("0"),
            manual_credits=Decimal("0"),
            used_leaves=Decimal("0"),
            pending_reserved_leaves=Decimal("0"),
            expired_leaves=Decimal("0"),
            encashment_deductions=Decimal("0"),
            remaining_balance=Decimal("0"),
            available_balance=Decimal("0"),
        )

    async def _load_leave_settings(self, company_id: uuid.UUID | None) -> Any:
        if not company_id:
            return None
        from app.models.settings_models import LeaveSettings
        res = await self.session.execute(select(LeaveSettings).where(LeaveSettings.company_id == company_id))
        return res.scalars().first()

    async def _load_leave_balances(
        self, employee_id: uuid.UUID, years: list[int]
    ) -> dict[tuple[str, int | None], LeaveBalance]:
        stmt = select(LeaveBalance).where(
            LeaveBalance.employee_id == employee_id,
            LeaveBalance.year.in_(years),
        )
        rows = (await self.session.execute(stmt)).scalars().all()
        return {(row.leave_type, row.year): row for row in rows}

    def _compute_balance_detail(
        self,
        *,
        employee: Employee,
        leave_type: str,
        as_of_date: date,
        leave_year_start: date,
        prev_year: int,
        assignments: list[Any],
        direct_policies: list[EmployeeLeavePolicy],
        balances_by_type_year: dict[tuple[str, int | None], LeaveBalance],
        settings: Any,
        pending_days: Decimal,
    ) -> LeaveBalanceDetailResponse:
        active_direct_policies = [
            p for p in direct_policies
            if (p.effective_from is None or p.effective_from <= as_of_date)
            and (p.effective_to is None or p.effective_to >= as_of_date)
        ]
        active_direct_policies.sort(
            key=lambda p: (p.effective_from or date.min),
            reverse=True,
        )

        leave_assignments = [
            a for a in assignments
            if a.leave_policy and (a.leave_policy.leave_type == leave_type or a.leave_policy.name == leave_type)
        ]

        if not leave_assignments:
            matching_policies = [p for p in active_direct_policies if p.leave_type == leave_type]
            if not matching_policies:
                return self._empty_balance_detail(leave_type)
            policy = matching_policies[0]
            annual_entitlement = Decimal(str(policy.total_days or 0))
            used_leaves = Decimal(str(policy.used_days or 0))
            opening_balance = Decimal("0")
            carry_forward_balance = Decimal("0")
            accrued_leaves = Decimal("0")
            manual_credits = Decimal("0")
        else:
            assignment = leave_assignments[0]
            leave_policy = assignment.leave_policy
            annual_entitlement = assignment.allocated_days
            used_leaves = Decimal("0")

            matching_names = {leave_policy.leave_type, leave_policy.name}
            matching_policies = [p for p in active_direct_policies if p.leave_type in matching_names]
            if matching_policies:
                used_leaves = Decimal(str(matching_policies[0].used_days or 0))

            prev_balance = balances_by_type_year.get((leave_type, prev_year))
            if prev_balance and prev_balance.balance_days and prev_balance.balance_days > 0:
                carry_forward_limit = Decimal(
                    str(settings.carry_forward_limit if settings and settings.carry_forward_enabled else 0)
                )
                carry_forward_balance = min(prev_balance.balance_days, carry_forward_limit)
            else:
                carry_forward_balance = Decimal("0")

            accrued_leaves = self._calculate_accrued_leaves_sync(employee, leave_policy, as_of_date)

            current_balance = balances_by_type_year.get((leave_type, leave_year_start.year))
            manual_credits = (
                current_balance.allocated_days - annual_entitlement
                if current_balance and current_balance.allocated_days > annual_entitlement
                else Decimal("0")
            )
            if manual_credits < 0:
                manual_credits = Decimal("0")

            opening_balance = carry_forward_balance

        expired_leaves = Decimal("0")
        current_balance_row = balances_by_type_year.get((leave_type, leave_year_start.year))
        encashment_deductions = (
            Decimal(str(current_balance_row.encashed_days or 0)) if current_balance_row else Decimal("0")
        )

        valid_total_credits = (
            opening_balance
            + annual_entitlement
            + accrued_leaves
            + carry_forward_balance
            + manual_credits
        )

        remaining_balance = valid_total_credits - used_leaves - expired_leaves - encashment_deductions
        if not (settings and settings.allow_negative_balance):
            remaining_balance = max(Decimal("0"), remaining_balance)

        available_balance = remaining_balance - pending_days
        if not (settings and settings.allow_negative_balance):
            available_balance = max(Decimal("0"), available_balance)

        return LeaveBalanceDetailResponse(
            leave_type=leave_type,
            opening_balance=opening_balance,
            annual_entitlement=annual_entitlement,
            accrued_leaves=accrued_leaves,
            carry_forward_balance=carry_forward_balance,
            manual_credits=manual_credits,
            used_leaves=used_leaves,
            pending_reserved_leaves=pending_days,
            expired_leaves=expired_leaves,
            encashment_deductions=encashment_deductions,
            remaining_balance=remaining_balance,
            available_balance=available_balance,
        )

    def _get_leave_year_start(self, company_id: uuid.UUID, as_of_date: date) -> date:
        """Get the leave year start date for a company."""
        return date(as_of_date.year, 1, 1)

    def _calculate_accrued_leaves_sync(
        self,
        employee: Employee,
        leave_policy: LeavePolicy,
        as_of_date: date,
    ) -> Decimal:
        """Calculate accrued leaves based on monthly accrual since joining or leave year start."""
        if not employee.joining_date:
            return Decimal("0")

        leave_year_start = self._get_leave_year_start(employee.company_id, as_of_date)
        accrual_start = max(employee.joining_date, leave_year_start)

        if accrual_start > as_of_date:
            return Decimal("0")

        months_elapsed = (as_of_date.year - accrual_start.year) * 12 + (as_of_date.month - accrual_start.month)
        if as_of_date.day >= accrual_start.day:
            months_elapsed += 1

        if months_elapsed <= 0:
            return Decimal("0")

        annual_days = Decimal(str(leave_policy.days_allowed))
        monthly_accrual = annual_days / Decimal("12")
        accrued = monthly_accrual * Decimal(str(months_elapsed))
        return min(accrued, annual_days).quantize(Decimal("0.1"))

    async def _calculate_accrued_leaves(
        self,
        employee: Employee,
        leave_policy: LeavePolicy,
        leave_type: str,
        as_of_date: date,
    ) -> Decimal:
        return self._calculate_accrued_leaves_sync(employee, leave_policy, as_of_date)

    async def _calculate_expired_leaves(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        as_of_date: date,
    ) -> Decimal:
        return Decimal("0")

    async def _calculate_encashment_deductions(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        as_of_date: date,
    ) -> Decimal:
        employee = await self.repo.get_employee_for_schedule(employee_id)
        if not employee or not employee.company_id:
            return Decimal("0")
        leave_year_start = self._get_leave_year_start(employee.company_id, as_of_date)
        balances = await self._load_leave_balances(employee_id, [leave_year_start.year])
        balance = balances.get((leave_type, leave_year_start.year))
        return Decimal(str(balance.encashed_days or 0)) if balance else Decimal("0")

    async def get_all_balances(self, employee_id: uuid.UUID) -> list[LeaveBalanceDetailResponse]:
        """Get comprehensive balances for all leave types allocated to employee in batched O(1) queries."""
        today = date.today()
        employee = await self.repo.get_employee_for_schedule(employee_id)
        if not employee:
            return []

        assignment_service = LeavePolicyAssignmentService(self.session)
        assignments = await assignment_service.resolve_applicable_policies(
            employee_id, today, auto_create=False, employee=employee
        )
        policies = await self.repo.get_employee_leave_policies(employee_id)

        leave_types: set[str] = set()
        for assignment in assignments:
            if assignment.leave_policy:
                leave_types.add(assignment.leave_policy.leave_type or assignment.leave_policy.name)

        for policy in policies:
            if (policy.effective_from is None or policy.effective_from <= today) and (
                policy.effective_to is None or policy.effective_to >= today
            ):
                leave_types.add(policy.leave_type)

        if not leave_types:
            return []

        leave_year_start = self._get_leave_year_start(employee.company_id, today)
        prev_year = leave_year_start.year - 1 if today >= leave_year_start else leave_year_start.year - 2

        settings = await self._load_leave_settings(employee.company_id)
        balances_by_type_year = await self._load_leave_balances(employee_id, [prev_year, leave_year_start.year])
        pending_by_type = await self.repo.get_pending_leave_days_grouped(employee_id)

        return [
            self._compute_balance_detail(
                employee=employee,
                leave_type=leave_type,
                as_of_date=today,
                leave_year_start=leave_year_start,
                prev_year=prev_year,
                assignments=assignments,
                direct_policies=policies,
                balances_by_type_year=balances_by_type_year,
                settings=settings,
                pending_days=pending_by_type.get(leave_type, Decimal("0.0")),
            )
            for leave_type in sorted(leave_types)
        ]


class LeaveService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = LeaveRepository(session)
        self.balance_calculator = LeaveBalanceCalculator(session)

    async def get_leave_balances(self, employee_id: uuid.UUID) -> list[LeaveBalanceResponse]:
        """Return only leave types allocated to this employee; reads never allocate leave."""
        details = await self.balance_calculator.get_all_balances(employee_id)
        return [
            LeaveBalanceResponse(
                leave_type=balance.leave_type,
                total_days=float(balance.annual_entitlement),
                used_days=float(balance.used_leaves),
                remaining_days=float(balance.remaining_balance),
                pending_days=float(balance.pending_reserved_leaves),
                available_days=float(balance.available_balance),
            )
            for balance in details
        ]

    async def get_comprehensive_balances(self, employee_id: uuid.UUID) -> list[LeaveBalanceDetailResponse]:
        """Get comprehensive leave balances with all components."""
        return await self.balance_calculator.get_all_balances(employee_id)

    async def apply_leave(
        self,
        employee_id: uuid.UUID,
        data: LeaveRequestCreate,
        role: str = "employee",
        idempotency_key: str | None = None,
    ) -> LeaveRequest:
        """Apply for leave with server-side day calculation, backdating check, and pending reservation."""
        # Get employee for company context (populate_existing avoids sparse auth identity-map objects)
        applicant = await self.repo.get_employee_for_schedule(employee_id)
        if not applicant or applicant.is_deleted:
            raise NotFoundException(message="Employee profile not found.")

        company_id = applicant.company_id
        if not company_id:
            raise BadRequestException(message="Employee not associated with a company.")

        # Resolve the applicant's actual authenticated role from DB (never trust stale/spoofed role alone)
        applicant_role, _ = await resolve_authoritative_role(
            self.session, employee=applicant, fallback_role=role
        )
        if applicant_role not in ("employee", "manager", "hr_admin"):
            raise AppException(message="Access denied.", status_code=403)

        # Normalize leave type
        normalized_leave_type = normalize_leave_type(data.leave_type)
        if normalized_leave_type != data.leave_type:
            data.leave_type = normalized_leave_type

        if data.start_date > data.end_date:
            raise BadRequestException(message="Start date must be before or equal to End date.")

        # Compute total days server-side using policy-driven calculation
        duration_type = getattr(data, "duration_type", "FULL_DAY")
        half_day_dates = getattr(data, "half_day_dates", None)

        calculated_days = await calculate_leave_duration(
            self.session,
            employee_id,
            company_id,
            data.leave_type,
            data.start_date,
            data.end_date,
            duration_type=duration_type,
            half_day_dates=half_day_dates,
        )

        if calculated_days <= Decimal("0.0"):
            raise BadRequestException(message="Invalid leave date range - no working days in range.")

        # Validate total_days is a multiple of 0.5
        if (calculated_days * 2) % 1 != 0:
            raise BadRequestException(message="Total days must be in increments of 0.5.")

        # Validate minimum 0.5 days
        if calculated_days < Decimal("0.5"):
            raise BadRequestException(message="Leave must be at least 0.5 days.")

        # Strip reason whitespace and validate minimum length
        stripped_reason = data.reason.strip()
        if len(stripped_reason) < 5:
            raise BadRequestException(message="Reason must be at least 5 characters.")
        data.reason = stripped_reason
        if idempotency_key is not None:
            idempotency_key = idempotency_key.strip()
            if not idempotency_key or len(idempotency_key) > 128:
                raise BadRequestException(message="Idempotency-Key must contain 1 to 128 characters.")
            payload_hash = hashlib.sha256(
                json.dumps(data.model_dump(mode="json", exclude={"total_days"}), sort_keys=True).encode()
            ).hexdigest()
        else:
            payload_hash = None

        # Backdating rules
        if applicant_role != "hr_admin":
            today = date.today()
            allowed_past_date = today - timedelta(days=LEAVE_BACKDATE_DAYS)
            if data.start_date < allowed_past_date:
                raise BadRequestException(
                    message=f"Leave cannot be applied for dates more than {LEAVE_BACKDATE_DAYS} days in the past."
                )

        # Payroll cut-off applies to new leave applications - check ALL affected periods
        await self.validate_payroll_periods_not_locked(company_id, data.start_date, data.end_date, applicant_role)

        from app.services.payroll.legacy_balance_guard import assert_leave_unowned
        await assert_leave_unowned(self.session, company_id, employee_id)

        # assert_leave_unowned holds the employee row lock above. All
        # application writers using this service serialize here, across types.
        if idempotency_key is not None:
            existing_id = await self.session.scalar(
                select(LeaveRequest.id).where(
                    LeaveRequest.employee_id == employee_id,
                    LeaveRequest.idempotency_key == idempotency_key,
                )
            )
            if existing_id is not None:
                existing = await self.repo.get_leave_by_id(existing_id)
                if existing.idempotency_hash != payload_hash:
                    raise ConflictException(message="Idempotency key was used with a different payload.", code="IDEMPOTENCY_KEY_CONFLICT")
                return existing

        # HR Admin leaves must route exclusively to an active same-company Reporting Executive.
        assigned_exec = None
        assigned_exec_user = None
        if applicant_role == "hr_admin":
            assigned_exec, assigned_exec_user = await resolve_assigned_executive_for_hr_admin(
                self.session, applicant
            )
            if assigned_exec is None:
                raise BadRequestException(
                    message=MISSING_REPORTING_EXECUTIVE_MESSAGE,
                    code="REPORTING_EXECUTIVE_REQUIRED",
                )

        # Check for active or pending overlapping leaves
        has_overlap = await self.repo.check_leave_overlap(
            employee_id, data.start_date, data.end_date, duration_type=duration_type
        )
        if has_overlap:
            raise ConflictException(message="You have an overlapping leave request that is active or pending.", code="LEAVE_DATE_OVERLAP")

        # Check policy coverage for the start_date
        policy = await self.repo.get_employee_leave_policy_by_type_for_date(
            employee_id, data.leave_type, target_date=data.start_date, for_update=True
        )
        if not policy:
            raise BadRequestException(message=f"No active leave allocation for {data.leave_type}.", code="LEAVE_POLICY_NOT_CONFIGURED")

        # Check employee eligibility
        await self._validate_employee_eligibility(employee_id, data.leave_type, data.start_date, data.end_date)

        # Count PENDING requests of the same type as reserved: remaining = total - used - sum(pending)
        pending_days = await self.repo.get_pending_leave_days_by_type(employee_id, data.leave_type)
        available_days = policy.total_days - policy.used_days - pending_days
        if available_days < calculated_days:
            raise BadRequestException(
                message=f"Insufficient leave balance. Available (after reserving pending requests): {float(available_days)} days, requested: {float(calculated_days)} days.",
                code="INSUFFICIENT_LEAVE_BALANCE",
            )

        # Create leave request
        new_leave = await self.repo.create_leave_request(
            employee_id=employee_id,
            leave_type=data.leave_type,
            start_date=data.start_date,
            end_date=data.end_date,
            total_days=calculated_days,
            reason=data.reason,
            idempotency_key=idempotency_key,
            idempotency_hash=payload_hash,
            status="PENDING",
            duration_type=duration_type,
            half_day_dates=half_day_dates,
            applicant_role=applicant_role,
            assigned_approver_id=assigned_exec.id if assigned_exec is not None else None,
        )

        # Flush while the employee and policy locks are held. The exclusion
        # constraint is the final arbiter if another writer bypasses this flow.
        try:
            await self.session.flush()
        except IntegrityError as exc:
            await self.session.rollback()
            constraint_name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None) or getattr(exc.orig, "constraint_name", None)
            if constraint_name == "ex_leave_requests_active_occupancy":
                raise ConflictException(message="Leave dates overlap an active request.", code="LEAVE_DATE_OVERLAP") from None
            raise

        await self.session.commit()

        # Notify approving Executive (HR Admin) or Manager/HR (all other roles).
        emp = await self.repo.get_employee_for_schedule(employee_id)
        created_notifications = []
        if emp and emp.company_id:
            from app.services import notification_service
            from app.models.user import User

            try:
                days_str = format_leave_days(calculated_days)
                applicant_name = employee_display_name(emp, fallback="Employee")

                if applicant_role == "hr_admin":
                    exec_uid = (
                        assigned_exec_user.id
                        if assigned_exec_user is not None
                        else (assigned_exec.user_id if assigned_exec is not None else None)
                    )
                    if exec_uid:
                        created_notifications = await notification_service.notify(
                            self.session,
                            company_id=emp.company_id,
                            recipient_ids=[exec_uid],
                            type="leave.requested",
                            category="leave",
                            module="leave",
                            title=f"New Leave Request: {applicant_name}",
                            body=f"New leave request from {applicant_name} for {days_str} day(s).",
                            link=f"/dashboard/executive/leave-approvals?requestId={new_leave.id}",
                            priority="normal",
                            entity={"type": "leave_request", "id": str(new_leave.id)},
                            actor_id=emp.user_id,
                            dedupe_key=f"leave:{new_leave.id}:exec:{exec_uid}:requested",
                            broadcast=False,
                        )
                        await self.session.commit()
                        if created_notifications:
                            notification_service.broadcast_notifications(created_notifications)
                else:
                    manager_user_id = None
                    mgr_id = emp.reporting_manager_id or emp.manager_id
                    if mgr_id:
                        mgr = await self.repo.get_employee_for_schedule(mgr_id)
                        if mgr and mgr.user_id:
                            manager_user_id = mgr.user_id

                    recipient_ids = [manager_user_id] if manager_user_id else []
                    if not recipient_ids:
                        admin_res = await self.session.execute(
                            select(User.id).where(
                                User.company_id == emp.company_id,
                                User.role.in_(["hr_admin", "manager"]),
                            ).limit(5)
                        )
                        recipient_ids = list(admin_res.scalars().all())

                    if recipient_ids:
                        created_notifications = await notification_service.notify(
                            self.session,
                            company_id=emp.company_id,
                            recipient_ids=recipient_ids,
                            type="leave.requested",
                            category="leave",
                            module="leave",
                            title=f"Leave Request: {emp.first_name} {emp.last_name}",
                            body=f"{emp.first_name} {emp.last_name} requested {calculated_days} day(s) of {data.leave_type}.",
                            link=f"/dashboard/leaves?requestId={new_leave.id}",
                            priority="normal",
                            entity={"type": "leave_request", "id": str(new_leave.id)},
                            actor_id=emp.user_id,
                            dedupe_key=f"leave:{new_leave.id}:requested",
                            broadcast=False,
                        )
                        await self.session.commit()
                        if created_notifications:
                            notification_service.broadcast_notifications(created_notifications)
            except Exception as notif_err:
                logger.warning("Failed to dispatch leave requested notification: %s", notif_err, exc_info=True)
                try:
                    await self.session.rollback()
                except Exception:
                    pass

        refreshed = await self.repo.get_leave_by_id(new_leave.id)
        if refreshed is not None:
            return refreshed
        try:
            await self.session.refresh(new_leave)
        except InvalidRequestError:
            # new_leave may not be persistent within this session (e.g. when
            # create_leave_request is mocked in tests). The object is still valid.
            pass
        return new_leave

    async def _validate_employee_eligibility(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        start_date: date,
        end_date: date,
    ) -> None:
        """Validate employee eligibility for leave application."""
        emp = await self.repo.get_employee_for_schedule(employee_id)
        if not emp:
            raise NotFoundException(message="Employee profile not found.")

        # Check employment status
        if emp.is_deactivated:
            raise BadRequestException(message="Cannot apply for leave: Employee is inactive or terminated.")

        # Check joining date
        if emp.joining_date and start_date < emp.joining_date:
            raise BadRequestException(
                message=f"Cannot apply for leave before joining date ({emp.joining_date})."
            )

        # Check termination/last working date
        if emp.deactivated_at and end_date > emp.deactivated_at.date():
            raise BadRequestException(message="Cannot apply for leave after employment end date.")

        # Check probation restrictions
        if emp.employment_status == "PROBATION" and emp.probation_end_date:
            if start_date < emp.probation_end_date:
                # Check if leave type is allowed during probation
                policy = await self.repo.get_employee_leave_policy_by_type_for_date(
                    employee_id, leave_type, target_date=start_date
                )
                if policy and policy.min_advance_notice_days is not None:
                    # Could add probation-specific restrictions here
                    pass

        # Check leave type eligibility
        # Some leave types may have tenure requirements (e.g., maternity leave after 1 year)
        # This would be configured in leave policy settings

        # Check notice period restrictions
        if emp.employment_status == "NOTICE_PERIOD":
            # May restrict certain leave types during notice period
            pass

        # Check supporting document requirements for certain leave types
        # Would be validated at submission or approval time

    async def get_employee_leaves(
        self, employee_id: uuid.UUID, limit: int = 100, offset: int = 0
    ) -> list[LeaveRequest]:
        return await self.repo.get_leaves_for_employee(employee_id, limit=limit, offset=offset)

    async def get_employee_leaves_page(
        self, employee_id: uuid.UUID, limit: int = 100, offset: int = 0
    ) -> tuple[list[Any], int]:
        return await self.repo.get_leaves_for_employee_dtos_with_count(employee_id, limit=limit, offset=offset)

    async def count_employee_leaves(self, employee_id: uuid.UUID) -> int:
        return await self.repo.count_leaves_for_employee(employee_id)

    async def _resolve_pending_scope(
        self,
        caller_user_id: uuid.UUID | None,
        caller_role: str,
        company_id: uuid.UUID,
    ) -> dict[str, Any] | None:
        """Resolve DB-authoritative pending queue filter for hr_admin, manager, or executive."""
        norm_role = normalize_leave_role(caller_role)
        if caller_user_id is not None:
            auth_role, auth_user = await resolve_authoritative_role(
                self.session, user_id=caller_user_id, fallback_role=caller_role
            )
            if auth_user is not None and (
                bool(auth_user.is_deleted)
                or not bool(auth_user.is_active)
                or (auth_user.company_id is not None and auth_user.company_id != company_id)
            ):
                return None
            if auth_role:
                norm_role = auth_role

        if norm_role == "executive":
            if not caller_user_id:
                return None
            exec_emp = await self.repo.get_employee_by_user_id(caller_user_id)
            if not exec_emp or exec_emp.company_id != company_id or not is_employee_and_user_active(exec_emp):
                return None
            return {
                "manager_employee_id": None,
                "executive_employee_id": exec_emp.id,
                "exclude_hr_admin": False,
            }

        if norm_role == "manager":
            mgr_emp_id = (
                await self.repo.get_employee_id_by_user_id(caller_user_id)
                if caller_user_id
                else None
            )
            if not mgr_emp_id:
                return None
            return {
                "manager_employee_id": mgr_emp_id,
                "executive_employee_id": None,
                "exclude_hr_admin": True,
            }

        if norm_role == "hr_admin":
            return {
                "manager_employee_id": None,
                "executive_employee_id": None,
                "exclude_hr_admin": True,
            }

        return None

    async def get_pending_leaves(
        self,
        company_id: uuid.UUID,
        caller_user_id: uuid.UUID | None = None,
        caller_role: str = "hr_admin",
        limit: int = 100,
        offset: int = 0,
    ) -> list[LeaveRequest]:
        """Fetch pending leaves strictly scoped by role and reporting hierarchy."""
        scope = await self._resolve_pending_scope(caller_user_id, caller_role, company_id)
        if scope is None:
            return []
        return await self.repo.get_pending_leaves(
            company_id,
            manager_employee_id=scope["manager_employee_id"],
            executive_employee_id=scope["executive_employee_id"],
            exclude_hr_admin=scope["exclude_hr_admin"],
            limit=limit,
            offset=offset,
        )

    async def get_pending_leaves_page(
        self,
        company_id: uuid.UUID,
        caller_user_id: uuid.UUID | None = None,
        caller_role: str = "hr_admin",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[Any], int]:
        """Fetch pending leaves and total count strictly scoped by role and hierarchy."""
        scope = await self._resolve_pending_scope(caller_user_id, caller_role, company_id)
        if scope is None:
            return [], 0
        return await self.repo.get_pending_leave_dtos_with_count(
            company_id,
            manager_employee_id=scope["manager_employee_id"],
            executive_employee_id=scope["executive_employee_id"],
            exclude_hr_admin=scope["exclude_hr_admin"],
            limit=limit,
            offset=offset,
        )

    async def count_pending_leaves(
        self,
        company_id: uuid.UUID,
        caller_user_id: uuid.UUID | None = None,
        caller_role: str = "hr_admin",
    ) -> int:
        scope = await self._resolve_pending_scope(caller_user_id, caller_role, company_id)
        if scope is None:
            return 0
        return await self.repo.count_pending_leaves(
            company_id,
            manager_employee_id=scope["manager_employee_id"],
            executive_employee_id=scope["executive_employee_id"],
            exclude_hr_admin=scope["exclude_hr_admin"],
        )

    async def get_approver_context(
        self,
        employee_id: uuid.UUID,
        *,
        fallback_role: str | None = None,
    ) -> LeaveApproverContextResponse:
        """Resolve the applicant's approval routing status for /dashboard/leaves."""
        emp = await self.repo.get_employee_for_schedule(employee_id)
        if not emp or emp.is_deleted:
            raise NotFoundException(message="Employee profile not found.")
        applicant_role, _ = await resolve_authoritative_role(
            self.session, employee=emp, fallback_role=fallback_role
        )
        if applicant_role == "hr_admin":
            exec_emp, _ = await resolve_assigned_executive_for_hr_admin(self.session, emp)
            if exec_emp is None:
                return LeaveApproverContextResponse(
                    applicant_role="hr_admin",
                    requires_reporting_executive=True,
                    can_apply_leave=False,
                    blocking_reason=MISSING_REPORTING_EXECUTIVE_MESSAGE,
                    reporting_executive=None,
                )
            return LeaveApproverContextResponse(
                applicant_role="hr_admin",
                requires_reporting_executive=True,
                can_apply_leave=True,
                blocking_reason=None,
                reporting_executive=ReportingExecutiveInfo(
                    id=exec_emp.id,
                    employee_code=exec_emp.employee_id,
                    full_name=employee_display_name(exec_emp, fallback="Executive"),
                    designation=exec_emp.designation,
                    department=exec_emp.department,
                    profile_photo_url=safe_profile_photo_url(exec_emp.profile_photo_url),
                    company_email=exec_emp.company_email,
                    is_active=True,
                ),
            )
        # Non-HR roles preserve existing behavior
        mgr_info = None
        mgr_id = emp.reporting_manager_id or emp.manager_id
        if mgr_id:
            mgr_emp = await self.repo.get_employee_by_id(mgr_id)
            if mgr_emp and mgr_emp.company_id == emp.company_id:
                mgr_info = ReportingExecutiveInfo(
                    id=mgr_emp.id,
                    employee_code=mgr_emp.employee_id,
                    full_name=employee_display_name(mgr_emp, fallback="Manager"),
                    designation=mgr_emp.designation,
                    department=mgr_emp.department,
                    profile_photo_url=safe_profile_photo_url(mgr_emp.profile_photo_url),
                    company_email=None,
                    is_active=is_employee_and_user_active(mgr_emp),
                )
        return LeaveApproverContextResponse(
            applicant_role=applicant_role or "employee",
            requires_reporting_executive=False,
            can_apply_leave=True,
            blocking_reason=None,
            reporting_executive=mgr_info,
        )

    async def get_leave_detail(
        self,
        leave_id: uuid.UUID,
        *,
        viewer_user_id: uuid.UUID,
        viewer_role: str | None,
        viewer_company_id: uuid.UUID,
    ) -> LeaveRequestDetailResponse:
        """Fetch a single leave request with timeline and attachments under centralized authorization."""
        leave = await self.repo.get_leave_by_id(leave_id)
        if not leave:
            raise NotFoundException(message="Leave request not found.")
        await authorize_leave_view(
            self.session,
            leave=leave,
            viewer_user_id=viewer_user_id,
            viewer_role=viewer_role,
            viewer_company_id=viewer_company_id,
        )
        timeline = await self.repo.get_leave_timeline_events(leave, viewer_company_id)
        return self.repo.serialize_leave_detail(leave, timeline=timeline, include_attachments=True)

    async def get_executive_leave_approvals_summary(
        self,
        *,
        company_id: uuid.UUID,
        executive_user_id: uuid.UUID,
    ) -> ExecutiveLeaveApprovalSummary:
        """Return real KPI counts for an authenticated Executive's HR Admin leave approval queue."""
        exec_emp = await self.repo.get_employee_by_user_id(executive_user_id)
        if not exec_emp or exec_emp.company_id != company_id or not is_employee_and_user_active(exec_emp):
            return ExecutiveLeaveApprovalSummary()
        return await self.repo.get_executive_leave_approval_summary(
            company_id=company_id,
            executive_employee_id=exec_emp.id,
            executive_user_id=executive_user_id,
        )

    async def get_executive_leave_approvals_page(
        self,
        *,
        company_id: uuid.UUID,
        executive_user_id: uuid.UUID,
        tab: str = "pending",
        search: str | None = None,
        leave_type: str | None = None,
        department: str | None = None,
        from_date: date | None = None,
        to_date: date | None = None,
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[LeaveRequestDetailResponse], int]:
        """Return paginated Executive Leave Approvals strictly scoped to assigned HR Admins."""
        exec_emp = await self.repo.get_employee_by_user_id(executive_user_id)
        if not exec_emp or exec_emp.company_id != company_id or not is_employee_and_user_active(exec_emp):
            return [], 0
        tab_norm = (tab or "pending").strip().lower()
        status_map = {
            "pending": "PENDING",
            "approved": "APPROVED",
            "rejected": "REJECTED",
            "history": "HISTORY",
            "all": "ALL",
        }
        status_filter = status_map.get(tab_norm, "PENDING")
        items, total = await self.get_all_leave_requests(
            company_id=company_id,
            executive_employee_id=exec_emp.id,
            executive_user_id=executive_user_id,
            status=status_filter,
            department=department,
            leave_type=leave_type,
            search=search,
            from_date=from_date,
            to_date=to_date,
            page=page,
            limit=limit,
        )
        dtos = [self.repo.serialize_leave_detail(item, include_attachments=True) for item in items]
        return dtos, total

    async def review_leave(
        self,
        leave_id: uuid.UUID,
        status: str,
        reviewer_user_id: uuid.UUID,
        reviewer_role: str,
        reviewer_company_id: uuid.UUID,
        rejection_reason: str | None = None,
    ) -> LeaveRequest:
        """Review leave with FOR UPDATE locking and centralized leave approval authorization."""
        leave = await self.repo.get_leave_by_id(leave_id, for_update=True)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        auth = await authorize_leave_review(
            self.session,
            leave=leave,
            reviewer_user_id=reviewer_user_id,
            reviewer_role=reviewer_role,
            reviewer_company_id=reviewer_company_id,
        )
        emp = leave.employee
        eff_reviewer_role = auth.reviewer_role
        previous_status = leave.status

        if leave.status != "PENDING":
            same_reviewer = leave.reviewed_by_id == reviewer_user_id or (
                status == "APPROVED" and leave.approved_by_id == reviewer_user_id
            )
            same_rejection = status != "REJECTED" or (
                (leave.rejection_reason or "").strip() == (rejection_reason or "").strip()
            )
            if leave.status == status and same_reviewer and same_rejection:
                return leave
            raise ConflictException(
                message="Leave request has already been reviewed.",
                code="INVALID_LEAVE_TRANSITION" if leave.status != status else "LEAVE_ALREADY_REVIEWED",
            )

        # Backfill routing metadata on legacy rows reviewed under the new workflow
        if not leave.applicant_role:
            leave.applicant_role = auth.applicant_role
        if auth.applicant_role == "hr_admin" and auth.assigned_executive_id is not None:
            leave.assigned_approver_id = auth.assigned_executive_id

        # Check all affected payroll periods for retroactive approval
        await self.validate_payroll_periods_not_locked(
            reviewer_company_id, leave.start_date, leave.end_date, eff_reviewer_role
        )
        
        period = await assert_attendance_period_editable(
            self.session, reviewer_company_id, leave.start_date,
            action="review leave for a closed payroll period",
            allow_retroactive=True, actor_role=eff_reviewer_role,
        )
        retroactive = attendance_period_block_reason(period) is not None

        is_postgresql = getattr(getattr(getattr(self.session, "bind", None), "dialect", None), "name", None) == "postgresql"

        if status == "APPROVED":
            from app.services.payroll.legacy_balance_guard import assert_leave_unowned
            await assert_leave_unowned(self.session, reviewer_company_id, leave.employee_id)
            leave.approved_by_id = reviewer_user_id
            leave.rejection_reason = None
            leave.reviewed_by_id = reviewer_user_id
            leave.reviewed_at = datetime.utcnow()

            # Concurrency & Balance Integrity: lock policy row and re-verify remaining balance
            policy = await self.repo.get_employee_leave_policy_by_type_for_date(
                leave.employee_id, leave.leave_type, target_date=leave.start_date, for_update=True
            )
            if not policy:
                raise BadRequestException(message=f"No active leave policy found for {leave.leave_type}.")

            # Exclude current request from pending reservations during approval
            pending_days = await self.repo.get_pending_leave_days_by_type(
                leave.employee_id, leave.leave_type, exclude_leave_id=leave.id
            )
            remaining = policy.total_days - policy.used_days - pending_days
            if remaining < leave.total_days:
                raise BadRequestException(
                    message=f"Insufficient leave balance to approve this request. Remaining: {float(remaining)} days, required: {float(leave.total_days)} days."
                )

            # Record immutable balance debit transaction before mutating used_days (prevents duplicate deductions)
            if is_postgresql:
                debit_stmt = (
                    pg_insert(LeaveBalanceTransaction.__table__)
                    .values(
                        id=uuid.uuid4(),
                        company_id=reviewer_company_id,
                        employee_id=leave.employee_id,
                        leave_request_id=leave.id,
                        actor_id=reviewer_user_id,
                        operation="DEBIT",
                        days=leave.total_days,
                    )
                    .on_conflict_do_nothing(constraint="uq_leave_balance_transaction_operation")
                    .returning(LeaveBalanceTransaction.id)
                )
                debit_id = (await self.session.execute(debit_stmt)).scalar_one_or_none()
                if debit_id is None:
                    raise ConflictException(
                        message="Leave balance has already been debited for this request.",
                        code="LEAVE_ALREADY_REVIEWED",
                    )
            else:
                existing_tx = await self.session.scalar(
                    select(LeaveBalanceTransaction.id).where(
                        LeaveBalanceTransaction.leave_request_id == leave.id,
                        LeaveBalanceTransaction.operation == "DEBIT",
                    )
                )
                if existing_tx is not None:
                    raise ConflictException(
                        message="Leave balance has already been debited for this request.",
                        code="LEAVE_ALREADY_REVIEWED",
                    )
                self.session.add(
                    LeaveBalanceTransaction(
                        id=uuid.uuid4(),
                        company_id=reviewer_company_id,
                        employee_id=leave.employee_id,
                        leave_request_id=leave.id,
                        actor_id=reviewer_user_id,
                        operation="DEBIT",
                        days=leave.total_days,
                    )
                )

            # Create attendance records BEFORE setting leave.status='APPROVED' so
            # ShiftService does not resolve the day as an already-approved leave off-day.
            await self._sync_attendance_for_approved_leave(leave)

            # Deduct balance and transition status atomically
            policy.used_days += leave.total_days
            leave.status = "APPROVED"

            # Reconcile published roster entries overlapping approved leave per org policy (R15)
            await self._reconcile_roster_on_approved_leave(
                leave=leave,
                employee=emp,
                company_id=reviewer_company_id,
                actor_user_id=reviewer_user_id,
            )

            if retroactive:
                from app.models.payroll_models import PayrollPeriod
                from app.services.payroll.arrear_service import ArrearService
                await ArrearService.create_arrear(
                    self.session, employee_id=leave.employee_id, company_id=reviewer_company_id,
                    source_period_id=period.id if isinstance(period, PayrollPeriod) else None,
                    arrear_type="LEAVE_REVERSAL", delta_days=-leave.total_days,
                    calculation_json={"leave_request_id": str(leave.id), "leave_days": str(leave.total_days), "direction": "RECOVERY"},
                    created_by=reviewer_user_id,
                )

        elif status == "REJECTED":
            if not rejection_reason or not rejection_reason.strip():
                raise BadRequestException(message="Rejection reason is required.")
            stripped_reason = rejection_reason.strip()
            if len(stripped_reason) < 3:
                raise BadRequestException(message="Rejection reason must be at least 3 characters.")
            leave.rejection_reason = stripped_reason
            leave.approved_by_id = None
            leave.reviewed_by_id = reviewer_user_id
            leave.reviewed_at = datetime.utcnow()
            leave.status = "REJECTED"
        else:
            raise BadRequestException(message=f"Invalid review status: {status}")

        # Record durable audit event for the final outcome
        if is_postgresql:
            event_stmt = (
                pg_insert(LeaveReviewEvent.__table__)
                .values(
                    id=uuid.uuid4(),
                    company_id=reviewer_company_id,
                    leave_request_id=leave.id,
                    actor_id=reviewer_user_id,
                    outcome=status,
                    reason=leave.rejection_reason,
                    applicant_id=leave.employee_id,
                    applicant_role=auth.applicant_role,
                    assigned_executive_id=auth.assigned_executive_id,
                    reviewer_role=auth.reviewer_role,
                    previous_status=previous_status,
                    new_status=status,
                )
                .on_conflict_do_nothing(constraint="uq_leave_review_event_outcome")
                .returning(LeaveReviewEvent.id)
            )
            event_id = (await self.session.execute(event_stmt)).scalar_one_or_none()
            if event_id is None:
                raise ConflictException(
                    message="Leave request review outcome has already been recorded.",
                    code="LEAVE_ALREADY_REVIEWED",
                )
        else:
            existing_event = await self.session.scalar(
                select(LeaveReviewEvent.id).where(
                    LeaveReviewEvent.leave_request_id == leave.id,
                    LeaveReviewEvent.outcome == status,
                )
            )
            if existing_event is not None:
                raise ConflictException(
                    message="Leave request review outcome has already been recorded.",
                    code="LEAVE_ALREADY_REVIEWED",
                )
            self.session.add(
                LeaveReviewEvent(
                    id=uuid.uuid4(),
                    company_id=reviewer_company_id,
                    leave_request_id=leave.id,
                    actor_id=reviewer_user_id,
                    outcome=status,
                    reason=leave.rejection_reason,
                    applicant_id=leave.employee_id,
                    applicant_role=auth.applicant_role,
                    assigned_executive_id=auth.assigned_executive_id,
                    reviewer_role=auth.reviewer_role,
                    previous_status=previous_status,
                    new_status=status,
                )
            )

        # Surface leave, balance, attendance, and audit write failures before notifications.
        # A failed flush aborts the request transaction and preserves its SQLSTATE.
        await self.session.flush()

        # Persist requester notification atomically in the same transaction (isolated via savepoint),
        # and broadcast over SSE only after commit succeeds.
        created_notifications = []
        if emp and emp.user_id and emp.company_id:
            from app.services import notification_service

            is_approved = status == "APPROVED"
            title = f"Leave Request {'Approved' if is_approved else 'Rejected'}: {leave.leave_type}"
            if auth.applicant_role == "hr_admin":
                body = (
                    f"Your leave request has been approved by {auth.reviewer_name}."
                    if is_approved
                    else f"Your leave request has been rejected by {auth.reviewer_name}. Reason: {leave.rejection_reason or 'No reason provided'}."
                )
            else:
                body = (
                    f"Your {leave.leave_type} leave request for {leave.total_days} day(s) has been approved."
                    if is_approved
                    else f"Your {leave.leave_type} leave request was rejected: {leave.rejection_reason or 'No reason provided'}."
                )
            dedupe_action = "approved" if is_approved else "rejected"
            try:
                async with self.session.begin_nested():
                    created_notifications = await notification_service.notify(
                        self.session,
                        company_id=emp.company_id,
                        recipient_ids=[emp.user_id],
                        type=f"leave.{dedupe_action}",
                        category="leave",
                        module="leave",
                        title=title,
                        body=body,
                        link=f"/dashboard/leaves?requestId={leave.id}",
                        priority="high" if is_approved else "normal",
                        entity={"type": "leave_request", "id": str(leave.id)},
                        actor_id=reviewer_user_id,
                        dedupe_key=f"leave:{leave.id}:{dedupe_action}",
                        broadcast=False,
                    )
            except Exception as notif_err:
                logger.warning("Failed to dispatch leave reviewed notification: %s", notif_err, exc_info=True)

        await self.session.commit()

        if created_notifications:
            from app.services import notification_service
            notification_service.broadcast_notifications(created_notifications)

        refreshed = await self.repo.get_leave_by_id(leave.id)
        if refreshed is not None:
            return refreshed
        await self.session.refresh(leave)
        return leave

    async def _sync_attendance_for_approved_leave(self, leave: LeaveRequest) -> None:
        """Sync attendance records for approved leave."""
        from app.attendance.models.attendance import Attendance, AttendanceState

        current_date = leave.start_date
        half_day_dates = {
            value if isinstance(value, date) else date.fromisoformat(value)
            for value in (leave.half_day_dates or [])
        }
        is_postgresql = getattr(getattr(getattr(self.session, "bind", None), "dialect", None), "name", None) == "postgresql"
        while current_date <= leave.end_date:
            if not await is_working_day(
                self.session, leave.employee.company_id, leave.employee_id, current_date, leave.leave_type,
                employee=leave.employee,
            ):
                current_date += timedelta(days=1)
                continue
            # Check if attendance record exists
            existing_stmt = select(Attendance).where(
                Attendance.employee_id == leave.employee_id,
                Attendance.company_id == leave.employee.company_id,
                Attendance.date == current_date,
            ).with_for_update()
            existing_result = await self.session.execute(existing_stmt)
            existing = existing_result.scalars().first()

            is_half_day = False
            if leave.start_date == leave.end_date and leave.duration_type in ("HALF_DAY", "FIRST_HALF", "SECOND_HALF"):
                is_half_day = True
            elif current_date in half_day_dates:
                is_half_day = True

            if leave.leave_type == "Unpaid Leave":
                attendance_status = "LOP"
            elif is_half_day:
                attendance_status = "Half Day Leave"
            else:
                attendance_status = leave.leave_type

            if not existing and is_postgresql:
                synthetic_time = datetime.combine(current_date, datetime.min.time())
                statement = (
                    pg_insert(Attendance.__table__)
                    .values(
                        id=uuid.uuid4(), employee_id=leave.employee_id,
                        company_id=leave.employee.company_id,
                        leave_request_id=leave.id, date=current_date,
                        check_in_time=synthetic_time, check_out_time=synthetic_time,
                        working_hours=0.0, punch_type="LEAVE",
                        status=attendance_status, attendance_state=AttendanceState.CORRECTED,
                        notes=f"Leave approved: {leave.leave_type} ({leave.total_days} days)",
                        verified=True, punch_verified_by="LEAVE_APPROVAL",
                    )
                    .on_conflict_do_nothing(constraint="uq_employee_date_attendance")
                    .returning(Attendance.id)
                )
                inserted = (await self.session.execute(statement)).scalar_one_or_none()
                if inserted is not None:
                    current_date += timedelta(days=1)
                    continue
                existing = (await self.session.execute(existing_stmt)).scalars().first()

            if existing:
                # A half-day leave can coexist with an actual punch; payroll reads
                # the approved leave separately. Never replace the punch details.
                if is_half_day and existing.punch_verified_by != "LEAVE_APPROVAL":
                    current_date += timedelta(days=1)
                    continue
                if existing.punch_verified_by != "LEAVE_APPROVAL" or existing.leave_request_id != leave.id:
                    raise ConflictException(
                        message=f"Attendance already exists for {current_date}; resolve the conflict before approving leave.",
                        code="ATTENDANCE_CONFLICT",
                    )
                existing.status = attendance_status
                existing.attendance_state = AttendanceState.CORRECTED
                existing.notes = f"Leave approved: {leave.leave_type} ({leave.total_days} days)"
                existing.check_out_time = existing.check_out_time or existing.check_in_time
                existing.working_hours = 0.0
            else:
                # Non-PostgreSQL fallback used by lightweight local tests.
                synthetic_time = datetime.combine(current_date, datetime.min.time())
                attendance = Attendance(
                    employee_id=leave.employee_id,
                    company_id=leave.employee.company_id,
                    leave_request_id=leave.id,
                    date=current_date,
                    check_in_time=synthetic_time,
                    check_out_time=synthetic_time,
                    working_hours=0.0,
                    punch_type="LEAVE",
                    status=attendance_status,
                    attendance_state=AttendanceState.CORRECTED,
                    notes=f"Leave approved: {leave.leave_type} ({leave.total_days} days)",
                    verified=True,
                    punch_verified_by="LEAVE_APPROVAL",
                )
                self.session.add(attendance)

            current_date += timedelta(days=1)

    async def _reconcile_roster_on_approved_leave(
        self,
        *,
        leave: LeaveRequest,
        employee: Employee,
        company_id: uuid.UUID,
        actor_user_id: uuid.UUID | None,
    ) -> None:
        """Reconcile any overlapping planned/published roster entries on leave approval (R15)."""
        from app.attendance.services.roster_integration_hooks import reconcile_post_publish_leave

        await reconcile_post_publish_leave(
            self.session,
            company_id=company_id,
            employee_id=leave.employee_id,
            start_date=leave.start_date,
            end_date=leave.end_date,
            leave_request_id=leave.id,
            leave_type=leave.leave_type,
            duration_type=getattr(leave, "duration_type", None) or "FULL_DAY",
            half_day_dates=getattr(leave, "half_day_dates", None),
            actor_user_id=actor_user_id,
        )

    async def cancel_leave(
        self,
        leave_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        caller_role: str,
        caller_company_id: uuid.UUID,
    ) -> LeaveRequest:
        """Cancel a leave request.
        PENDING -> CANCELLED (no balance change, regardless of dates).
        APPROVED & future start_date -> CANCELLED + refund used_days.
        REJECTED/CANCELLED -> error.
        """
        if caller_role.lower() not in ("employee", "manager", "hr_admin"):
            raise AppException(message="Access denied.", status_code=403)

        leave = await self.repo.get_leave_by_id(leave_id, for_update=True)
        if not leave:
            raise NotFoundException(message="Leave request not found.")

        # Tenant isolation
        emp = leave.employee
        if not emp or emp.company_id != caller_company_id:
            raise NotFoundException(message="Leave request not found.")

        # Check all affected payroll periods for cancellation
        await self.validate_payroll_periods_not_locked(
            caller_company_id, leave.start_date, leave.end_date, caller_role
        )

        await assert_attendance_period_editable(
            self.session, caller_company_id, leave.start_date,
            action="modify or cancel leave",
        )

        # Ownership / Role check: only owner or HR Admin can cancel (HR Admin leaves: owner only)
        is_owner = emp.user_id == caller_user_id
        is_admin = normalize_leave_role(caller_role) == "hr_admin"
        applicant_role_resolved, _ = await resolve_authoritative_role(self.session, employee=emp)
        if (leave.applicant_role == "hr_admin" or applicant_role_resolved == "hr_admin") and not is_owner:
            raise AppException(message="Only the requesting HR Admin can cancel their own leave request.", status_code=403)
        if not (is_owner or is_admin):
            raise AppException(message="You can only cancel your own leave requests.", status_code=403)

        if leave.status == "PENDING":
            leave.status = "CANCELLED"
            # No balance change needed for pending leaves
        elif leave.status == "APPROVED":
            from app.attendance.utils.timezone import company_today, get_company_tz

            today = company_today(await get_company_tz(self.session, str(caller_company_id)))
            if leave.start_date <= today:
                raise BadRequestException(message="Cannot cancel an approved leave that has already started or passed.")

            from app.services.payroll.legacy_balance_guard import assert_leave_unowned
            await assert_leave_unowned(self.session, caller_company_id, leave.employee_id)
            leave.status = "CANCELLED"
            # Record immutable balance restoration transaction before refunding used_days
            should_refund = True
            is_postgresql = getattr(getattr(getattr(self.session, "bind", None), "dialect", None), "name", None) == "postgresql"
            if is_postgresql:
                restore_stmt = (
                    pg_insert(LeaveBalanceTransaction.__table__)
                    .values(
                        id=uuid.uuid4(),
                        company_id=caller_company_id,
                        employee_id=leave.employee_id,
                        leave_request_id=leave.id,
                        actor_id=caller_user_id,
                        operation="RESTORATION",
                        days=leave.total_days,
                    )
                    .on_conflict_do_nothing(constraint="uq_leave_balance_transaction_operation")
                    .returning(LeaveBalanceTransaction.id)
                )
                restore_id = (await self.session.execute(restore_stmt)).scalar_one_or_none()
                should_refund = restore_id is not None
            else:
                existing_restore = await self.session.scalar(
                    select(LeaveBalanceTransaction.id).where(
                        LeaveBalanceTransaction.leave_request_id == leave.id,
                        LeaveBalanceTransaction.operation == "RESTORATION",
                    )
                )
                if existing_restore is not None:
                    should_refund = False
                else:
                    self.session.add(
                        LeaveBalanceTransaction(
                            id=uuid.uuid4(),
                            company_id=caller_company_id,
                            employee_id=leave.employee_id,
                            leave_request_id=leave.id,
                            actor_id=caller_user_id,
                            operation="RESTORATION",
                            days=leave.total_days,
                        )
                    )

            # Refund used_days
            if should_refund:
                policy = await self.repo.get_employee_leave_policy_by_type_for_date(
                    leave.employee_id, leave.leave_type, target_date=leave.start_date, for_update=True
                )
                if policy:
                    policy.used_days = max(Decimal("0.0"), policy.used_days - leave.total_days)

            # Reverse attendance records
            await self._reverse_attendance_for_cancelled_leave(leave)

            # Create payroll adjustment if needed
            if leave.start_date < today:
                from app.services.payroll.arrear_service import ArrearService
                await ArrearService.create_arrear(
                    self.session,
                    employee_id=leave.employee_id,
                    company_id=caller_company_id,
                    source_period_id=None,
                    arrear_type="LEAVE_REVERSAL",
                    delta_days=leave.total_days,
                    calculation_json={"leave_request_id": str(leave.id), "leave_days": str(leave.total_days), "direction": "RESTORATION", "cancelled": True},
                    created_by=caller_user_id,
                )
        elif leave.status in ("CANCELLED", "REJECTED"):
            raise BadRequestException(message=f"Leave request is already {leave.status.lower()}.")
        else:
            raise BadRequestException(message=f"Cannot cancel leave request in status {leave.status}.")

        await self.session.commit()
        refreshed = await self.repo.get_leave_by_id(leave.id)
        if refreshed is not None:
            return refreshed
        await self.session.refresh(leave)
        return leave

    async def _reverse_attendance_for_cancelled_leave(self, leave: LeaveRequest) -> None:
        """Reverse attendance records for cancelled leave."""
        from app.attendance.models.attendance import Attendance

        current_date = leave.start_date
        while current_date <= leave.end_date:
            existing_stmt = select(Attendance).where(
                Attendance.employee_id == leave.employee_id,
                Attendance.company_id == leave.employee.company_id,
                Attendance.leave_request_id == leave.id,
                Attendance.date == current_date,
            )
            existing_result = await self.session.execute(existing_stmt)
            existing = existing_result.scalars().first()

            if existing and existing.punch_verified_by == "LEAVE_APPROVAL" and existing.leave_request_id == leave.id:
                await self.session.delete(existing)

            current_date += timedelta(days=1)

    async def get_company_employees(
        self,
        company_id: uuid.UUID,
        search: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> list[LeaveEmployeeItem]:
        """List employees in the caller's company for HR Admin dropdown/management."""
        offset = (page - 1) * limit
        employees = await self.repo.get_company_employees(
            company_id=company_id, search=search, limit=limit, offset=offset
        )
        items: list[LeaveEmployeeItem] = []
        for emp in employees:
            first = emp.first_name or ""
            last = emp.last_name or ""
            full_name = f"{first} {last}".strip() or "Employee"

            dept_name = None
            if getattr(emp, "department_rel", None) and emp.department_rel:
                dept_name = getattr(emp.department_rel, "department_name", None) or getattr(emp.department_rel, "name", None)
            if not dept_name:
                dept_name = emp.department or ""

            items.append(
                LeaveEmployeeItem(
                    id=emp.id,
                    employee_code=emp.employee_id,
                    full_name=full_name,
                    department=dept_name,
                    designation=emp.designation or "",
                )
            )
        return items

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
        page: int = 1,
        limit: int = 20,
    ) -> tuple[list[LeaveRequest], int]:
        """Get leave requests scoped to caller role with filters."""
        offset = (page - 1) * limit
        items = await self.repo.get_all_leave_requests(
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
            limit=limit,
            offset=offset,
        )
        total = await self.repo.count_all_leave_requests(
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
        return items, total

    async def calculate_leave_allocation_per_period(
        self,
        employee_id: uuid.UUID,
        leave_type: str,
        start_date: date,
        end_date: date,
        duration_type: LeaveDurationType = "FULL_DAY",
        half_day_dates: list[date] | None = None,
    ) -> list[dict]:
        """Calculate leave days allocated per entitlement period (year).
        
        Returns a list of dicts with: period_start, period_end, leave_days, policy_id
        """
        from app.models.payroll_models import PayrollPeriod
        
        applicant = await self.session.get(Employee, employee_id)
        if not applicant or not applicant.company_id:
            return []
        
        company_id = applicant.company_id
        allocation = []
        current_date = start_date
        
        while current_date <= end_date:
            # Get the payroll period for this date
            period_stmt = select(PayrollPeriod).where(
                PayrollPeriod.company_id == company_id,
                PayrollPeriod.start_date <= current_date,
                PayrollPeriod.end_date >= current_date,
            ).order_by(PayrollPeriod.start_date.desc()).limit(1)
            period_result = await self.session.execute(period_stmt)
            period = period_result.scalars().first()
            
            if period:
                period_end = min(end_date, period.end_date)
            else:
                # Fallback to calendar year
                period_end = min(end_date, date(current_date.year, 12, 31))
            
            # Calculate days for this period segment
            segment_days = await calculate_leave_duration(
                self.session,
                employee_id,
                company_id,
                leave_type,
                current_date,
                period_end,
                duration_type=duration_type if current_date == start_date else "FULL_DAY",
                half_day_dates=half_day_dates,
            )
            
            if segment_days > 0:
                # Get policy for this period
                policy = await self.repo.get_employee_leave_policy_by_type_for_date(
                    employee_id, leave_type, target_date=current_date
                )
                allocation.append({
                    "period_start": current_date,
                    "period_end": period_end,
                    "leave_days": segment_days,
                    "policy_id": policy.id if policy else None,
                    "payroll_period_id": period.id if period else None,
                })
            
            current_date = period_end + timedelta(days=1)
        
        return allocation

    async def check_all_affected_payroll_periods(
        self,
        company_id: uuid.UUID,
        start_date: date,
        end_date: date,
    ) -> list:
        """Check all payroll periods affected by a leave date range.
        
        Returns list of affected PayrollPeriod objects.
        """
        from app.models.payroll_models import PayrollPeriod
        
        stmt = select(PayrollPeriod).where(
            PayrollPeriod.company_id == company_id,
            PayrollPeriod.start_date <= end_date,
            PayrollPeriod.end_date >= start_date,
        ).order_by(PayrollPeriod.start_date)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def validate_payroll_periods_not_locked(
        self,
        company_id: uuid.UUID,
        start_date: date,
        end_date: date,
        actor_role: str = "employee",
    ) -> None:
        """Validate that all affected payroll periods are editable.
        
        Raises BadRequestException if any period is locked and actor doesn't have retroactive permission.
        """
        from app.attendance.services.validation_service import (
            assert_attendance_period_editable, attendance_period_block_reason,
        )
        from app.models.payroll_models import PayrollPeriod
        
        periods = await self.check_all_affected_payroll_periods(company_id, start_date, end_date)
        
        for period in periods:
            reason = attendance_period_block_reason(period)
            if reason is not None:
                # Check if actor has retroactive permission
                if actor_role.lower() not in ("hr_admin", "manager") or not actor_role:
                    raise BadRequestException(
                        message=f"Cannot modify leave: payroll period {period.period_month}/{period.period_year} is locked ({reason})."
                    )
                # For authorized roles, we still need to check if retroactive is allowed
                await assert_attendance_period_editable(
                    self.session, company_id, period.start_date,
                    action="modify leave for a locked payroll period",
                    allow_retroactive=True, actor_role=actor_role,
                )
