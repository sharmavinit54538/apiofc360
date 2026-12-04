"""Compensatory Off (Comp-Off) management service."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.attendance import Attendance
from app.models.calendar.holiday import HolidayCalendar
from app.models.company import Company
from app.models.employee import Employee
from app.models.leave import CompOffLedger
from app.models.shift import Shift

logger = logging.getLogger(__name__)


class CompOffService:
    """Service for managing compensatory off credits and usage."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def credit_comp_off(
        self,
        employee_id: uuid.UUID,
        worked_date: date,
        worked_hours: Decimal,
        credit_days: Decimal,
        expiry_date: Optional[date] = None,
        remarks: Optional[str] = None,
        actor_id: Optional[uuid.UUID] = None,
    ) -> CompOffLedger:
        """Credit comp-off for working on a holiday or weekly off."""
        emp = await self.session.get(Employee, employee_id)
        if not emp or not emp.company_id:
            raise NotFoundException(message="Employee not found or not associated with a company.")

        # Verify the worked date was actually a holiday or weekly off
        is_holiday = await self._is_holiday(emp.company_id, emp.id, worked_date)
        is_weekly_off = await self._is_weekly_off(emp.id, worked_date)

        if not is_holiday and not is_weekly_off:
            raise BadRequestException(message="Comp-off can only be credited for work on holidays or weekly offs.")

        # Check if comp-off already credited for this date
        existing_stmt = select(CompOffLedger).where(
            CompOffLedger.employee_id == employee_id,
            CompOffLedger.worked_date == worked_date,
            CompOffLedger.status.in_(["EARNED", "AVAILABLE", "AVAILED", "ENCASHED"]),
        )
        existing_result = await self.session.execute(existing_stmt)
        if existing_result.scalars().first():
            raise BadRequestException(message="Comp-off already credited for this date.")

        # Calculate expiry date if not provided
        if expiry_date is None:
            # Default: 6 months from worked date
            expiry_date = date(worked_date.year + (1 if worked_date.month > 6 else 0), 
                              ((worked_date.month % 12) + 6), worked_date.day)

        comp_off = CompOffLedger(
            company_id=emp.company_id,
            employee_id=employee_id,
            worked_date=worked_date,
            worked_hours=worked_hours,
            credit_days=credit_days,
            expiry_date=expiry_date,
            status="EARNED",
            remarks=remarks,
        )
        self.session.add(comp_off)
        await self.session.flush()

        # Notify employee
        if emp.user_id:
            from app.services import notification_service
            try:
                await notification_service.notify(
                    self.session,
                    company_id=emp.company_id,
                    recipient_ids=[emp.user_id],
                    type="comp_off.credited",
                    category="leave",
                    module="leave",
                    title=f"Comp-Off Credited: {credit_days} day(s)",
                    body=f"You have earned {credit_days} comp-off day(s) for working on {worked_date}.",
                    link="/dashboard/leaves",
                    priority="normal",
                    entity={"type": "comp_off", "id": str(comp_off.id)},
                    actor_id=actor_id or emp.user_id,
                    dedupe_key=f"comp_off:{comp_off.id}:credited",
                )
            except Exception as e:
                logger.warning("Failed to dispatch comp-off credited notification: %s", e)

        await self.session.commit()
        await self.session.refresh(comp_off)
        return comp_off

    async def _is_holiday(self, company_id: uuid.UUID, employee_id: uuid.UUID, check_date: date) -> bool:
        """Check if a date is a holiday for the employee."""
        emp = await self.session.get(Employee, employee_id)
        if not emp:
            return False

        stmt = select(HolidayCalendar).where(
            HolidayCalendar.company_id == company_id,
            HolidayCalendar.holiday_date == check_date,
            HolidayCalendar.is_archived == False,
        )
        result = await self.session.execute(stmt)
        holiday = result.scalars().first()

        if not holiday:
            return False

        # Check if holiday applies to employee's branch/department
        if holiday.branch_id and holiday.branch_id != emp.branch_id:
            return False
        if holiday.department and holiday.department != emp.department:
            return False

        return True

    async def _is_weekly_off(self, employee_id: uuid.UUID, check_date: date) -> bool:
        """Check if a date is a weekly off for the employee based on their shift."""
        emp = await self.session.get(Employee, employee_id)
        if not emp or not emp.shift_id:
            return False

        shift = await self.session.get(Shift, emp.shift_id)
        if not shift:
            return False

        weekday_abbr = check_date.strftime("%a")[:3]
        working_days = shift.working_days or ["Mon", "Tue", "Wed", "Thu", "Fri"]
        return weekday_abbr not in working_days

    async def apply_comp_off(
        self,
        employee_id: uuid.UUID,
        start_date: date,
        end_date: date,
        reason: str,
        actor_id: Optional[uuid.UUID] = None,
    ) -> CompOffLedger:
        """Apply comp-off leave (uses earliest expiring credits first)."""
        emp = await self.session.get(Employee, employee_id)
        if not emp:
            raise NotFoundException(message="Employee not found.")

        # Calculate days requested
        days = (end_date - start_date).days + 1

        # Find available comp-off credits (earliest expiring first)
        stmt = select(CompOffLedger).where(
            CompOffLedger.employee_id == employee_id,
            CompOffLedger.status.in_(["EARNED", "AVAILABLE"]),
            CompOffLedger.expiry_date >= start_date,
        ).order_by(CompOffLedger.expiry_date.asc())
        result = await self.session.execute(stmt)
        credits = list(result.scalars().all())

        total_available = sum(c.credit_days for c in credits)
        if total_available < Decimal(str(days)):
            raise BadRequestException(
                message=f"Insufficient comp-off balance. Available: {total_available} days, requested: {days} days."
            )

        # Use credits (earliest expiring first)
        remaining_days = Decimal(str(days))
        used_credits = []

        for credit in credits:
            if remaining_days <= 0:
                break
            use_amount = min(credit.credit_days, remaining_days)
            credit.credit_days -= use_amount
            credit.status = "AVAILED" if credit.credit_days == 0 else "AVAILABLE"
            credit.availed_at = datetime.utcnow()
            used_credits.append({"credit_id": credit.id, "days_used": use_amount})
            remaining_days -= use_amount

        # Create a ledger entry for the usage
        usage_entry = CompOffLedger(
            company_id=emp.company_id,
            employee_id=employee_id,
            worked_date=start_date,
            worked_hours=Decimal("0"),
            credit_days=Decimal(str(days)) * Decimal("-1"),
            status="AVAILED",
            availed_at=datetime.utcnow(),
            remarks=f"Comp-off used: {reason}",
        )
        self.session.add(usage_entry)

        await self.session.commit()
        await self.session.refresh(usage_entry)
        return usage_entry

    async def cancel_comp_off(
        self,
        comp_off_id: uuid.UUID,
        caller_user_id: uuid.UUID,
        caller_role: str,
    ) -> CompOffLedger:
        """Cancel a comp-off credit or usage."""
        comp_off = await self.session.get(CompOffLedger, comp_off_id)
        if not comp_off:
            raise NotFoundException(message="Comp-off record not found.")

        emp = await self.session.get(Employee, comp_off.employee_id)
        if not emp or emp.user_id != caller_user_id:
            if caller_role not in ("hr_admin", "manager"):
                raise BadRequestException(message="You can only cancel your own comp-off records.")

        if comp_off.status in ("AVAILED", "ENCASHED", "EXPIRED", "LAPSED"):
            raise BadRequestException(message=f"Cannot cancel comp-off with status {comp_off.status}.")

        if comp_off.status in ("EARNED", "AVAILABLE"):
            comp_off.status = "CANCELLED"
            comp_off.remarks = f"Cancelled by user: {comp_off.remarks or ''}"

        await self.session.commit()
        await self.session.refresh(comp_off)
        return comp_off

    async def get_comp_off_balance(self, employee_id: uuid.UUID) -> dict[str, Any]:
        """Get comp-off balance for an employee."""
        stmt = select(CompOffLedger).where(
            CompOffLedger.employee_id == employee_id,
            CompOffLedger.status.in_(["EARNED", "AVAILABLE", "AVAILED", "ENCASHED", "EXPIRED", "LAPSED"]),
        ).order_by(CompOffLedger.worked_date.desc())
        result = await self.session.execute(stmt)
        entries = list(result.scalars().all())

        available = Decimal("0")
        earned = Decimal("0")
        availed = Decimal("0")
        encashed = Decimal("0")
        expired = Decimal("0")

        for entry in entries:
            if entry.status in ("EARNED", "AVAILABLE"):
                available += entry.credit_days
                earned += entry.credit_days
            elif entry.status == "AVAILED":
                availed += abs(entry.credit_days)
            elif entry.status == "ENCASHED":
                encashed += entry.credit_days
            elif entry.status in ("EXPIRED", "LAPSED"):
                expired += entry.credit_days

        return {
            "available_days": float(available),
            "total_earned": float(earned),
            "total_availed": float(availed),
            "total_encashed": float(encashed),
            "total_expired": float(expired),
            "entries": [
                {
                    "id": str(e.id),
                    "worked_date": e.worked_date.isoformat(),
                    "credit_days": float(e.credit_days),
                    "status": e.status,
                    "expiry_date": e.expiry_date.isoformat() if e.expiry_date else None,
                    "remarks": e.remarks,
                }
                for e in entries
            ],
        }

    async def expire_old_comp_offs(self) -> dict[str, Any]:
        """Expire comp-offs that have passed their expiry date.
        
        Should be run as a daily Celery beat task.
        """
        today = date.today()
        stmt = select(CompOffLedger).where(
            CompOffLedger.status.in_(["EARNED", "AVAILABLE"]),
            CompOffLedger.expiry_date < today,
        )
        result = await self.session.execute(stmt)
        entries = list(result.scalars().all())

        expired_count = 0
        for entry in entries:
            entry.status = "EXPIRED"
            expired_count += 1

        await self.session.commit()
        return {"expired_count": expired_count, "timestamp": datetime.utcnow().isoformat()}
