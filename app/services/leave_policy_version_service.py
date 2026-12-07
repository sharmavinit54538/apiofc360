"""Leave Policy Version Service for historical auditing."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.onboarding import LeavePolicy
from app.models.leave_policy_assignment import LeavePolicyVersion, EmployeeLeavePolicyHistory
from app.models.employee_leave_policy import EmployeeLeavePolicy


class LeavePolicyVersionService:
    """Service for managing leave policy version history."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create_version_snapshot(
        self,
        leave_policy: LeavePolicy,
        changed_by: uuid.UUID | None = None,
        change_reason: str | None = None,
        effective_from: date | None = None,
        effective_to: date | None = None,
    ) -> LeavePolicyVersion:
        """Create a version snapshot of a leave policy."""
        if effective_from is None:
            effective_from = date.today()

        # Get the latest version number
        version_stmt = select(LeavePolicyVersion).where(
            LeavePolicyVersion.leave_policy_id == leave_policy.id
        ).order_by(LeavePolicyVersion.version_number.desc()).limit(1)
        version_result = await self.session.execute(version_stmt)
        latest_version = version_result.scalars().first()
        next_version = (latest_version.version_number + 1) if latest_version else 1

        version = LeavePolicyVersion(
            company_id=leave_policy.company_id,
            leave_policy_id=leave_policy.id,
            name=leave_policy.name,
            days_allowed=leave_policy.days_allowed,
            description=leave_policy.description,
            leave_type=leave_policy.leave_type,
            status=leave_policy.status,
            auto_approve_enabled=leave_policy.auto_approve_enabled,
            max_auto_approve_days=leave_policy.max_auto_approve_days,
            min_advance_notice_days=leave_policy.min_advance_notice_days,
            max_team_absent_pct=leave_policy.max_team_absent_pct,
            check_holiday_roster_clash=leave_policy.check_holiday_roster_clash,
            sandwich_rule_enabled=leave_policy.sandwich_rule_enabled,
            version_number=next_version,
            changed_by=changed_by,
            change_reason=change_reason,
            effective_from=effective_from,
            effective_to=effective_to,
        )
        self.session.add(version)
        await self.session.flush()
        return version

    async def get_policy_versions(self, leave_policy_id: uuid.UUID) -> list[LeavePolicyVersion]:
        """Get all versions of a leave policy."""
        stmt = select(LeavePolicyVersion).where(
            LeavePolicyVersion.leave_policy_id == leave_policy_id
        ).order_by(LeavePolicyVersion.version_number.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_company_policy_versions(self, company_id: uuid.UUID) -> list[LeavePolicyVersion]:
        """Get all policy versions for a company."""
        stmt = select(LeavePolicyVersion).where(
            LeavePolicyVersion.company_id == company_id
        ).order_by(LeavePolicyVersion.created_at.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


class EmployeeLeavePolicyHistoryService:
    """Service for managing employee leave policy change history."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def record_change(
        self,
        employee_leave_policy: EmployeeLeavePolicy,
        change_type: str,
        changed_by: uuid.UUID | None = None,
        change_reason: str | None = None,
        related_leave_request_id: uuid.UUID | None = None,
    ) -> EmployeeLeavePolicyHistory:
        """Record a change to an employee's leave policy."""
        history = EmployeeLeavePolicyHistory(
            company_id=employee_leave_policy.employee.company_id if employee_leave_policy.employee else None,
            employee_id=employee_leave_policy.employee_id,
            employee_leave_policy_id=employee_leave_policy.id,
            leave_type=employee_leave_policy.leave_type,
            total_days=employee_leave_policy.total_days,
            used_days=employee_leave_policy.used_days,
            carry_forward=employee_leave_policy.carry_forward,
            auto_approve_enabled=employee_leave_policy.auto_approve_enabled,
            max_auto_approve_days=employee_leave_policy.max_auto_approve_days,
            min_advance_notice_days=employee_leave_policy.min_advance_notice_days,
            max_team_absent_pct=employee_leave_policy.max_team_absent_pct,
            check_holiday_roster_clash=employee_leave_policy.check_holiday_roster_clash,
            sandwich_rule_enabled=employee_leave_policy.sandwich_rule_enabled,
            encashable=employee_leave_policy.encashable,
            encashable_days=employee_leave_policy.encashable_days,
            encashment_base=employee_leave_policy.encashment_base,
            encashment_divisor=employee_leave_policy.encashment_divisor,
            effective_from=employee_leave_policy.effective_from,
            effective_to=employee_leave_policy.effective_to,
            changed_by=changed_by,
            change_type=change_type,
            change_reason=change_reason,
            related_leave_request_id=related_leave_request_id,
        )
        self.session.add(history)
        await self.session.flush()
        return history

    async def get_employee_policy_history(self, employee_id: uuid.UUID) -> list[EmployeeLeavePolicyHistory]:
        """Get all policy changes for an employee."""
        stmt = select(EmployeeLeavePolicyHistory).where(
            EmployeeLeavePolicyHistory.employee_id == employee_id
        ).order_by(EmployeeLeavePolicyHistory.created_at.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_company_policy_history(self, company_id: uuid.UUID) -> list[EmployeeLeavePolicyHistory]:
        """Get all employee policy changes for a company."""
        stmt = select(EmployeeLeavePolicyHistory).where(
            EmployeeLeavePolicyHistory.company_id == company_id
        ).order_by(EmployeeLeavePolicyHistory.created_at.desc())
        result = await self.session.execute(stmt)
        return list(result.scalars().all())


__all__ = ["LeavePolicyVersionService", "EmployeeLeavePolicyHistoryService"]
