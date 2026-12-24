"""Service layer and calculation engine for Enterprise Overtime Management System."""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional
import uuid

from fastapi import HTTPException
from sqlalchemy import select, update, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.overtime_setting import (
    PayrollOvertimeSetting,
    OvertimeRule,
    PayrollOvertimeHistory,
    PayrollOvertimeAuditLog,
)


def _require_company_id(company_id: Optional[uuid.UUID]) -> uuid.UUID:
    """Enforce mandatory non-null UUID company tenant scope."""
    if company_id is None:
        raise HTTPException(status_code=403, detail="Company tenant scope is required.")
    if isinstance(company_id, uuid.UUID):
        return company_id
    try:
        return uuid.UUID(str(company_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=403, detail="Invalid company tenant scope.") from exc


class OvertimeSettingService:
    @staticmethod
    async def get_settings(
        db: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollOvertimeSetting:
        """Fetch or initialize company overtime policy settings."""
        tenant_id = _require_company_id(company_id)
        stmt = (
            select(PayrollOvertimeSetting)
            .where(PayrollOvertimeSetting.company_id == tenant_id)
            .order_by(PayrollOvertimeSetting.created_at.asc())
        )
        res = await db.execute(stmt)
        setting = res.scalars().first()

        if not setting:
            setting = PayrollOvertimeSetting(
                company_id=tenant_id,
                overtime_enabled=True,
                overtime_code="OT_POLICY_STD",
                calc_method="HOURLY_MULTIPLIER",
                standard_multiplier=Decimal("1.50"),
                weekend_multiplier=Decimal("1.50"),
                holiday_multiplier=Decimal("2.00"),
                night_shift_multiplier=Decimal("1.25"),
                emergency_multiplier=Decimal("2.50"),
                min_hours_per_day=Decimal("1.00"),
                max_hours_per_day=Decimal("4.00"),
                max_hours_per_week=Decimal("16.00"),
                max_hours_per_month=Decimal("50.00"),
                auto_approval_enabled=False,
                auto_approval_threshold_hours=Decimal("2.00"),
                require_manager_approval=True,
                comp_off_enabled=True,
                comp_off_expiry_days=90
            )
            db.add(setting)
            try:
                await db.commit()
                await db.refresh(setting)
            except IntegrityError:
                await db.rollback()
                setting = (await db.execute(stmt)).scalars().first()

        return setting

    @staticmethod
    async def update_settings(
        db: AsyncSession,
        payload: Dict[str, Any],
        company_id: Optional[uuid.UUID] = None,
        actor_email: Optional[str] = None,
        ip_address: Optional[str] = None,
        browser: Optional[str] = None
    ) -> PayrollOvertimeSetting:
        """Update overtime settings with audit log."""
        tenant_id = _require_company_id(company_id)
        setting = await OvertimeSettingService.get_settings(db, company_id=tenant_id)

        for key, val in payload.items():
            if hasattr(setting, key) and val is not None and key not in ("id", "company_id", "created_at"):
                if key.endswith("_multiplier") or key.endswith("_hours") or key.startswith("max_") or key.startswith("min_"):
                    setattr(setting, key, Decimal(str(val)))
                else:
                    setattr(setting, key, val)

        setting.updated_at = datetime.utcnow()
        db.add(setting)

        audit_entry = PayrollOvertimeAuditLog(
            setting_id=setting.id,
            action="UPDATED",
            actor=actor_email or "System Admin",
            previous_value="Previous policy",
            updated_value="Updated policy",
            ip_address=ip_address or "127.0.0.1",
            browser=browser or "Dashboard Web",
            reason="Updated overtime calculation rules & policy multipliers"
        )
        db.add(audit_entry)

        await db.commit()
        await db.refresh(setting)
        return setting

    @staticmethod
    async def resolve_company_schedule_basis(
        db: AsyncSession,
        company_id: uuid.UUID,
        *,
        employee_id: Optional[uuid.UUID] = None,
        period_month: Optional[int] = None,
        period_year: Optional[int] = None,
    ) -> tuple[int, Decimal, str]:
        """Resolve monthly working days and daily scheduled shift hours from roster policy & shifts."""
        from app.attendance.services.roster_compliance_service import get_effective_roster_policy
        from app.attendance.services.shift_service import ShiftService
        from app.attendance.utils.timezone import company_today, get_company_tz
        from app.models.employee import Employee
        from app.models.shift import Shift

        tz = await get_company_tz(db, company_id)
        ref_today = company_today(tz)
        yr = period_year or ref_today.year
        mo = period_month or ref_today.month
        _, days_in_month = monthrange(yr, mo)
        start_d = date(yr, mo, 1)
        end_d = date(yr, mo, days_in_month)

        if employee_id is not None:
            emp = (
                await db.execute(
                    select(Employee).where(
                        Employee.id == employee_id,
                        Employee.company_id == company_id,
                        Employee.is_deleted == False,  # noqa: E712
                    )
                )
            ).scalar_one_or_none()
            if emp is not None:
                resolved = await ShiftService(db).resolve_for_employees_range(
                    company_id=company_id,
                    employees=[emp],
                    start_date=start_d,
                    end_date=end_d,
                    tz_override=tz,
                )
                days = resolved.get(emp.id, [])
                work_days = [d for d in days if not d.is_off and not d.is_holiday and not d.is_unassigned]
                if work_days:
                    total_hrs = sum(Decimal(str(d.scheduled_net_hours or 0)) for d in work_days)
                    avg_hrs = (total_hrs / Decimal(len(work_days))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    if avg_hrs > Decimal("0"):
                        return len(work_days), avg_hrs, "employee_roster"

        policy = await get_effective_roster_policy(db, company_id)
        weekly_off_set = set(policy.default_weekly_off_days or [])
        policy_work_days = sum(
            1
            for day_num in range(1, days_in_month + 1)
            if date(yr, mo, day_num).weekday() not in weekly_off_set
        )
        shift_stmt = (
            select(Shift)
            .where(
                Shift.company_id == company_id,
                Shift.is_active == True,  # noqa: E712
            )
            .order_by(Shift.is_default.desc(), Shift.created_at.asc())
            .limit(1)
        )
        default_shift = (await db.execute(shift_stmt)).scalar_one_or_none()
        if default_shift is not None and default_shift.duration_minutes:
            net_mins = max(0, int(default_shift.duration_minutes) - int(default_shift.break_duration_minutes or 0))
            if net_mins > 0:
                shift_hours = (Decimal(net_mins) / Decimal("60")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                return max(1, policy_work_days), shift_hours, "company_default_shift_and_policy"

        policy_hours = Decimal(str(policy.max_daily_hours or Decimal("8.00"))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return max(1, policy_work_days), policy_hours, "roster_policy"

    @staticmethod
    async def calculate_overtime_pay(
        db: AsyncSession,
        basic_salary: Optional[float],
        overtime_hours: float,
        company_id: Optional[uuid.UUID] = None,
        ot_type: str = "STANDARD",
        working_days: Optional[int] = None,
        hours_per_day: Optional[float | int | Decimal] = None,
        employee_id: Optional[uuid.UUID] = None,
        period_month: Optional[int] = None,
        period_year: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Calculate overtime payout using Decimal math and effective roster/shift working hours."""
        tenant_id = _require_company_id(company_id)
        setting = await OvertimeSettingService.get_settings(db, company_id=tenant_id)

        salary_dec: Optional[Decimal] = Decimal(str(basic_salary)) if basic_salary is not None else None
        if salary_dec is None and employee_id is not None:
            from app.models.payroll import SalaryStructure
            from app.models.payroll_models import Compensation

            sal_stmt = (
                select(SalaryStructure.basic_monthly)
                .where(
                    SalaryStructure.company_id == tenant_id,
                    SalaryStructure.employee_id == employee_id,
                    SalaryStructure.is_active == True,  # noqa: E712
                )
                .order_by(SalaryStructure.effective_from.desc())
                .limit(1)
            )
            basic_val = (await db.execute(sal_stmt)).scalar_one_or_none()
            if basic_val is not None:
                salary_dec = Decimal(str(basic_val))

            if salary_dec is None:
                comp_stmt = (
                    select(Compensation.basic_monthly_paise, Compensation.ctc_annual_paise)
                    .where(
                        Compensation.company_id == tenant_id,
                        Compensation.employee_id == employee_id,
                        Compensation.status == "ACTIVE",
                    )
                    .order_by(Compensation.effective_date.desc())
                    .limit(1)
                )
                comp_row = (await db.execute(comp_stmt)).first()
                if comp_row is not None:
                    basic_paise, ctc_paise = comp_row[0], comp_row[1]
                    if basic_paise and int(basic_paise) > 0:
                        salary_dec = Decimal(int(basic_paise)) / Decimal("100")
                    elif ctc_paise and int(ctc_paise) > 0:
                        salary_dec = (Decimal(int(ctc_paise)) / Decimal("1200")).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )

        if salary_dec is None:
            raise ValueError("basic_salary or an active employee salary structure is required to calculate overtime pay.")

        basis_source = "explicit_input"
        if working_days is None or hours_per_day is None:
            try:
                resolved_days, resolved_hours, basis_source = await OvertimeSettingService.resolve_company_schedule_basis(
                    db,
                    tenant_id,
                    employee_id=employee_id,
                    period_month=period_month,
                    period_year=period_year,
                )
            except Exception as exc:
                logger.warning("resolve_company_schedule_basis fallback used: %s", exc)
                resolved_days, resolved_hours, basis_source = 26, Decimal("8.00"), "default_basis"
            eff_days = int(working_days) if working_days is not None else resolved_days
            eff_hours = Decimal(str(hours_per_day)) if hours_per_day is not None else resolved_hours
        else:
            eff_days = int(working_days)
            eff_hours = Decimal(str(hours_per_day))

        if eff_days <= 0 or eff_hours <= Decimal("0"):
            raise ValueError("Working days and hours per day must be positive.")

        ot_hours_dec = Decimal(str(overtime_hours))
        hourly_rate_dec = salary_dec / (Decimal(eff_days) * eff_hours)

        multiplier_dec = Decimal(str(setting.standard_multiplier))
        ot_norm = (ot_type or "STANDARD").upper()
        if ot_norm == "WEEKEND":
            multiplier_dec = Decimal(str(setting.weekend_multiplier))
        elif ot_norm == "HOLIDAY":
            multiplier_dec = Decimal(str(setting.holiday_multiplier))
        elif ot_norm in ("NIGHT_SHIFT", "NIGHT"):
            multiplier_dec = Decimal(str(setting.night_shift_multiplier))
        elif ot_norm == "EMERGENCY":
            multiplier_dec = Decimal(str(setting.emergency_multiplier))

        overtime_pay_dec = (hourly_rate_dec * ot_hours_dec * multiplier_dec).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        hourly_rate_rounded = hourly_rate_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        return {
            "basic_salary": float(salary_dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "overtime_hours": float(ot_hours_dec),
            "ot_type": ot_norm,
            "working_days": eff_days,
            "hours_per_day": float(eff_hours),
            "basis_source": basis_source,
            "hourly_rate": float(hourly_rate_rounded),
            "hourly_rate_decimal": str(hourly_rate_rounded),
            "multiplier": float(multiplier_dec),
            "total_overtime_pay": float(overtime_pay_dec),
            "total_overtime_pay_decimal": str(overtime_pay_dec),
            "formula": f"({salary_dec} / ({eff_days} * {eff_hours})) * {ot_hours_dec} hrs * {multiplier_dec}x",
        }

    @staticmethod
    async def get_audit_logs(
        db: AsyncSession,
        company_id: Optional[uuid.UUID] = None,
    ) -> List[Dict[str, Any]]:
        """Retrieve audit log entries for overtime policy changes."""
        tenant_id = _require_company_id(company_id)
        stmt = (
            select(PayrollOvertimeAuditLog)
            .join(PayrollOvertimeSetting, PayrollOvertimeAuditLog.setting_id == PayrollOvertimeSetting.id)
            .where(PayrollOvertimeSetting.company_id == tenant_id)
            .order_by(PayrollOvertimeAuditLog.created_at.desc())
            .limit(100)
        )
        res = await db.execute(stmt)
        logs = res.scalars().all()
        return [
            {
                "id": str(l.id),
                "setting_id": str(l.setting_id) if l.setting_id else None,
                "action": l.action,
                "actor": l.actor or "System Admin",
                "previous_value": l.previous_value or "None",
                "updated_value": l.updated_value or "Updated",
                "ip_address": l.ip_address or "127.0.0.1",
                "browser": l.browser or "Dashboard Web",
                "reason": l.reason or "Overtime policy action",
                "timestamp": l.created_at.isoformat() if l.created_at else ""
            }
            for l in logs
        ]
