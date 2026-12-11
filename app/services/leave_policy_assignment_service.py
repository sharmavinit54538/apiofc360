"""Leave Policy Assignment Service for dynamic policy resolution."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.core.exceptions import BadRequestException, ConflictException, NotFoundException
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave_policy_assignment import EmployeeLeavePolicyAssignment, LeavePolicyAssignmentRule
from app.models.onboarding import LeavePolicy

logger = logging.getLogger(__name__)


class LeavePolicyAssignmentService:
    """Service for managing and resolving leave policy assignments."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def resolve_applicable_policies(
        self,
        employee_id: uuid.UUID,
        target_date: date | None = None,
        *,
        auto_create: bool = True,
        employee: Employee | None = None,
    ) -> list[Any]:
        """Resolve all applicable leave policy assignments for an employee on a given date.
        
        Returns assignments ordered by priority (most specific first).
        """
        if target_date is None:
            target_date = date.today()

        if employee is None:
            employee = (
                await self.session.execute(
                    select(Employee)
                    .where(Employee.id == employee_id)
                    .execution_options(populate_existing=True)
                )
            ).scalars().first()
        if not employee or not employee.company_id:
            return []

        # Get all active assignment rules for the company (eager-load LeavePolicy to avoid N+1)
        rules_stmt = (
            select(LeavePolicyAssignmentRule)
            .options(joinedload(LeavePolicyAssignmentRule.leave_policy))
            .where(
                LeavePolicyAssignmentRule.company_id == employee.company_id,
                LeavePolicyAssignmentRule.is_active.is_(True),
                or_(LeavePolicyAssignmentRule.effective_from.is_(None), LeavePolicyAssignmentRule.effective_from <= target_date),
                or_(LeavePolicyAssignmentRule.effective_to.is_(None), LeavePolicyAssignmentRule.effective_to >= target_date),
            )
            .order_by(LeavePolicyAssignmentRule.priority.desc())
        )

        rules_result = await self.session.execute(rules_stmt)
        rules = list(rules_result.scalars().all())
        if not rules:
            return []

        # Batch-load all active policy assignments for this employee once (eliminates N+1)
        existing_stmt = (
            select(EmployeeLeavePolicyAssignment)
            .options(joinedload(EmployeeLeavePolicyAssignment.leave_policy))
            .where(
                EmployeeLeavePolicyAssignment.employee_id == employee_id,
                or_(EmployeeLeavePolicyAssignment.effective_from.is_(None), EmployeeLeavePolicyAssignment.effective_from <= target_date),
                or_(EmployeeLeavePolicyAssignment.effective_to.is_(None), EmployeeLeavePolicyAssignment.effective_to >= target_date),
            )
        )
        existing_rows = list((await self.session.execute(existing_stmt)).scalars().all())
        existing_by_key = {
            (row.leave_policy_id, row.assignment_rule_id): row
            for row in existing_rows
        }

        matching_assignments = []
        seen_leave_types: set[str] = set()
        for rule in rules:
            if self._rule_matches_employee(rule, employee):
                leave_policy = rule.leave_policy
                if not leave_policy:
                    continue
                ltype = leave_policy.leave_type or leave_policy.name
                # Only keep the highest-priority assignment per leave type
                if ltype in seen_leave_types:
                    continue
                seen_leave_types.add(ltype)

                existing = existing_by_key.get((rule.leave_policy_id, rule.id))
                if existing:
                    matching_assignments.append(existing)
                elif auto_create:
                    # Create assignment from rule
                    assignment = await self._create_assignment_from_rule(
                        employee, rule, target_date, leave_policy=leave_policy
                    )
                    matching_assignments.append(assignment)
                else:
                    # Read-only projection: never write/flush during GET balance reads
                    allocated_days = await self._calculate_allocated_days(employee, leave_policy, target_date)
                    matching_assignments.append(
                        SimpleNamespace(
                            leave_policy=leave_policy,
                            allocated_days=allocated_days,
                        )
                    )

        return matching_assignments

    def _rule_matches_employee(self, rule: LeavePolicyAssignmentRule, employee: Employee) -> bool:
        """Check if an assignment rule matches an employee."""
        if rule.department and rule.department != employee.department:
            return False
        if rule.designation and rule.designation != employee.designation:
            return False
        if rule.employment_type and rule.employment_type != employee.employment_type:
            return False
        if rule.work_location and rule.work_location != employee.work_location:
            return False
        if rule.branch_id and rule.branch_id != employee.branch_id:
            return False
        return True

    async def _create_assignment_from_rule(
        self,
        employee: Employee,
        rule: LeavePolicyAssignmentRule,
        target_date: date,
        leave_policy: LeavePolicy | None = None,
    ) -> EmployeeLeavePolicyAssignment:
        """Create an employee leave policy assignment from a matching rule."""
        if leave_policy is None:
            leave_policy = await self.session.get(LeavePolicy, rule.leave_policy_id)
        if not leave_policy:
            raise NotFoundException(message=f"Leave policy {rule.leave_policy_id} not found.")

        # Calculate allocated days (may need proration for mid-year joins)
        allocated_days = await self._calculate_allocated_days(employee, leave_policy, target_date)

        assignment = EmployeeLeavePolicyAssignment(
            company_id=employee.company_id,
            employee_id=employee.id,
            leave_policy_id=rule.leave_policy_id,
            assignment_rule_id=rule.id,
            allocated_days=allocated_days,
            assigned_by=None,  # System-assigned
            assignment_reason=f"Auto-assigned via rule: {rule.id}",
            effective_from=max(target_date, rule.effective_from or target_date),
            effective_to=rule.effective_to,
        )
        assignment.leave_policy = leave_policy
        self.session.add(assignment)
        await self.session.flush()

        # Also create/update the EmployeeLeavePolicy ledger
        await self._sync_employee_leave_policy(employee, leave_policy, allocated_days, assignment.effective_from)

        return assignment

    async def _calculate_allocated_days(
        self,
        employee: Employee,
        leave_policy: LeavePolicy,
        target_date: date,
    ) -> Decimal:
        """Calculate allocated days with proration for joining date."""
        annual_days = Decimal(str(leave_policy.days_allowed))
        
        # If employee joined after the leave year start, prorate
        if employee.joining_date and employee.joining_date > target_date.replace(month=1, day=1):
            # Calculate months remaining in leave year
            from dateutil.relativedelta import relativedelta
            leave_year_end = target_date.replace(month=12, day=31)
            months_worked = (leave_year_end.year - employee.joining_date.year) * 12 + (leave_year_end.month - employee.joining_date.month)
            if months_worked < 12:
                proration = Decimal(str(months_worked)) / Decimal("12")
                return (annual_days * proration).quantize(Decimal("0.1"))
        
        return annual_days.quantize(Decimal("0.1"))

    async def _sync_employee_leave_policy(
        self,
        employee: Employee,
        leave_policy: LeavePolicy,
        allocated_days: Decimal,
        effective_from: date,
    ) -> EmployeeLeavePolicy:
        """Sync the EmployeeLeavePolicy ledger with the assignment."""
        # Check for existing policy for this leave type and effective date
        existing_stmt = select(EmployeeLeavePolicy).where(
            EmployeeLeavePolicy.employee_id == employee.id,
            or_(
                EmployeeLeavePolicy.leave_type == leave_policy.leave_type,
                EmployeeLeavePolicy.leave_type == leave_policy.name,
            ),
            EmployeeLeavePolicy.effective_from == effective_from,
        )
        existing_result = await self.session.execute(existing_stmt)
        existing = existing_result.scalars().first()

        if existing:
            existing.total_days = allocated_days
            existing.auto_approve_enabled = leave_policy.auto_approve_enabled
            existing.max_auto_approve_days = Decimal(str(leave_policy.max_auto_approve_days))
            existing.min_advance_notice_days = leave_policy.min_advance_notice_days
            existing.max_team_absent_pct = Decimal(str(leave_policy.max_team_absent_pct))
            existing.check_holiday_roster_clash = leave_policy.check_holiday_roster_clash
            existing.sandwich_rule_enabled = leave_policy.sandwich_rule_enabled
            await self.session.flush()
            return existing
        else:
            new_policy = EmployeeLeavePolicy(
                employee_id=employee.id,
                leave_type=leave_policy.leave_type or leave_policy.name,
                total_days=allocated_days,
                used_days=Decimal("0.0"),
                carry_forward=False,
                auto_approve_enabled=leave_policy.auto_approve_enabled,
                max_auto_approve_days=Decimal(str(leave_policy.max_auto_approve_days)),
                min_advance_notice_days=leave_policy.min_advance_notice_days,
                max_team_absent_pct=Decimal(str(leave_policy.max_team_absent_pct)),
                check_holiday_roster_clash=leave_policy.check_holiday_roster_clash,
                sandwich_rule_enabled=leave_policy.sandwich_rule_enabled,
                effective_from=effective_from,
            )
            self.session.add(new_policy)
            await self.session.flush()
            return new_policy

    async def assign_policy_manually(
        self,
        employee_id: uuid.UUID,
        leave_policy_id: uuid.UUID,
        allocated_days: Decimal | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
        assigned_by: uuid.UUID | None = None,
        reason: str | None = None,
    ) -> EmployeeLeavePolicyAssignment:
        """Manually assign a leave policy to an employee (HR Admin action)."""
        employee = await self.session.get(Employee, employee_id)
        if not employee:
            raise NotFoundException(message="Employee not found.")

        leave_policy = await self.session.get(LeavePolicy, leave_policy_id)
        if not leave_policy:
            raise NotFoundException(message="Leave policy not found.")

        if leave_policy.company_id != employee.company_id:
            raise BadRequestException(message="Leave policy belongs to a different company.")

        if effective_from is None:
            effective_from = date.today()

        if allocated_days is None:
            allocated_days = await self._calculate_allocated_days(employee, leave_policy, effective_from)

        # Check for duplicate assignment
        existing_stmt = select(EmployeeLeavePolicyAssignment).where(
            EmployeeLeavePolicyAssignment.employee_id == employee_id,
            EmployeeLeavePolicyAssignment.leave_policy_id == leave_policy_id,
            EmployeeLeavePolicyAssignment.effective_from == effective_from,
        )
        existing_result = await self.session.execute(existing_stmt)
        if existing_result.scalars().first():
            raise ConflictException(message="Employee already has this leave policy assigned for the effective date.")

        assignment = EmployeeLeavePolicyAssignment(
            company_id=employee.company_id,
            employee_id=employee_id,
            leave_policy_id=leave_policy_id,
            allocated_days=allocated_days,
            assigned_by=assigned_by,
            assignment_reason=reason or "Manual assignment by HR",
            is_manual_override=True,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        self.session.add(assignment)
        await self.session.flush()

        # Sync EmployeeLeavePolicy ledger
        await self._sync_employee_leave_policy(employee, leave_policy, allocated_days, effective_from)

        return assignment

    async def create_assignment_rule(
        self,
        company_id: uuid.UUID,
        leave_policy_id: uuid.UUID,
        department: str | None = None,
        designation: str | None = None,
        employment_type: str | None = None,
        work_location: str | None = None,
        branch_id: uuid.UUID | None = None,
        priority: int = 0,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> LeavePolicyAssignmentRule:
        """Create a new leave policy assignment rule (HR Admin action)."""
        leave_policy = await self.session.get(LeavePolicy, leave_policy_id)
        if not leave_policy or leave_policy.company_id != company_id:
            raise NotFoundException(message="Leave policy not found in this company.")

        rule = LeavePolicyAssignmentRule(
            company_id=company_id,
            leave_policy_id=leave_policy_id,
            department=department,
            designation=designation,
            employment_type=employment_type,
            work_location=work_location,
            branch_id=branch_id,
            priority=priority,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        self.session.add(rule)
        await self.session.flush()
        return rule

    async def get_company_assignment_rules(self, company_id: uuid.UUID) -> list[LeavePolicyAssignmentRule]:
        """Get all assignment rules for a company."""
        stmt = select(LeavePolicyAssignmentRule).where(
            LeavePolicyAssignmentRule.company_id == company_id
        ).order_by(LeavePolicyAssignmentRule.priority.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def update_assignment_rule(
        self,
        rule_id: uuid.UUID,
        company_id: uuid.UUID,
        updates: dict[str, Any],
    ) -> LeavePolicyAssignmentRule:
        """Update an assignment rule."""
        stmt = select(LeavePolicyAssignmentRule).where(
            LeavePolicyAssignmentRule.id == rule_id,
            LeavePolicyAssignmentRule.company_id == company_id,
        )
        result = await self.session.execute(stmt)
        rule = result.scalars().first()
        if not rule:
            raise NotFoundException(message="Assignment rule not found.")

        for key, value in updates.items():
            if hasattr(rule, key):
                setattr(rule, key, value)
        
        await self.session.flush()
        return rule

    async def delete_assignment_rule(self, rule_id: uuid.UUID, company_id: uuid.UUID) -> bool:
        """Delete an assignment rule."""
        stmt = select(LeavePolicyAssignmentRule).where(
            LeavePolicyAssignmentRule.id == rule_id,
            LeavePolicyAssignmentRule.company_id == company_id,
        )
        result = await self.session.execute(stmt)
        rule = result.scalars().first()
        if not rule:
            raise NotFoundException(message="Assignment rule not found.")

        await self.session.delete(rule)
        await self.session.flush()
        return True

    async def get_employee_assignments(
        self,
        employee_id: uuid.UUID,
        target_date: date | None = None,
    ) -> list[EmployeeLeavePolicyAssignment]:
        """Get all policy assignments for an employee."""
        if target_date is None:
            target_date = date.today()

        stmt = select(EmployeeLeavePolicyAssignment).where(
            EmployeeLeavePolicyAssignment.employee_id == employee_id,
            or_(EmployeeLeavePolicyAssignment.effective_from.is_(None), EmployeeLeavePolicyAssignment.effective_from <= target_date),
            or_(EmployeeLeavePolicyAssignment.effective_to.is_(None), EmployeeLeavePolicyAssignment.effective_to >= target_date),
        ).order_by(EmployeeLeavePolicyAssignment.effective_from.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def remove_employee_assignment(
        self,
        assignment_id: uuid.UUID,
        company_id: uuid.UUID,
    ) -> bool:
        """Remove a manual policy assignment from an employee."""
        stmt = select(EmployeeLeavePolicyAssignment).where(
            EmployeeLeavePolicyAssignment.id == assignment_id,
            EmployeeLeavePolicyAssignment.company_id == company_id,
        )
        result = await self.session.execute(stmt)
        assignment = result.scalars().first()
        if not assignment:
            raise NotFoundException(message="Assignment not found.")

        # Don't delete if it was auto-assigned via rule (unless forced)
        if not assignment.is_manual_override and assignment.assignment_rule_id:
            raise BadRequestException(message="Cannot delete auto-assigned policy. Disable the assignment rule instead.")

        await self.session.delete(assignment)
        await self.session.flush()
        return True

    async def auto_assign_policies_for_employee(
        self,
        employee_id: uuid.UUID,
        target_date: date | None = None,
    ) -> list[EmployeeLeavePolicyAssignment]:
        """Automatically assign all applicable policies to an employee.
        
        This should be called during employee onboarding/activation.
        """
        employee = await self.session.get(Employee, employee_id)
        if not employee:
            raise NotFoundException(message="Employee not found.")

        return await self.resolve_applicable_policies(employee_id, target_date)


async def auto_assign_leave_policies_on_activation(session: AsyncSession, employee: Employee) -> list[EmployeeLeavePolicyAssignment]:
    """Convenience function to auto-assign leave policies when employee is activated."""
    service = LeavePolicyAssignmentService(session)
    return await service.auto_assign_policies_for_employee(employee.id, date.today())


__all__ = ["LeavePolicyAssignmentService", "auto_assign_leave_policies_on_activation"]
