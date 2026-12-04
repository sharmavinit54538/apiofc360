"""Full & Final Settlement (FNF) and Gratuity calculation service."""
from __future__ import annotations

import calendar
import logging
import uuid
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.exit import AssetReturn, EmployeeExit, FnfSettlement
from app.models.payroll import (
    AdvanceLoan,
    BonusAward,
    EmployeeInvestmentDeclaration,
    Payslip,
    PayrollAttendanceInput,
    PayrollRun,
    ReimbursementClaim,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import (
    ArrearLedger,
    Compensation,
    PayrollPeriod,
    PayrollRunEmployee,
    VariableInput,
)
from app.services.payroll.attendance_integration_service import _table_available
from app.services.payroll.compensation_service import CompensationService
from app.services.payroll.money import as_decimal, paise_to_rupees, round_paise, rupees_to_paise
from app.services.payroll.statutory_service import StatutoryService

logger = logging.getLogger(__name__)


class FnfCalculationService:
    """Calculates statutory gratuity, leave encashment, pending salary, and recoveries for employee exit."""

    #: `Employee.employment_type` values that qualify for pro-rata gratuity
    #: without the 5-year minimum tenure (fixed-term contract employees).
    FIXED_TERM_EMPLOYMENT_TYPES = frozenset({"FIXED_TERM", "FIXED_TERM_CONTRACT", "CONTRACT"})

    def __init__(self, db: AsyncSession):
        self.db = db

    @classmethod
    def is_fixed_term(cls, employment_type: Optional[str]) -> bool:
        """Whether the employee is engaged on a fixed-term contract."""
        if not employment_type:
            return False
        return str(employment_type).strip().upper() in cls.FIXED_TERM_EMPLOYMENT_TYPES

    @classmethod
    def enforce_settlement_maker_checker(
        cls,
        session: AsyncSession,
        *,
        settlement,
        approver_id,
        actor_role: Optional[str] = None,
        action: str = "APPROVE",
    ):
        """Strict maker-checker guard for Full & Final settlements.

        Delegates to the shared payroll permission helper so a
        ``FullAndFinalSettlement`` can never be approved by the user who created or
        processed it.  Raises ``ForbiddenException`` (HTTP 403) with error code
        ``MAKER_CHECKER_VIOLATION`` and writes an immutable ``PayrollAuditService``
        record when the tenant's
        ``StatutoryComplianceConfig.payroll_maker_checker_enforced`` is ``True``.
        """
        from app.api.payroll.permissions import enforce_maker_checker

        maker_ids = []
        for attr in ("created_by", "processed_by"):
            value = getattr(settlement, attr, None)
            if value is None:
                continue
            try:
                parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
            except (ValueError, AttributeError, TypeError):
                continue
            if parsed not in maker_ids:
                maker_ids.append(parsed)

        return enforce_maker_checker(
            session,
            entity_type="FullAndFinalSettlement",
            entity_id=settlement.id,
            company_id=settlement.company_id,
            maker_ids=maker_ids,
            approver_id=approver_id,
            actor_role=actor_role,
            action=action,
            before_status=getattr(settlement, "status", None),
        )

    @staticmethod
    def _calculate_completed_years(joining_date: date, last_working_date: date) -> tuple[int, bool]:
        """Calculate completed years of service using calendar anniversaries.
        
        Returns:
            (completed_years, rounded_up) where rounded_up indicates if the final
            partial year exceeded 6 months and was rounded up (for calculation purposes only).
        """
        if last_working_date <= joining_date:
            return 0, False
        
        # Helper to get anniversary date for a given year, handling Feb 29
        def get_anniversary(year: int) -> date:
            try:
                return date(year, joining_date.month, joining_date.day)
            except ValueError:
                # Feb 29 in non-leap year -> Feb 28
                return date(year, 2, 28)
        
        # Count completed anniversaries (anniversaries that have passed)
        completed_years = 0
        current_year = joining_date.year + 1
        while True:
            anniversary = get_anniversary(current_year)
            if anniversary <= last_working_date:
                completed_years += 1
                current_year += 1
            else:
                break
        
        # Find the last completed anniversary
        if completed_years > 0:
            last_anniversary = get_anniversary(joining_date.year + completed_years)
        else:
            # No completed anniversaries yet
            last_anniversary = joining_date
        
        # Check if partial year exceeds 6 months (182.5 days)
        days_past_anniversary = (last_working_date - last_anniversary).days
        rounded_up = days_past_anniversary > 182
        
        return completed_years, rounded_up

    @staticmethod
    def compute_gratuity(
        basic_monthly: Decimal,
        joining_date: Optional[date],
        last_working_date: Optional[date],
        min_years_required: int = 5,
        employment_type: Optional[str] = None,
        fixed_term_pro_rata: bool = True,
        da_monthly: Decimal = Decimal("0.00"),
        gratuity_ceiling: Decimal = Decimal("2000000.00"),
    ) -> Decimal:
        """Compute Gratuity per Payment of Gratuity Act 1972:
        Gratuity = (last_drawn_basic / 26) * 15 * completed_years_of_service.
        
        Eligible if employee has completed 5+ years (60+ months) of continuous service.
        If service in final year exceeds 6 months, it is rounded up to next full year.
        
        Uses calendar-based anniversary calculation for accurate service duration.
        """
        if not joining_date or not last_working_date or last_working_date <= joining_date:
            return Decimal("0.00")
        basic_da_monthly = Decimal(str(basic_monthly)) + Decimal(str(da_monthly or 0))
        ceiling = Decimal(str(gratuity_ceiling)) if gratuity_ceiling is not None else None

        # Fixed-term employees: under the Payment of Gratuity (Amendment) Act,
        # 2018 (carried forward by the Code on Wages, 2019) a fixed-term employee
        # earns gratuity on a pro-rata basis for the period actually served, with
        # NO five-year minimum tenure requirement.
        if FnfCalculationService.is_fixed_term(employment_type) and fixed_term_pro_rata:
            # For fixed-term, use precise calendar-based pro-rata calculation
            total_days = (last_working_date - joining_date).days
            if total_days <= 0 or basic_da_monthly <= 0:
                return Decimal("0.00")
            # Calculate exact years including fractional part using calendar
            years_exact = Decimal(str(total_days)) / Decimal("365.25")  # Approximation for pro-rata
            pro_rata = (
                (Decimal("15.0") / Decimal("26.0"))
                * basic_da_monthly
                * years_exact
            )
            if ceiling is not None:
                pro_rata = min(pro_rata, ceiling)
            return pro_rata.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        # Regular employees: calendar-based completed years
        completed_years, rounded_up = FnfCalculationService._calculate_completed_years(joining_date, last_working_date)
        
        if completed_years < min_years_required:
            return Decimal("0.00")

        # Apply rounding up for calculation purposes only (after eligibility is confirmed)
        calculation_years = completed_years + (1 if rounded_up else 0)
        
        gratuity = (Decimal("15.0") / Decimal("26.0")) * basic_da_monthly * Decimal(str(calculation_years))
        if ceiling is not None:
            gratuity = min(gratuity, ceiling)
        return gratuity.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def compute_leave_encashment(
        unused_leave_days: Decimal,
        basic_monthly: Decimal,
        basis: str = "BASIC",
        gross_monthly: Decimal | None = None,
        divisor: int = 30,
    ) -> Decimal:
        """Encash using selectable Basic/Gross and a 26/30-day divisor."""
        normalized_basis = str(basis or "BASIC").upper()
        if normalized_basis not in {"BASIC", "GROSS"}:
            raise ValueError("Leave encashment basis must be BASIC or GROSS.")
        if divisor not in {26, 30}:
            raise ValueError("Leave encashment divisor must be 26 or 30.")
        monthly = Decimal(str(gross_monthly if normalized_basis == "GROSS" and gross_monthly is not None else basic_monthly))
        if unused_leave_days <= 0 or monthly <= 0:
            return Decimal("0.00")
        encashment = Decimal(str(unused_leave_days)) * (monthly / Decimal(str(divisor)))
        return encashment.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @staticmethod
    def compute_notice_recovery(
        required_notice_days: int,
        actual_notice_days: int,
        basic_monthly: Decimal,
        waived: bool = False,
        buyout: bool = False,
        divisor: int = 30,
    ) -> tuple[Decimal, Decimal]:
        """Compute notice recovery/payout; waiver clears only shortfall recovery.

        Buyout keeps the shortfall recovery (the employee buys out unserved
        notice), while the explicit ``buyout`` argument documents that choice.
        """
        shortfall_days = max(0, required_notice_days - actual_notice_days)
        surplus_days = max(0, actual_notice_days - required_notice_days)
        if divisor not in {26, 30}:
            raise ValueError("Notice divisor must be 26 or 30.")
        per_day_salary = basic_monthly / Decimal(str(divisor))

        recovery = Decimal("0.00") if waived else (Decimal(str(shortfall_days)) * per_day_salary).quantize(Decimal("0.01"))
        payout = (Decimal(str(surplus_days)) * per_day_salary).quantize(Decimal("0.01"))
        return recovery, payout

    async def calculate_settlement_for_employee(
        self,
        *,
        employee_id: uuid.UUID,
        last_working_date: date,
        resignation_date: Optional[date] = None,
        exit_id: Optional[uuid.UUID] = None,
        exit_obj: Optional[EmployeeExit] = None,
        required_notice_days: Optional[int] = None,
        served_notice_days: Optional[int] = None,
        leave_basis: str | None = None,
        leave_divisor: int | None = None,
        da_monthly: Decimal | None = None,
        notice_waived: bool | None = None,
        notice_buyout: bool | None = None,
        unpaid_salary: Decimal | None = None,
        arrears: Decimal | None = None,
        variable_bonus: Decimal | None = None,
        asset_recovery_override: Decimal | None = None,
        other_deductions_override: Decimal | None = None,
    ) -> dict[str, Any]:
        """Compute complete itemized Indian FnF settlement in exact Decimal & integer paise (P-05)."""
        emp = (
            await self.db.execute(select(Employee).where(Employee.id == employee_id))
        ).scalar_one_or_none()
        if not emp:
            raise ValueError("Employee not found for FnF calculation.")

        company_id = emp.company_id or (exit_obj.company_id if exit_obj else None)

        # 1. Resolve effective-dated Compensation first, falling back to SalaryStructure
        comp: Optional[Compensation] = None
        if await _table_available(self.db, "compensations"):
            comp_rows = list(
                (
                    await self.db.execute(
                        select(Compensation).where(
                            Compensation.employee_id == emp.id,
                            Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                        )
                    )
                )
                .scalars()
                .all()
            )
            segs = CompensationService.resolve_period_compensation_segments(
                comp_rows, last_working_date, last_working_date
            )
            if segs:
                comp = segs[-1][0]
            elif comp_rows:
                # Fallback to most recent historical effective version <= last_working_date
                past_rows = [c for c in comp_rows if c.effective_date <= last_working_date]
                if past_rows:
                    past_rows.sort(key=lambda c: (c.effective_date, int(getattr(c, "version_number", 1) or 1)))
                    comp = past_rows[-1]

        sal_struct = (
            await self.db.execute(
                select(SalaryStructure)
                .where(
                    SalaryStructure.employee_id == emp.id,
                    SalaryStructure.is_active == True,  # noqa: E712
                    SalaryStructure.effective_from <= last_working_date,
                )
                .order_by(SalaryStructure.effective_from.desc())
            )
        ).scalars().first()
        if sal_struct is None:
            sal_struct = (
                await self.db.execute(
                    select(SalaryStructure)
                    .where(
                        SalaryStructure.employee_id == emp.id,
                        SalaryStructure.is_active == True,  # noqa: E712
                    )
                    .order_by(SalaryStructure.effective_from.desc())
                )
            ).scalars().first()

        if comp is not None:
            basic_monthly = paise_to_rupees(int(comp.basic_monthly_paise or 0))
            hra_monthly = paise_to_rupees(int(comp.hra_monthly_paise or 0))
            special_monthly = paise_to_rupees(int(comp.special_allowance_monthly_paise or 0))
            conveyance_monthly = as_decimal(getattr(sal_struct, "conveyance_monthly", 0) or 0) if sal_struct else Decimal("0.00")
        elif sal_struct is not None:
            basic_monthly = as_decimal(sal_struct.basic_monthly or 0)
            hra_monthly = as_decimal(sal_struct.hra_monthly or 0)
            conveyance_monthly = as_decimal(getattr(sal_struct, "conveyance_monthly", 0) or 0)
            special_monthly = as_decimal(sal_struct.special_allowance_monthly or 0)
        else:
            basic_monthly = as_decimal(getattr(emp, "basic_salary", 0) or 0)
            hra_monthly = as_decimal(getattr(emp, "hra", 0) or 0)
            conveyance_monthly = Decimal("0.00")
            special_monthly = Decimal("0.00")

        allowances = (sal_struct.other_allowances or {}) if sal_struct else {}
        detected_da = Decimal("0.00")
        other_allowances_total = Decimal("0.00")
        for key, value in allowances.items():
            normalized_key = str(key).strip().lower().replace(" ", "_")
            raw_val = value.get("monthly", value.get("amount", 0)) if isinstance(value, dict) else value
            if normalized_key in {"da", "dearness_allowance"}:
                detected_da += as_decimal(raw_val or 0)
            else:
                other_allowances_total += as_decimal(raw_val or 0)
        da = as_decimal(da_monthly) if da_monthly is not None else detected_da
        gross_monthly = (
            basic_monthly + hra_monthly + conveyance_monthly + special_monthly + other_allowances_total + da
        ).quantize(Decimal("0.01"))

        # Load active statutory config
        cfg: Optional[StatutoryComplianceConfig] = None
        if company_id is not None:
            cfg = (
                await self.db.execute(
                    select(StatutoryComplianceConfig)
                    .where(
                        StatutoryComplianceConfig.company_id == company_id,
                        StatutoryComplianceConfig.is_active == True,  # noqa: E712
                    )
                    .order_by(StatutoryComplianceConfig.effective_from.desc())
                )
            ).scalars().first()
        effective_cfg = cfg or StatutoryComplianceConfig()
        fixed_term_pro_rata = bool(getattr(effective_cfg, "fixed_term_pro_rata_gratuity_enabled", True))

        # 2. Gratuity (Payment of Gratuity Act 1972 / Code on Social Security)
        gratuity = self.compute_gratuity(
            basic_monthly=basic_monthly,
            joining_date=emp.joining_date,
            last_working_date=last_working_date,
            employment_type=emp.employment_type,
            fixed_term_pro_rata=fixed_term_pro_rata,
            da_monthly=da,
            gratuity_ceiling=Decimal("2000000.00"),
        )
        gratuity_paise = rupees_to_paise(gratuity)

        # 3. Leave Encashment
        leave_breakup: list[dict] = []
        fy_start = last_working_date.year if last_working_date.month >= 4 else last_working_date.year - 1
        if await _table_available(self.db, "leave_balances"):
            from app.models.leave_balance import LeaveBalance

            balances = (
                await self.db.execute(
                    select(LeaveBalance).where(
                        LeaveBalance.employee_id == emp.id,
                        or_(LeaveBalance.year.is_(None), LeaveBalance.year == fy_start),
                    )
                )
            ).scalars().all()
        else:
            balances = []
        if balances:
            for balance in balances:
                leave_name = balance.leave_type or ""
                inferred = (
                    any(token in leave_name.lower() for token in ("earned", "privilege"))
                    or leave_name.strip().lower() == "el"
                    or Decimal(str(balance.carried_forward_days or 0)) > 0
                )
                if balance.encashable is False or (balance.encashable is None and not inferred):
                    continue
                days = balance.remaining_days
                if balance.encashable_days is not None:
                    days = min(days, Decimal(str(balance.encashable_days)))
                basis = (leave_basis or balance.encashment_base or "BASIC").upper()
                divisor = leave_divisor or balance.encashment_divisor or 30
                amount = self.compute_leave_encashment(days, basic_monthly, basis, gross_monthly, divisor)
                if days > 0:
                    leave_breakup.append(
                        {"leave_type": leave_name, "days": days, "basis": basis, "divisor": divisor, "amount": amount}
                    )
        elif await _table_available(self.db, "employee_leave_policies"):
            leave_policies = (
                await self.db.execute(
                    select(EmployeeLeavePolicy).where(EmployeeLeavePolicy.employee_id == emp.id)
                )
            ).scalars().all()
            for policy in leave_policies:
                inferred = (
                    any(token in (policy.leave_type or "").lower() for token in ("earned", "privilege"))
                    or (policy.leave_type or "").strip().lower() == "el"
                    or policy.carry_forward
                )
                if policy.encashable is False or (policy.encashable is None and not inferred):
                    continue
                days = max(Decimal("0"), Decimal(str(policy.total_days or 0)) - Decimal(str(policy.used_days or 0)))
                if policy.encashable_days is not None:
                    days = min(days, Decimal(str(policy.encashable_days)))
                basis = (leave_basis or policy.encashment_base or "BASIC").upper()
                divisor = leave_divisor or policy.encashment_divisor or 30
                amount = self.compute_leave_encashment(days, basic_monthly, basis, gross_monthly, divisor)
                if days > 0:
                    leave_breakup.append(
                        {"leave_type": policy.leave_type, "days": days, "basis": basis, "divisor": divisor, "amount": amount}
                    )
        unused_leave_days = sum((item["days"] for item in leave_breakup), Decimal("0.00"))
        leave_encashment_paise = sum((rupees_to_paise(item["amount"]) for item in leave_breakup))
        leave_encashment = paise_to_rupees(leave_encashment_paise)

        # 4. Notice Period Recovery / Compensation
        req_notice = (
            required_notice_days
            if required_notice_days is not None
            else (
                exit_obj.notice_period_days_required
                if exit_obj and exit_obj.notice_period_days_required is not None
                else (getattr(emp, "notice_period_days", 30) or 30)
            )
        )
        act_notice = (
            served_notice_days
            if served_notice_days is not None
            else (exit_obj.notice_period_days_served if exit_obj else None)
        )
        resig_ref = (
            resignation_date
            or (exit_obj.created_at.date() if exit_obj and getattr(exit_obj, "created_at", None) else None)
            or last_working_date
        )
        if act_notice is None:
            if exit_obj is not None and await _table_available(self.db, "attendances"):
                from app.attendance.models.attendance import Attendance as EmployeeAttendance
                from app.attendance.models.attendance import AttendanceState
                from sqlalchemy import and_

                att_cnt = await self.db.scalar(
                    select(func.count(EmployeeAttendance.id)).where(
                        and_(
                            EmployeeAttendance.employee_id == emp.id,
                            EmployeeAttendance.date >= resig_ref,
                            EmployeeAttendance.date <= last_working_date,
                            EmployeeAttendance.attendance_state.in_(
                                [
                                    AttendanceState.CHECKED_OUT,
                                    AttendanceState.AUTO_CHECKED_OUT,
                                    AttendanceState.CORRECTED,
                                ]
                            ),
                        )
                    )
                )
                act_notice = int(att_cnt or 0)
            if not act_notice:
                act_notice = max(0, (last_working_date - resig_ref).days)

        waived = (exit_obj.notice_waived if exit_obj else False) if notice_waived is None else notice_waived
        buyout = (exit_obj.notice_buyout if exit_obj else False) if notice_buyout is None else notice_buyout
        notice_recovery, notice_payout = self.compute_notice_recovery(
            required_notice_days=req_notice,
            actual_notice_days=int(act_notice),
            basic_monthly=basic_monthly,
            waived=bool(waived),
            buyout=bool(buyout),
        )
        notice_recovery_paise = rupees_to_paise(notice_recovery)
        notice_payout_paise = rupees_to_paise(notice_payout)
        shortfall_days = max(0, req_notice - int(act_notice))

        # 5. Outstanding Loans & Salary Advances (split cleanly)
        loan_recovery_paise = 0
        advance_recovery_paise = 0
        if await _table_available(self.db, "advance_loans"):
            loans = (
                await self.db.execute(
                    select(AdvanceLoan).where(
                        AdvanceLoan.employee_id == emp.id, AdvanceLoan.status == "ACTIVE"
                    )
                )
            ).scalars().all()
            for loan in loans:
                bal_paise = rupees_to_paise(loan.outstanding_balance or 0)
                if "ADVANCE" in str(getattr(loan, "loan_type", "") or "").upper():
                    advance_recovery_paise += bal_paise
                else:
                    loan_recovery_paise += bal_paise
        total_loan_adv_paise = loan_recovery_paise + advance_recovery_paise

        # 6. Pending & Prorated Salary (zero duplication with regular payroll!)
        exit_month_start = date(last_working_date.year, last_working_date.month, 1)
        exit_month_days = calendar.monthrange(last_working_date.year, last_working_date.month)[1]

        # Check regular Payslips already covering exit month
        exit_month_slips = list(
            (
                await self.db.execute(
                    select(Payslip, PayrollRun)
                    .outerjoin(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                    .where(
                        Payslip.employee_id == emp.id,
                        Payslip.period_month == last_working_date.month,
                        Payslip.period_year == last_working_date.year,
                    )
                )
            ).all()
        )
        already_paid_exit_month = any(
            (
                str(ps.payment_status or "").upper() == "PAID"
                or (
                    pr is not None
                    and str(pr.status or "").upper()
                    in {"FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID"}
                )
            )
            and (ps.payroll_run_id is None or pr is None or str(pr.status or "").upper() not in {"CANCELLED", "VOID", "REJECTED"})
            for ps, pr in exit_month_slips
        )

        # Unpaid finalized/processed prior-month runs strictly before exit month (never double counted)
        pending_salary_paise = 0
        if unpaid_salary is not None:
            pending_salary_paise = rupees_to_paise(unpaid_salary)
        elif exit_obj is not None and getattr(exit_obj, "unpaid_salary_days", None) is not None:
            unpaid_days = max(Decimal("0"), as_decimal(exit_obj.unpaid_salary_days))
            pending_salary_paise = round_paise(
                Decimal(rupees_to_paise(basic_monthly)) / Decimal("26") * unpaid_days
            )
        elif await _table_available(self.db, "payroll_run_employees"):
            unpaid_rows = (
                await self.db.execute(
                    select(PayrollRunEmployee)
                    .join(PayrollRun, PayrollRunEmployee.run_id == PayrollRun.id)
                    .join(PayrollPeriod, PayrollRun.period_id == PayrollPeriod.id)
                    .where(
                        PayrollRunEmployee.employee_id == emp.id,
                        PayrollPeriod.end_date < exit_month_start,
                        PayrollRun.status.in_(("PROCESSED", "UNDER_REVIEW", "APPROVED", "FINALIZED", "LOCKED")),
                        PayrollRunEmployee.status.in_(("PENDING", "PROCESSED", "FINALIZED")),
                    )
                )
            ).scalars().all()
            pending_salary_paise = sum(int(r.net_pay_paise or 0) for r in unpaid_rows)

        # Prorated salary for exit month worked days (only if regular payroll did NOT already pay/finalize it!)
        prorated_salary_paise = 0
        if not already_paid_exit_month and unpaid_salary is None:
            eff_start = max(exit_month_start, emp.joining_date) if emp.joining_date else exit_month_start
            if last_working_date >= eff_start:
                worked_days = Decimal((last_working_date - eff_start).days + 1)
                gross_month_paise = rupees_to_paise(gross_monthly)
                prorated_salary_paise = round_paise(
                    Decimal(gross_month_paise) * worked_days / Decimal(exit_month_days)
                )

        # 7. Approved Arrears, Bonus, Incentives, Reimbursements & Variable Deductions (strictly APPROVED!)
        attendance_row = None
        if await _table_available(self.db, "payroll_attendance_inputs"):
            attendance_row = (
                await self.db.execute(
                    select(PayrollAttendanceInput).where(
                        PayrollAttendanceInput.employee_id == emp.id,
                        PayrollAttendanceInput.period_month == last_working_date.month,
                        PayrollAttendanceInput.period_year == last_working_date.year,
                    )
                )
            ).scalar_one_or_none()

        ledger_arrears_paise = 0
        if await _table_available(self.db, "arrear_ledger"):
            pending_arrears = (
                await self.db.execute(
                    select(ArrearLedger).where(
                        ArrearLedger.employee_id == emp.id,
                        ArrearLedger.status == "PENDING",
                    )
                )
            ).scalars().all()
            ledger_arrears_paise = sum(int(a.amount_paise or 0) for a in pending_arrears)

        reimbursements_paise = 0
        if await _table_available(self.db, "reimbursement_claims"):
            reimb_rows = (
                await self.db.execute(
                    select(ReimbursementClaim).where(
                        ReimbursementClaim.employee_id == emp.id,
                        ReimbursementClaim.status.in_(("APPROVED", "QUEUED")),
                    )
                )
            ).scalars().all()
            reimbursements_paise += sum(rupees_to_paise(r.amount or 0) for r in reimb_rows)

        approved_bonus_award_paise = 0
        if await _table_available(self.db, "bonus_awards"):
            award_rows = (
                await self.db.execute(
                    select(BonusAward).where(
                        BonusAward.employee_id == emp.id,
                        BonusAward.status.in_(("APPROVED", "QUEUED")),
                    )
                )
            ).scalars().all()
            approved_bonus_award_paise += sum(rupees_to_paise(b.amount or 0) for b in award_rows)

        var_bonus_paise = 0
        var_incentive_paise = 0
        var_overtime_paise = 0
        var_reimb_paise = 0
        var_asset_ded_paise = 0
        var_other_ded_paise = 0
        if await _table_available(self.db, "variable_inputs"):
            vis = (
                await self.db.execute(
                    select(VariableInput).where(
                        VariableInput.employee_id == emp.id,
                        VariableInput.status == "APPROVED",
                        VariableInput.is_locked == False,  # noqa: E712
                    )
                )
            ).scalars().all()
            for v in vis:
                vt = str(v.type or "").lower()
                amt = int(v.amount_paise or 0)
                if amt <= 0:
                    continue
                if vt in {"bonus", "one_time_bonus", "statutory_bonus"}:
                    var_bonus_paise += amt
                elif vt in {"incentive", "commission"}:
                    var_incentive_paise += amt
                elif vt in {"overtime"}:
                    var_overtime_paise += amt
                elif vt in {"reimbursement"}:
                    var_reimb_paise += amt
                elif vt in {"asset_recovery"}:
                    var_asset_ded_paise += amt
                elif vt in {"deduction", "recovery", "advance_recovery", "loan_recovery", "fine"}:
                    var_other_ded_paise += amt

        arrears_paise = (
            rupees_to_paise(attendance_row.arrears if attendance_row else 0)
            + rupees_to_paise(arrears or 0)
            + ledger_arrears_paise
            + var_overtime_paise
        )
        reimbursements_paise += var_reimb_paise

        annual_bonus_part_paise = (
            round_paise(as_decimal(sal_struct.annual_bonus or 0) * 100 / Decimal("12"))
            if sal_struct and getattr(sal_struct, "annual_bonus", None)
            else 0
        )
        bonus_paise = (
            annual_bonus_part_paise
            + rupees_to_paise(attendance_row.one_time_bonus if attendance_row else 0)
            + rupees_to_paise(variable_bonus or 0)
            + approved_bonus_award_paise
            + var_bonus_paise
        )
        incentives_paise = var_incentive_paise

        # 8. Asset recovery deductions (unreturned / damaged exit assets + override/variable)
        asset_recovery_paise = rupees_to_paise(asset_recovery_override or 0) + var_asset_ded_paise
        if exit_obj is not None and await _table_available(self.db, "asset_returns"):
            bad_assets = (
                await self.db.execute(
                    select(AssetReturn).where(
                        AssetReturn.exit_id == exit_obj.id,
                        AssetReturn.return_status.in_(("DAMAGED", "LOST", "MISSING")),
                    )
                )
            ).scalars().all()
            for a_ret in bad_assets:
                asset_recovery_paise += rupees_to_paise(getattr(a_ret, "recovery_amount", 0) or 0)

        other_deductions_paise = rupees_to_paise(other_deductions_override or 0) + var_other_ded_paise

        # 9. Statutory deductions on taxable settlement salary/earnings (PF, ESI, PT, TDS)
        taxable_salary_part_paise = pending_salary_paise + prorated_salary_paise + arrears_paise + bonus_paise + incentives_paise
        statutory_pf_paise = 0
        statutory_esi_paise = 0
        statutory_pt_paise = 0
        tds_paise = 0

        if not already_paid_exit_month and taxable_salary_part_paise > 0:
            # Prorated basic wage share for PF calculation
            eff_start = max(exit_month_start, emp.joining_date) if emp.joining_date else exit_month_start
            worked_ratio = (
                Decimal((last_working_date - eff_start).days + 1) / Decimal(exit_month_days)
                if last_working_date >= eff_start
                else Decimal("0")
            )
            prorated_basic_paise = round_paise(Decimal(rupees_to_paise(basic_monthly)) * worked_ratio) if prorated_salary_paise > 0 else 0
            if prorated_basic_paise > 0 and bool(getattr(effective_cfg, "pf_enabled", True)):
                pf_res = StatutoryService.calculate_pf(
                    basic_paise=prorated_basic_paise,
                    config=effective_cfg,
                    is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
                    pf_membership_active=bool(getattr(emp, "pf_membership_active", True)),
                    is_international_worker=bool(getattr(emp, "is_international_worker", False)),
                    pf_wage_ceiling_applicable=bool(getattr(emp, "pf_wage_ceiling_applicable", True)),
                    pf_higher_wage_opted=bool(getattr(emp, "pf_higher_wage_opted", False)),
                    as_of_date=last_working_date,
                )
                statutory_pf_paise = pf_res["employee_pf_paise"]

            esi_res = StatutoryService.calculate_esi(
                gross_monthly_paise=prorated_salary_paise,
                config=effective_cfg,
                contribution_wage_paise=prorated_salary_paise,
                coverage_wage_paise=prorated_salary_paise,
                is_pwd=bool(getattr(emp, "is_pwd", False)),
                covered_at_period_start=bool(getattr(emp, "esi_covered_at_period_start", False))
                or prorated_salary_paise <= rupees_to_paise(getattr(effective_cfg, "esi_wage_ceiling", 21000) or 21000),
                as_of_date=last_working_date,
            )
            statutory_esi_paise = esi_res["employee_esi_paise"]

            if prorated_salary_paise > 0 and getattr(effective_cfg, "pt_state", None):
                emp_state = StatutoryService._state_code(
                    getattr(emp, "state", None) or getattr(emp, "work_location", None) or effective_cfg.pt_state
                )
                pt_res = StatutoryService.calculate_pt(
                    gross_monthly_paise=prorated_salary_paise,
                    state=emp_state,
                    month=last_working_date.month,
                    gender=getattr(emp, "gender", "MALE") or "MALE",
                    effective_date=last_working_date,
                )
                statutory_pt_paise = pt_res["pt_paise"]

            # TDS on exit-FY salary + taxable FnF payouts (Gratuity <= ₹20L & eligible leave encashment exempt)
            fy_label = StatutoryService.financial_year_for_salary_payment(last_working_date)
            fy_date_start = date(fy_start, 4, 1)
            ytd_gross_paise = 0
            ytd_tds_paise = 0
            if await _table_available(self.db, "payslips"):
                ytd_row = (
                    await self.db.execute(
                        select(
                            func.coalesce(func.sum(Payslip.gross_earnings), 0),
                            func.coalesce(func.sum(Payslip.tds), 0),
                        ).where(
                            Payslip.employee_id == emp.id,
                            Payslip.period_year >= fy_start,
                            or_(Payslip.payment_date.is_(None), Payslip.payment_date >= fy_date_start),
                        )
                    )
                ).one()
                ytd_gross_paise = rupees_to_paise(ytd_row[0] or 0)
                ytd_tds_paise = rupees_to_paise(ytd_row[1] or 0)

            decl = None
            if await _table_available(self.db, "employee_investment_declarations"):
                decl = (
                    await self.db.execute(
                        select(EmployeeInvestmentDeclaration).where(
                            EmployeeInvestmentDeclaration.employee_id == emp.id,
                            EmployeeInvestmentDeclaration.financial_year == fy_label,
                        )
                    )
                ).scalars().first()
            regime = (decl.tax_regime if decl else None) or getattr(sal_struct, "tax_regime", None) or getattr(effective_cfg, "default_tax_regime", "NEW") or "NEW"
            annual_fy_income_paise = ytd_gross_paise + taxable_salary_part_paise
            tds_res = StatutoryService.calculate_tds(
                annual_gross_paise=annual_fy_income_paise,
                tax_regime=regime,
                financial_year=fy_label,
                current_month=last_working_date.month,
                remaining_months=1,
                ytd_tds_paise=ytd_tds_paise,
            )
            tds_paise = tds_res["current_month_tds_paise"]

        gross_earnings_paise = (
            pending_salary_paise
            + prorated_salary_paise
            + arrears_paise
            + leave_encashment_paise
            + gratuity_paise
            + bonus_paise
            + incentives_paise
            + reimbursements_paise
            + notice_payout_paise
        )
        total_deductions_paise = (
            notice_recovery_paise
            + total_loan_adv_paise
            + asset_recovery_paise
            + statutory_pf_paise
            + statutory_esi_paise
            + statutory_pt_paise
            + tds_paise
            + other_deductions_paise
        )
        net_payable_paise = gross_earnings_paise - total_deductions_paise
        tenure_years = round((last_working_date - emp.joining_date).days / 365.25, 1) if emp.joining_date else 0.0

        return {
            "exit_id": str(exit_id) if exit_id else None,
            "employee_id": str(emp.id),
            "employee_name": f"{emp.first_name or ''} {emp.last_name or ''}".strip(),
            "joining_date": emp.joining_date.isoformat() if emp.joining_date else None,
            "last_working_date": last_working_date.isoformat(),
            "tenure_years": tenure_years,
            "basic_monthly": float(basic_monthly),
            "da_monthly": float(da),
            "gross_monthly": float(gross_monthly),
            "last_salary": float(gross_monthly),
            "base_pending_salary": float(paise_to_rupees(pending_salary_paise)),
            "prorated_salary": float(paise_to_rupees(prorated_salary_paise)),
            "arrears": float(paise_to_rupees(arrears_paise)),
            "pending_salary": float(paise_to_rupees(pending_salary_paise + prorated_salary_paise + arrears_paise)),
            "leave_encashment": float(leave_encashment),
            "unused_leave_days": float(unused_leave_days),
            "leave_breakup": [
                {**item, "days": float(item["days"]), "amount": float(item["amount"])} for item in leave_breakup
            ],
            "gratuity": float(gratuity),
            "gratuity_ceiling": 2000000.0,
            "bonus": float(paise_to_rupees(bonus_paise)),
            "incentives": float(paise_to_rupees(incentives_paise + notice_payout_paise)),
            "reimbursements": float(paise_to_rupees(reimbursements_paise)),
            "recoveries": float(paise_to_rupees(total_deductions_paise)),
            "notice_recovery": float(notice_recovery),
            "notice_payout": float(notice_payout),
            "required_notice_days": req_notice,
            "actual_notice_days": int(act_notice),
            "notice_shortfall_days": shortfall_days,
            "notice_waived": bool(waived),
            "notice_buyout": bool(buyout),
            "asset_recovery": float(paise_to_rupees(asset_recovery_paise)),
            "loan_recovery": float(paise_to_rupees(total_loan_adv_paise)),
            "salary_advance_recovery": float(paise_to_rupees(advance_recovery_paise)),
            "statutory_pf": float(paise_to_rupees(statutory_pf_paise)),
            "statutory_esi": float(paise_to_rupees(statutory_esi_paise)),
            "professional_tax": float(paise_to_rupees(statutory_pt_paise)),
            "tds": float(paise_to_rupees(tds_paise)),
            "other_deductions": float(paise_to_rupees(other_deductions_paise)),
            "gross_settlement": float(paise_to_rupees(gross_earnings_paise)),
            "total_earnings": float(paise_to_rupees(gross_earnings_paise)),
            "total_deductions": float(paise_to_rupees(total_deductions_paise)),
            "net_payable_amount": float(paise_to_rupees(net_payable_paise)),
            "payment_status": "PENDING",
            # Exact minor-unit integer paise breakdown (source of truth)
            "pending_salary_paise": pending_salary_paise,
            "prorated_salary_paise": prorated_salary_paise,
            "arrears_paise": arrears_paise,
            "leave_encashment_paise": leave_encashment_paise,
            "gratuity_paise": gratuity_paise,
            "bonus_paise": bonus_paise,
            "incentives_paise": incentives_paise,
            "reimbursements_paise": reimbursements_paise,
            "notice_payout_paise": notice_payout_paise,
            "notice_recovery_paise": notice_recovery_paise,
            "loan_recovery_paise": loan_recovery_paise,
            "salary_advance_recovery_paise": advance_recovery_paise,
            "total_loan_recovery_paise": total_loan_adv_paise,
            "asset_recovery_paise": asset_recovery_paise,
            "statutory_pf_paise": statutory_pf_paise,
            "statutory_esi_paise": statutory_esi_paise,
            "professional_tax_paise": statutory_pt_paise,
            "tds_paise": tds_paise,
            "other_deductions_paise": other_deductions_paise,
            "gross_earnings_paise": gross_earnings_paise,
            "total_deductions_paise": total_deductions_paise,
            "net_payable_paise": net_payable_paise,
            "already_paid_exit_month": already_paid_exit_month,
        }

    async def calculate_fnf_preview(
        self,
        exit_id: uuid.UUID,
        *,
        leave_basis: str | None = None,
        leave_divisor: int | None = None,
        da_monthly: Decimal | None = None,
        notice_waived: bool | None = None,
        notice_buyout: bool | None = None,
        unpaid_salary: Decimal | None = None,
        arrears: Decimal | None = None,
        variable_bonus: Decimal | None = None,
    ) -> dict:
        """Calculate a complete, reproducible FnF breakup from real ledgers."""
        exit_obj = (
            await self.db.execute(
                select(EmployeeExit)
                .where(EmployeeExit.id == exit_id)
                .options(selectinload(EmployeeExit.employee))
            )
        ).scalar_one_or_none()
        if not exit_obj or not exit_obj.employee:
            raise ValueError("Exit request or employee not found.")
        return await self.calculate_settlement_for_employee(
            employee_id=exit_obj.employee.id,
            last_working_date=exit_obj.last_working_date,
            resignation_date=exit_obj.created_at.date() if getattr(exit_obj, "created_at", None) else None,
            exit_id=exit_id,
            exit_obj=exit_obj,
            leave_basis=leave_basis,
            leave_divisor=leave_divisor,
            da_monthly=da_monthly,
            notice_waived=notice_waived,
            notice_buyout=notice_buyout,
            unpaid_salary=unpaid_salary,
            arrears=arrears,
            variable_bonus=variable_bonus,
        )
