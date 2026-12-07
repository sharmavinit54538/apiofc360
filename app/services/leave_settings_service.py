"""Leave settings validation and enforcement service."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, NotFoundException, ConflictException
from app.services.payroll.legacy_balance_guard import assert_leave_unowned
from app.services.scheduled_job_guard import claim_cycle
from app.models.company import Company
from app.models.settings_models import LeaveSettings

logger = logging.getLogger(__name__)


class LeaveSettingsService:
    """Service for managing and enforcing leave settings."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_settings(self, company_id: uuid.UUID) -> LeaveSettings:
        """Get or create leave settings for a company."""
        stmt = select(LeaveSettings).where(LeaveSettings.company_id == company_id)
        result = await self.session.execute(stmt)
        settings = result.scalars().first()

        if not settings:
            # Create default settings
            settings = LeaveSettings(company_id=company_id)
            self.session.add(settings)
            await self.session.flush()

        return settings

    async def update_settings(
        self,
        company_id: uuid.UUID,
        update_data: dict[str, Any],
        actor_id: Optional[uuid.UUID] = None,
    ) -> LeaveSettings:
        """Update leave settings with validation."""
        settings = await self.get_settings(company_id)

        # Validate fields
        self._validate_settings(update_data)

        # Apply updates
        for key, value in update_data.items():
            if hasattr(settings, key):
                setattr(settings, key, value)

        settings.updated_by = actor_id
        settings.updated_at = datetime.utcnow()

        await self.session.commit()
        await self.session.refresh(settings)
        return settings

    def _validate_settings(self, data: dict[str, Any]) -> None:
        """Validate leave settings values."""
        if "leave_year_start_month" in data:
            month = data["leave_year_start_month"]
            if not isinstance(month, int) or month < 1 or month > 12:
                raise BadRequestException(message="leave_year_start_month must be between 1 and 12")

        if "carry_forward_limit" in data:
            limit = data["carry_forward_limit"]
            if not isinstance(limit, int) or limit < 0:
                raise BadRequestException(message="carry_forward_limit must be a non-negative integer")

        if "max_consecutive_leave_days" in data:
            days = data["max_consecutive_leave_days"]
            if not isinstance(days, int) or days < 1 or days > 365:
                raise BadRequestException(message="max_consecutive_leave_days must be between 1 and 365")

        if "allow_negative_balance" in data:
            if not isinstance(data["allow_negative_balance"], bool):
                raise BadRequestException(message="allow_negative_balance must be a boolean")

        if "require_manager_approval" in data:
            if not isinstance(data["require_manager_approval"], bool):
                raise BadRequestException(message="require_manager_approval must be a boolean")

        if "allow_half_day_leave" in data:
            if not isinstance(data["allow_half_day_leave"], bool):
                raise BadRequestException(message="allow_half_day_leave must be a boolean")

        if "carry_forward_enabled" in data:
            if not isinstance(data["carry_forward_enabled"], bool):
                raise BadRequestException(message="carry_forward_enabled must be a boolean")

        if "leave_encashment_enabled" in data:
            if not isinstance(data["leave_encashment_enabled"], bool):
                raise BadRequestException(message="leave_encashment_enabled must be a boolean")

    async def enforce_settings(
        self,
        company_id: uuid.UUID,
        employee_id: uuid.UUID,
        leave_type: str,
        requested_days: Decimal,
        start_date: date,
        end_date: date,
    ) -> tuple[bool, Optional[str]]:
        """Enforce leave settings for a leave request.
        
        Returns:
            (is_allowed, error_message)
        """
        settings = await self.get_settings(company_id)

        # Check half-day leave allowance
        if requested_days % 1 != 0 and not settings.allow_half_day_leave:
            return False, "Half-day leave is not allowed by company policy."

        # Check maximum consecutive leave days
        consecutive_days = (end_date - start_date).days + 1
        if consecutive_days > settings.max_consecutive_leave_days:
            return False, f"Leave exceeds maximum consecutive days allowed ({settings.max_consecutive_leave_days})."

        # Check negative balance allowance (would be checked in balance service)
        # This is a placeholder for integration with balance checking

        return True, None


async def _locked_job_balance(session, stmt, company_id):
    rows = (await session.scalars(stmt.with_for_update().execution_options(populate_existing=True))).all()
    if len(rows) > 1 or any(row.company_id != company_id for row in rows):
        raise ConflictException(message="Ambiguous or unscoped leave ledger; reconcile before scheduled mutation.", code="LEAVE_JOB_SCOPE")
    return rows[0] if rows else None


async def run_monthly_leave_accrual(session: AsyncSession, *, company_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Run monthly leave accrual for all active employees.
    
    This should be called by a Celery beat task on the 1st of each month.
    """
    from app.models.employee import Employee
    from app.models.employee_leave_policy import EmployeeLeavePolicy
    from app.models.leave_balance import LeaveBalance

    today = date.today()
    results = {
        "processed": 0,
        "skipped": 0,
        "accrued": 0,
        "errors": [],
        "timestamp": datetime.utcnow().isoformat(),
    }

    # Get all active employees
    stmt = select(Employee).where(
        Employee.is_deleted == False,
        Employee.status == "ACTIVE",
    )
    if company_id is not None:
        stmt = stmt.where(Employee.company_id == company_id)
    result = await session.execute(stmt.order_by(Employee.id))
    employees = [(emp.id, emp.company_id) for emp in result.scalars().all()]

    for employee_id, employee_company_id in employees:
        try:
            changed = 0
            async with session.begin_nested():
                if not employee_company_id:
                    continue
                if not await claim_cycle(session, "leave_monthly_accrual", f"{employee_company_id}:{employee_id}", today.strftime("%Y-%m")):
                    results["skipped"] += 1
                    continue
                await assert_leave_unowned(session, employee_company_id, employee_id)

                # Get leave policies for this employee
                policies_stmt = select(EmployeeLeavePolicy).where(
                    EmployeeLeavePolicy.employee_id == employee_id,
                )
                policies_result = await session.execute(policies_stmt)
                policies = list(policies_result.scalars().all())
                policies = [p for p in policies if
                            (p.effective_from is None or p.effective_from <= today) and
                            (p.effective_to is None or p.effective_to >= today)]
                if len({p.leave_type for p in policies}) != len(policies):
                    raise ConflictException(message="Overlapping active leave policies; reconcile before scheduled mutation.", code="LEAVE_JOB_POLICY_AMBIGUOUS")

                for policy in policies:
                    # Check if policy is effective for current month
                    if policy.effective_from and policy.effective_from > today:
                        continue
                    if policy.effective_to and policy.effective_to < today:
                        continue

                    # Calculate monthly accrual based on annual entitlement
                    if policy.total_days > 0:
                        monthly_accrual = policy.total_days / Decimal("12")

                        # Get or create balance ledger for current year
                        balance_stmt = select(LeaveBalance).where(
                            LeaveBalance.employee_id == employee_id,
                            LeaveBalance.leave_type == policy.leave_type,
                            LeaveBalance.year == today.year,
                        )
                        balance = await _locked_job_balance(session, balance_stmt, employee_company_id)

                        if not balance:
                            balance = LeaveBalance(
                                employee_id=employee_id,
                                company_id=employee_company_id,
                                leave_type=policy.leave_type,
                                year=today.year,
                                allocated_days=Decimal("0"),
                                used_days=Decimal("0"),
                                carried_forward_days=Decimal("0"),
                            )
                            session.add(balance)
                            await session.flush()

                        # Add accrual to allocated days
                        balance.allocated_days += monthly_accrual
                        if balance.balance_days is not None:
                            balance.balance_days += monthly_accrual
                        changed += 1

                await session.flush()
            results["accrued"] += changed
            results["processed"] += 1

        except Exception as e:
            logger.error(f"Error accruing leave for employee {employee_id}: {e}")
            results["errors"].append({"employee_id": str(employee_id), "error": str(e)})

    await session.commit()
    return results


async def run_annual_carry_forward(session: AsyncSession, *, company_id: uuid.UUID | None = None) -> dict[str, Any]:
    """Run annual leave carry-forward for all employees.
    
    This should be called by a Celery beat task at the start of each leave year.
    """
    from app.models.employee import Employee
    from app.models.employee_leave_policy import EmployeeLeavePolicy
    from app.models.leave_balance import LeaveBalance
    from app.models.settings_models import LeaveSettings

    today = date.today()
    results = {
        "processed": 0,
        "skipped": 0,
        "carried_forward": 0,
        "expired": 0,
        "errors": [],
        "timestamp": datetime.utcnow().isoformat(),
    }

    # Get all active employees
    stmt = select(Employee).where(
        Employee.is_deleted == False,
        Employee.status == "ACTIVE",
    )
    if company_id is not None:
        stmt = stmt.where(Employee.company_id == company_id)
    result = await session.execute(stmt.order_by(Employee.id))
    employees = [(emp.id, emp.company_id) for emp in result.scalars().all()]

    for employee_id, employee_company_id in employees:
        try:
            changed = 0
            async with session.begin_nested():
                if not employee_company_id:
                    continue
                if not await claim_cycle(session, "leave_annual_carry_forward", f"{employee_company_id}:{employee_id}", str(today.year)):
                    results["skipped"] += 1
                    continue
                await assert_leave_unowned(session, employee_company_id, employee_id)

                # Get company leave settings
                settings_stmt = select(LeaveSettings).where(LeaveSettings.company_id == employee_company_id)
                settings_result = await session.execute(settings_stmt)
                settings = settings_result.scalars().first()

                if not settings or not settings.carry_forward_enabled:
                    continue

                # Get leave policies for this employee
                policies_stmt = select(EmployeeLeavePolicy).where(
                    EmployeeLeavePolicy.employee_id == employee_id,
                )
                policies_result = await session.execute(policies_stmt)
                policies = list(policies_result.scalars().all())
                policies = [p for p in policies if
                            (p.effective_from is None or p.effective_from <= today) and
                            (p.effective_to is None or p.effective_to >= today)]
                if len({p.leave_type for p in policies}) != len(policies):
                    raise ConflictException(message="Overlapping active leave policies; reconcile before scheduled mutation.", code="LEAVE_JOB_POLICY_AMBIGUOUS")

                for policy in policies:
                    # Get previous year's balance
                    prev_year = today.year - 1
                    balance_stmt = select(LeaveBalance).where(
                        LeaveBalance.employee_id == employee_id,
                        LeaveBalance.leave_type == policy.leave_type,
                        LeaveBalance.year == prev_year,
                    )
                    balance = await _locked_job_balance(session, balance_stmt, employee_company_id)

                    if not balance:
                        continue

                    # Calculate remaining balance from previous year
                    remaining = balance.balance_days or Decimal("0")
                    if remaining <= 0:
                        continue

                    # Apply carry-forward limit
                    carry_forward_amount = min(remaining, Decimal(str(settings.carry_forward_limit)))

                    # Create/update current year's balance with carry-forward
                    current_balance_stmt = select(LeaveBalance).where(
                        LeaveBalance.employee_id == employee_id,
                        LeaveBalance.leave_type == policy.leave_type,
                        LeaveBalance.year == today.year,
                    )
                    current_balance = await _locked_job_balance(session, current_balance_stmt, employee_company_id)

                    if not current_balance:
                        current_balance = LeaveBalance(
                            employee_id=employee_id,
                            company_id=employee_company_id,
                            leave_type=policy.leave_type,
                            year=today.year,
                            allocated_days=Decimal("0"),
                            used_days=Decimal("0"),
                            carried_forward_days=Decimal("0"),
                        )
                        session.add(current_balance)
                        await session.flush()

                    current_balance.carried_forward_days += carry_forward_amount
                    current_balance.balance_days = (current_balance.balance_days or Decimal("0")) + carry_forward_amount
                    changed += 1

                    # Mark previous year's balance as carried forward
                    balance.carried_forward_days = carry_forward_amount

                await session.flush()
            results["carried_forward"] += changed
            results["processed"] += 1

        except Exception as e:
            logger.error(f"Error carrying forward leave for employee {employee_id}: {e}")
            results["errors"].append({"employee_id": str(employee_id), "error": str(e)})

    await session.commit()
    return results


async def run_leave_encashment(session: AsyncSession) -> dict[str, Any]:
    """Do not debit leave in a scheduler without an approved financial posting.

    The previous implementation silently reduced balances without creating an
    earning, source reservation or payment record. Use the reconciled payroll
    or FnF workflow instead. Scheduled encashment is intentionally disabled
    until that integration is implemented.
    """
    return {
        "processed": 0, "encashed": 0,
        "errors": [{"code": "LEAVE_ENCASHMENT_POSTING_REQUIRED",
                    "error": "Scheduled encashment requires an approved payroll posting; no balances changed."}],
        "timestamp": datetime.utcnow().isoformat(),
    }
