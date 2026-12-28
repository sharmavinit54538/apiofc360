"""Service for Payroll Runs (v1 & v2).

Handles payroll execution, calculations in integer paise, validation checks,
and state machine transitions (approve, finalize, reject, cancel, send-back).
"""

from __future__ import annotations

import logging
import uuid
import calendar
import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, case, desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import selectinload

from app.models.employee import Employee
from app.models.exit import EmployeeExit
from app.models.company import Branch, Company, EmployeeEntityTransfer, EntityPayrollCalendar, LegalEntity
from app.models.payroll import (
    AdvanceLoan,
    AdvanceLoanInstallment,
    EmployeeInvestmentDeclaration,
    PayrollAttendanceInput,
    PayrollAuditLog,
    PayrollRun,
    Payslip,
    SalaryStructure,
    StatutoryComplianceConfig,
)
from app.models.payroll_models import (
    ArrearLedger,
    Compensation,
    EmployeeYTDSalary,
    FullAndFinalSettlement,
    PayComponent,
    PaymentBatch,
    PaymentBatchItem,
    PayrollPaymentTransaction,
    PayrollPeriod,
    PayrollRunEmployee,
    PayrollValidationException,
    VariableInput,
)
from app.services.payroll.attendance_integration_service import (
    AttendanceIntegrationService,
    _table_available,
)
from app.models.employee_tax_info import EmployeeTaxInfo
from app.services.payroll.audit_service import PayrollAuditService
from app.services.payroll.arrear_service import ArrearService
from app.services.payroll.compensation_service import CompensationService
from app.services.payroll.formula_evaluator import SafeFormulaEvaluator
from app.services.payroll.bulk_membership import bulk_membership
from app.services.payroll.money import (
    allocate_annual_paise, as_decimal, assert_payroll_reconciles,
    paise_to_rupees, round_paise, rupees_to_paise,
)
from app.services.payroll.state_machine import PayrollRunStateMachine
from app.services.payroll.statutory_service import StateStatutoryRule, StatutoryService
from app.services.payroll.tax_regime_resolver import resolve_tax_regime
from app.services.payroll.pf_eligibility_service import (
    evaluate_form11_membership,
    evaluate_higher_pension_authorizations,
    evaluate_international_worker_pf,
    load_pf_profiles_bulk,
)
from app.services.payroll.run_statutory_context import (
    comp_monthly_fixed_gross_paise,
    evaluate_pt_and_lwf_with_context,
    half_year_pairs_for_period,
    load_branches_entities_and_rules,
    load_half_year_totals_by_employee,
    project_income_over_cycle_pairs,
    resolve_state_and_branch_for_employee,
)
from app.services.payroll.global_payroll import (
    CountryStatutoryInput,
    build_fx_snapshot,
    convert_minor_units,
    convert_via_inr_minor_units,
    get_country_statutory_calculator,
    normalize_country,
    normalize_currency,
    positive_fx_rate,
)

logger = logging.getLogger(__name__)

#: Maps a VariableInput.type to the pay-component code used by the Labour Codes
#: "excluded allowances" configuration.
_VARIABLE_TYPE_TO_COMPONENT = {
    "overtime": "OVERTIME",
    "bonus": "STATUTORY_BONUS",
    "commission": "COMMISSION",
    "incentive": "INCENTIVE",
    "reimbursement": "REIMBURSEMENT",
    "shift_allowance": "SHIFT_ALLOWANCE",
    "comp_off_encashment": "COMP_OFF_ENCASHMENT",
    "lta": "LTA",
    "statutory_bonus": "STATUTORY_BONUS",
}


class PayrollRunService:
    """Core domain logic for payroll runs."""

    @classmethod
    async def get_run(
        cls, session: AsyncSession, run_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        stmt = (
            select(PayrollRun)
            .options(selectinload(PayrollRun.period))
            .where(PayrollRun.id == run_id)
        )
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        res = await session.execute(stmt)
        run = res.scalar_one_or_none()
        if not run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payroll run '{run_id}' not found.",
            )
        return run

    @classmethod
    async def create_run(
        cls,
        session: AsyncSession,
        period_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        legal_entity_id: Optional[uuid.UUID] = None,
        currency: Optional[str] = None,
        country_code: Optional[str] = None,
        fx_rate_to_base: Optional[Decimal | str | float] = None,
        fx_rate_source: str = "MANUAL",
        fx_rate_as_of: Optional[datetime] = None,
        statutory_rules: Optional[dict[str, Any]] = None,
    ) -> PayrollRun:
        # Verify period exists
        period_stmt = select(PayrollPeriod).where(PayrollPeriod.id == period_id)
        period = (await session.execute(period_stmt)).scalar_one_or_none()
        if not period or (company_id is not None and period.company_id != company_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payroll period '{period_id}' not found.",
            )

        target_company_id = company_id or period.company_id
        from app.core.config import settings
        if (settings.ENVIRONMENT or "").strip().lower() in {"production", "prod"}:
            from app.services.entitlement_service import assert_feature_enabled
            await assert_feature_enabled(session, target_company_id, "payroll")
        target_entity_id = legal_entity_id or period.legal_entity_id
        if period.status in ("VOID", "CLOSED") or period.is_locked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot start a payroll run because the period '{period.name}' is {period.status or 'LOCKED'}.",
            )
        existing_stmt = select(PayrollRun).where(
            PayrollRun.company_id == target_company_id,
            PayrollRun.period_month == period.period_month,
            PayrollRun.period_year == period.period_year,
            PayrollRun.status.notin_(("CANCELLED", "VOID", "REJECTED")),
        )
        if target_entity_id is not None:
            existing_stmt = existing_stmt.where(PayrollRun.legal_entity_id == target_entity_id)
        else:
            existing_stmt = existing_stmt.where(PayrollRun.legal_entity_id.is_(None))
        existing_run = (await session.execute(existing_stmt)).scalars().first()
        if existing_run is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "PAYROLL_RUN_EXISTS",
                    "run_id": str(existing_run.id),
                    "status": existing_run.status,
                    "message": f"A payroll run ({existing_run.status}) already exists for {period.period_month:02d}/{period.period_year}.",
                },
            )
        if legal_entity_id is not None and period.legal_entity_id != legal_entity_id:
            raise HTTPException(status_code=409, detail="Payroll period belongs to a different legal entity.")
        if target_entity_id is not None:
            entity = await session.get(LegalEntity, target_entity_id)
            if entity is None or entity.company_id != target_company_id or not entity.is_active:
                raise HTTPException(status_code=404, detail="Legal entity not found for this tenant.")

        company = await session.get(Company, target_company_id) if target_company_id else None
        if currency is None and (company.currency if company else "INR") != "INR" and fx_rate_to_base is None:
            raise HTTPException(status_code=422, detail="An explicit FX rate to INR is required for non-INR payroll runs.")
        try:
            run_currency = normalize_currency(currency or (company.currency if company else "INR"))
            run_country = normalize_country(country_code, run_currency)
            if run_currency != "INR" and fx_rate_to_base is None:
                raise ValueError("An explicit FX rate to INR is required for non-INR payroll runs.")
            fx_rate = positive_fx_rate(fx_rate_to_base if fx_rate_to_base is not None else Decimal("1"))
            locked_at = datetime.now(UTC)
            fx_snapshot = build_fx_snapshot(
                currency=run_currency, base_currency="INR", rate_to_base=fx_rate,
                source=fx_rate_source, rate_as_of=fx_rate_as_of, locked_at=locked_at,
            )
            rules_snapshot = dict(statutory_rules or {})
            country_result = get_country_statutory_calculator(run_country).calculate(CountryStatutoryInput(
                country_code=run_country, currency=run_currency, gross_paise=0,
                basic_paise=0, period_month=period.period_month,
                period_year=period.period_year, rules=rules_snapshot,
            ))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        run_number = f"PR-{period.period_year}{period.period_month:02d}-{uuid.uuid4().hex[:4].upper()}"

        run = PayrollRun(
            id=uuid.uuid4(),
            company_id=target_company_id,
            legal_entity_id=target_entity_id,
            period_id=period.id,
            period_month=period.period_month,
            period_year=period.period_year,
            run_number=run_number,
            currency=run_currency,
            base_currency="INR",
            country_code=run_country,
            fx_rate_to_base=fx_rate,
            fx_rate_snapshot=fx_snapshot,
            fx_rate_locked_at=locked_at,
            statutory_rules_snapshot=rules_snapshot,
            statutory_rule_version=country_result.rule_version,
            status="DRAFT",
            total_employees=0,
            total_gross=Decimal("0.00"),
            total_deductions=Decimal("0.00"),
            total_net=Decimal("0.00"),
            total_gross_paise=0,
            total_deductions_paise=0,
            total_net_paise=0,
            total_gross_base_paise=0,
            total_deductions_base_paise=0,
            total_net_base_paise=0,
            validation_status="PENDING",
            is_locked=False,
            run_by=user_id,
            created_by=user_id,
            run_at=datetime.now(),
        )
        session.add(run)
        await session.commit()
        await session.refresh(run)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="CREATE",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=None,
            after_status="DRAFT",
            reason="Created payroll run",
        )

        # Trigger automatic initial validation
        await cls.validate_run(session, run.id)
        return run

    @classmethod
    async def list_run_employees(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        page: int = 1,
        limit: int = 50,
        search: Optional[str] = None,
        department: Optional[str] = None,
        validation_status: Optional[str] = None,
        sort_by: Optional[str] = None,
        sort_dir: Optional[str] = "asc",
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        await cls.get_run(session, run_id, company_id=company_id)
        stmt = (
            select(PayrollRunEmployee)
            .join(Employee, PayrollRunEmployee.employee_id == Employee.id)
            .where(PayrollRunEmployee.run_id == run_id)
        )

        if search:
            stmt = stmt.where(
                or_(
                    Employee.first_name.ilike(f"%{search}%"),
                    Employee.last_name.ilike(f"%{search}%"),
                    Employee.employee_id.ilike(f"%{search}%"),
                )
            )
        if department:
            stmt = stmt.where(Employee.department == department)
        if validation_status:
            stmt = stmt.where(PayrollRunEmployee.validation_status == validation_status.upper())

        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await session.execute(count_stmt)).scalar() or 0

        # Sorting
        order_col = PayrollRunEmployee.created_at
        if sort_by == "netPay":
            order_col = PayrollRunEmployee.net_pay_paise
        elif sort_by == "name":
            order_col = Employee.first_name

        if (sort_dir or "").lower() == "desc":
            stmt = stmt.order_by(desc(order_col))
        else:
            stmt = stmt.order_by(order_col)

        offset = max(0, (page - 1) * limit)
        stmt = stmt.offset(offset).limit(limit)

        result = await session.execute(stmt)
        items = result.scalars().all()

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
        }

    @classmethod
    async def get_run_employee(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        employee_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        from calendar import monthrange as _monthrange

        run = await cls.get_run(session, run_id, company_id=company_id)

        # 1. Load payroll period metadata
        period_obj = None
        if getattr(run, "period_id", None) is not None:
            period_obj = (
                await session.execute(
                    select(PayrollPeriod).where(PayrollPeriod.id == run.period_id).limit(1)
                )
            ).scalar_one_or_none()
        yr = int(getattr(run, "period_year", None) or (period_obj.period_year if period_obj else date.today().year))
        mo = int(getattr(run, "period_month", None) or (period_obj.period_month if period_obj else date.today().month))
        _, last_day = _monthrange(yr, mo)
        p_start = getattr(period_obj, "start_date", None) or date(yr, mo, 1)
        p_end = getattr(period_obj, "end_date", None) or date(yr, mo, last_day)
        period_name = (getattr(period_obj, "name", None) if period_obj else None) or f"{p_start.strftime('%B %Y')} Payroll"
        period_range = f"{p_start.strftime('%d %b %Y')} – {p_end.strftime('%d %b %Y')}"

        # 2. Load PayrollRunEmployee row (by employee_id or row id)
        stmt = (
            select(PayrollRunEmployee)
            .where(
                PayrollRunEmployee.run_id == run_id,
                or_(
                    PayrollRunEmployee.employee_id == employee_id,
                    PayrollRunEmployee.id == employee_id,
                ),
            )
            .limit(1)
        )
        item = (await session.execute(stmt)).scalars().first()

        # 3. Load Employee record
        emp_lookup_id = item.employee_id if item is not None else employee_id
        emp_stmt = select(Employee).where(
            Employee.id == emp_lookup_id,
            Employee.is_deleted == False,  # noqa: E712
        )
        if run.company_id is not None:
            emp_stmt = emp_stmt.where(Employee.company_id == run.company_id)
        emp = (await session.execute(emp_stmt.limit(1))).scalar_one_or_none()

        if item is None and emp is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Employee payroll record not found for this run.",
            )

        target_emp_id = emp.id if emp is not None else item.employee_id
        full_name = (
            f"{getattr(emp, 'first_name', '') or ''} {getattr(emp, 'last_name', '') or ''}".strip()
            or getattr(emp, "employee_id", None)
            or "Employee"
        ) if emp is not None else "Employee"
        raw_status = (getattr(emp, "employment_status", None) or getattr(emp, "status", None) or "") if emp is not None else ""
        employment_status = str(raw_status).replace("_", " ").title() if raw_status else "Active"
        joining_date_val = getattr(emp, "joining_date", None) if emp is not None else None
        joining_date_str = joining_date_val.isoformat() if joining_date_val is not None else None

        # 4. Attendance & payable days (defaults to 0 when unrecorded)
        working_days = float(getattr(item, "working_days", None) or getattr(item, "total_working_days", None) or 0) if item is not None else 0.0
        present_days = float(getattr(item, "present_days", None) or 0) if item is not None else 0.0
        absent_days = float(getattr(item, "absent_days", None) or 0) if item is not None else 0.0
        paid_leave_days = float(getattr(item, "paid_leave_days", None) or 0) if item is not None else 0.0
        lop_days = float(getattr(item, "lop_days", None) or 0) if item is not None else 0.0
        payable_days = float(getattr(item, "payable_days", None) or 0) if item is not None else 0.0
        attendance = {
            "working_days": working_days,
            "present_days": present_days,
            "absent_days": absent_days,
            "paid_leave_days": paid_leave_days,
            "lop_days": lop_days,
            "payable_days": payable_days,
        }

        # 5. Earnings & deductions breakdown (always arrays, never null)
        if item is not None:
            raw_earnings = getattr(item, "earnings_breakdown", None) or getattr(item, "earnings", None)
            raw_deductions = getattr(item, "deductions_breakdown", None) or getattr(item, "deductions", None)
            earnings = list(raw_earnings) if isinstance(raw_earnings, list) else []
            deductions = list(raw_deductions) if isinstance(raw_deductions, list) else []
            gross_paise = int(getattr(item, "gross_pay_paise", None) or getattr(item, "gross_earnings_paise", None) or 0)
            ded_paise = int(getattr(item, "total_deductions_paise", None) or getattr(item, "deductions_paise", None) or 0)
            net_paise = int(getattr(item, "net_pay_paise", None) or max(0, gross_paise - ded_paise))
            is_processed = True
        else:
            earnings = []
            deductions = []
            gross_paise = 0
            ded_paise = 0
            net_paise = 0
            is_processed = False

        # 6. Validation findings with separated blocking vs warning counts
        raw_issues = run.validation_errors if isinstance(run.validation_errors, list) else []
        emp_issues = [
            iss for iss in raw_issues
            if isinstance(iss, dict) and str(iss.get("employee_id") or "") == str(target_emp_id)
        ]
        blocking_errors_count = sum(
            1 for iss in emp_issues
            if str(iss.get("severity") or "").upper() in ("BLOCKING_ERROR", "ERROR", "BLOCKING")
        )
        warnings_count = sum(
            1 for iss in emp_issues
            if str(iss.get("severity") or "").upper() in ("WARNING", "WARN")
        )
        info_count = max(0, len(emp_issues) - blocking_errors_count - warnings_count)

        if item is not None and getattr(item, "validation_status", None):
            val_status = item.validation_status
        elif blocking_errors_count > 0:
            val_status = "ERROR"
        elif warnings_count > 0:
            val_status = "WARNING"
        else:
            val_status = "NOT_PROCESSED"

        val_msgs = (
            list(getattr(item, "validation_messages", None) or [])
            if item is not None and getattr(item, "validation_messages", None)
            else [iss.get("message") for iss in emp_issues if iss.get("message")]
        )

        return {
            "id": str(item.id) if item is not None else str(target_emp_id),
            "run_id": str(run.id),
            "run_status": run.status,
            "period_id": str(run.period_id) if getattr(run, "period_id", None) else None,
            "period_name": period_name,
            "payroll_period": period_range,
            "period_start": p_start.isoformat(),
            "period_end": p_end.isoformat(),
            "month": mo,
            "year": yr,
            "employee_id": str(target_emp_id),
            "employee_name": full_name,
            "employee_code": getattr(emp, "employee_id", None) if emp is not None else None,
            "department": getattr(emp, "department", None) if emp is not None else None,
            "designation": getattr(emp, "designation", None) if emp is not None else None,
            "employment_status": employment_status,
            "joining_date": joining_date_str,
            "is_processed": is_processed,
            "attendance": attendance,
            "working_days": working_days,
            "present_days": present_days,
            "absent_days": absent_days,
            "paid_leave_days": paid_leave_days,
            "lop_days": lop_days,
            "payable_days": payable_days,
            "earnings": earnings,
            "deductions": deductions,
            "gross_pay_paise": gross_paise,
            "total_deductions_paise": ded_paise,
            "net_pay_paise": net_paise,
            "gross_earnings": round(gross_paise / 100.0, 2),
            "total_deductions": round(ded_paise / 100.0, 2),
            "net_pay": round(net_paise / 100.0, 2),
            "validation_status": val_status,
            "validation_messages": val_msgs,
            "blocking_errors_count": blocking_errors_count,
            "warnings_count": warnings_count,
            "info_count": info_count,
            "validation_summary": {
                "blocking_errors_count": blocking_errors_count,
                "warnings_count": warnings_count,
                "info_count": info_count,
                "total_count": len(emp_issues),
            },
            "issues": emp_issues,
        }

    @staticmethod
    def maker_ids_for_run(run: PayrollRun) -> list[uuid.UUID]:
        """Every user who initiated or processed this run (the "makers")."""
        makers: list[uuid.UUID] = []
        for attr in ("created_by", "processed_by", "run_by"):
            value = getattr(run, attr, None)
            if value is None:
                continue
            try:
                parsed = value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
            except (ValueError, AttributeError, TypeError):
                continue
            if parsed not in makers:
                makers.append(parsed)
        return makers

    @classmethod
    async def _check_maker_checker(
        cls,
        session: AsyncSession,
        run: PayrollRun,
        user_id: Optional[uuid.UUID],
        user_role: Optional[str],
        action: str = "APPROVE",
    ) -> bool:
        """Enforce strict maker-checker (dual control) on a payroll run action.

        Raises ``ForbiddenException`` with code ``MAKER_CHECKER_VIOLATION`` (HTTP
        403) when the tenant's active ``StatutoryComplianceConfig`` enforces the
        policy and the acting user is also the user who created/processed the run.
        Returns ``True`` when dual control was exercised, ``False`` when the
        tenant has no active policy.
        """
        from app.api.payroll.permissions import enforce_maker_checker

        return await enforce_maker_checker(
            session,
            entity_type="PayrollRun",
            entity_id=run.id,
            company_id=run.company_id,
            maker_ids=cls.maker_ids_for_run(run),
            approver_id=user_id,
            actor_role=user_role,
            action=action,
            before_status=run.status,
        )

    @classmethod
    async def _get_locked_run(
        cls, session: AsyncSession, run_id: uuid.UUID, company_id: Optional[uuid.UUID] = None
    ) -> PayrollRun:
        stmt = (
            select(PayrollRun)
            .options(selectinload(PayrollRun.period))
            .where(PayrollRun.id == run_id)
            .with_for_update()
        )
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        run = (await session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        if not run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payroll run '{run_id}' not found.",
            )
        return run

    @classmethod
    async def submit_for_review(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        comments: Optional[str] = None,
    ) -> PayrollRun:
        """Transition a calculated run from PROCESSED to UNDER_REVIEW."""
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        PayrollRunStateMachine.assert_transition(run.status, "UNDER_REVIEW", context="submit for review")
        old_status = run.status
        run.status = "UNDER_REVIEW"
        if comments:
            run.comments = comments
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="SUBMIT_FOR_REVIEW",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="UNDER_REVIEW",
            reason="Payroll run submitted for review",
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def submit_for_approval(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        target_status: str = "PENDING_APPROVAL",
    ) -> PayrollRun:
        """Transition a calculated run from PROCESSED/UNDER_REVIEW to PENDING_APPROVAL/UNDER_REVIEW."""
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        clean_target = "UNDER_REVIEW" if str(target_status or "").upper() == "UNDER_REVIEW" else "PENDING_APPROVAL"
        PayrollRunStateMachine.assert_transition(run.status, clean_target, context="submit for approval")
        if run.validation_status == "BLOCKED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Resolve all blocking payroll validation errors before submitting for approval.",
            )
        old_status = run.status
        run.status = clean_target
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="SUBMIT_FOR_APPROVAL",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status=run.status,
            reason="Payroll run submitted for approval",
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def sync_run_payment_status(
        cls,
        session: AsyncSession,
        run_or_id: PayrollRun | uuid.UUID | None,
        *,
        paid_at: Optional[datetime] = None,
        actor_id: Optional[uuid.UUID] = None,
        actor_role: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> str:
        """Synchronize PayrollRun status (PAYMENT_PENDING / PARTIALLY_PAID / PAID) strictly from verified payslips."""
        if run_or_id is None:
            return ""
        run = (
            run_or_id
            if isinstance(run_or_id, PayrollRun)
            else (
                await session.execute(select(PayrollRun).where(PayrollRun.id == run_or_id))
            ).scalar_one_or_none()
        )
        if run is None:
            return ""
        old_status = run.status
        payslips = list(
            (await session.execute(select(Payslip).where(Payslip.payroll_run_id == run.id))).scalars().all()
        )
        payable_slips = [p for p in payslips if round_paise(as_decimal(p.net_pay or 0) * 100) > 0]
        if not payable_slips:
            all_settled = bool(payslips) and all(str(p.payment_status or "").upper() == "PAID" for p in payslips)
            if all_settled:
                run.status = "PAID"
                run.paid_at = paid_at or run.paid_at or datetime.now(UTC)
            if run.status != old_status and reason:
                await PayrollAuditService.log_event(
                    session=session,
                    entity_type="PayrollRun",
                    entity_id=run.id,
                    action="PAYMENT_STATUS_SYNC",
                    company_id=run.company_id,
                    actor_id=actor_id,
                    actor_role=actor_role,
                    before_status=old_status,
                    after_status=run.status,
                    reason=reason,
                )
            return run.status

        paid_count = sum(1 for p in payable_slips if str(p.payment_status or "").upper() == "PAID")
        if paid_count == len(payable_slips):
            run.status = "PAID"
            run.paid_at = paid_at or run.paid_at or datetime.now(UTC)
            for p in payslips:
                if round_paise(as_decimal(p.net_pay or 0) * 100) == 0:
                    p.payment_status = "PAID"
                    p.payment_date = run.paid_at.date()
        elif paid_count > 0:
            run.status = "PARTIALLY_PAID"
        else:
            if run.status in {"FINALIZED", "LOCKED"}:
                run.status = "PAYMENT_PENDING"

        if run.status != old_status and reason:
            await PayrollAuditService.log_event(
                session=session,
                entity_type="PayrollRun",
                entity_id=run.id,
                action="PAYMENT_STATUS_SYNC",
                company_id=run.company_id,
                actor_id=actor_id,
                actor_role=actor_role,
                before_status=old_status,
                after_status=run.status,
                reason=reason,
            )
        return run.status

    @classmethod
    async def mark_paid(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        *,
        payment_reference: Optional[str] = None,
        paid_amount_paise: Optional[int] = None,
        payment_date: Optional[date] = None,
        payment_mode: str = "NEFT",
        evidence_notes: Optional[str] = None,
        evidence_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        employee_payments: Optional[list[dict[str, Any]]] = None,
    ) -> PayrollRun:
        """Close or advance payroll disbursement ONLY after verified bank/batch payment reconciliation (P-01).

        Never marks a payroll run or payslips PAID on an unverified HTTP call.
        """
        from app.api.payroll.permissions import enforce_maker_checker

        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        if run.status not in PayrollRunStateMachine.PAYMENT_ELIGIBLE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Run must be FINALIZED/LOCKED (or PAYMENT_PENDING/PARTIALLY_PAID) before payment confirmation "
                    f"(current: {run.status})."
                ),
            )

        payslips = list(
            (await session.execute(select(Payslip).where(Payslip.payroll_run_id == run.id))).scalars().all()
        )
        if not payslips:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Payroll run has no payslips to disburse.")

        clean_idem = idempotency_key.strip() if isinstance(idempotency_key, str) and idempotency_key.strip() else None
        has_ppt_table = await _table_available(session, "payroll_payment_transactions")
        if clean_idem and has_ppt_table and run.company_id is not None:
            existing_tx = (
                await session.execute(
                    select(PayrollPaymentTransaction).where(
                        PayrollPaymentTransaction.company_id == run.company_id,
                        PayrollPaymentTransaction.idempotency_key == clean_idem,
                    )
                )
            ).scalars().first()
            if existing_tx is not None:
                if existing_tx.run_id != run.id:
                    raise HTTPException(status_code=409, detail="Idempotency-Key already used by another payroll run.")
                return run

        has_batch_table = await _table_available(session, "payment_batches")
        batch_paid_by_emp: dict[uuid.UUID, PaymentBatchItem] = {}
        if has_batch_table:
            paid_items = (
                await session.execute(
                    select(PaymentBatchItem)
                    .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                    .where(
                        PaymentBatch.run_id == run.id,
                        PaymentBatch.status.in_(("PAID", "PARTIAL", "RECONCILED")),
                        PaymentBatchItem.status.in_(("PAID", "SUCCESS")),
                    )
                )
            ).scalars().all()
            for it in paid_items:
                if it.utr_number or it.transaction_ref or it.payment_reference:
                    batch_paid_by_emp[it.employee_id] = it

        clean_ref = payment_reference.strip() if isinstance(payment_reference, str) and payment_reference.strip() else None
        clean_evidence = (
            evidence_notes.strip()
            if isinstance(evidence_notes, str) and evidence_notes.strip()
            else (evidence_url.strip() if isinstance(evidence_url, str) and evidence_url.strip() else None)
        )

        # Case 1: Reconcile strictly from verified PaymentBatch items when no manual payload is supplied
        if not clean_ref and not employee_payments:
            if not batch_paid_by_emp:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "Cannot mark payroll run as PAID without verified bank payment confirmation, "
                        "transaction reference/UTR, and employee-wise payment reconciliation."
                    ),
                )
            makers = list(dict.fromkeys(cls.maker_ids_for_run(run)))
            await enforce_maker_checker(
                session,
                entity_type="PayrollRun",
                entity_id=run.id,
                company_id=run.company_id,
                maker_ids=makers,
                approver_id=user_id,
                actor_role=user_role,
                action="PAYMENT_RECONCILE",
                before_status=run.status,
                reason="Reconcile payroll run from verified payment batch items",
            )
            now = datetime.now(UTC)
            eff_pdate = payment_date or now.date()
            for slip in payslips:
                paid_it = batch_paid_by_emp.get(slip.employee_id)
                if paid_it is None:
                    continue
                expected_slip_paise = round_paise(as_decimal(slip.net_pay or 0) * 100)
                if int(paid_it.amount_paise or 0) != expected_slip_paise:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Paid batch amount mismatch for employee {slip.employee_id}: expected {expected_slip_paise} paise, got {paid_it.amount_paise}.",
                    )
                slip.payment_status = "PAID"
                slip.payment_date = (paid_it.payment_date.date() if getattr(paid_it, "payment_date", None) else eff_pdate)
                slip.payment_reference = paid_it.utr_number or paid_it.transaction_ref or paid_it.payment_reference
            old_status = run.status
            new_status = await cls.sync_run_payment_status(session, run, paid_at=now)
            await PayrollAuditService.log_event(
                session=session,
                entity_type="PayrollRun",
                entity_id=run.id,
                action="PAYMENT_RECONCILED",
                company_id=run.company_id,
                actor_id=user_id,
                actor_role=user_role,
                before_status=old_status,
                after_status=new_status,
                reason=f"Verified payment reconciliation for {len(batch_paid_by_emp)} employee(s)",
            )
            await session.commit()
            await session.refresh(run)
            return run

        # Case 2: Authorized manual bank transfer reconciliation (P-01)
        if not clean_evidence:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Authorized manual bank reconciliation requires supporting evidence or verification notes.",
            )

        makers = list(dict.fromkeys(cls.maker_ids_for_run(run)))
        await enforce_maker_checker(
            session,
            entity_type="PayrollRun",
            entity_id=run.id,
            company_id=run.company_id,
            maker_ids=makers,
            approver_id=user_id,
            actor_role=user_role,
            action="MANUAL_PAYMENT_RECONCILE",
            before_status=run.status,
            reason=clean_evidence,
        )

        now = datetime.now(UTC)
        eff_pdate = payment_date or now.date()
        slips_by_emp = {p.employee_id: p for p in payslips}
        unpaid_payable_slips = [
            p for p in payslips
            if round_paise(as_decimal(p.net_pay or 0) * 100) > 0 and str(p.payment_status or "").upper() != "PAID"
        ]

        emp_tx_rows: list[dict[str, Any]] = []
        if employee_payments:
            for idx, entry in enumerate(employee_payments):
                try:
                    eid = uuid.UUID(str(entry.get("employee_id") or entry.get("employeeId")))
                except (ValueError, TypeError) as exc:
                    raise HTTPException(status_code=422, detail=f"Invalid employee_id at row {idx}.") from exc
                slip = slips_by_emp.get(eid)
                if slip is None:
                    raise HTTPException(status_code=404, detail=f"Payslip for employee '{eid}' not found in this run.")
                tx_ref = str(
                    entry.get("transaction_reference")
                    or entry.get("utr_number")
                    or entry.get("bank_utr")
                    or entry.get("payment_reference")
                    or clean_ref
                    or ""
                ).strip()
                if not tx_ref:
                    raise HTTPException(status_code=422, detail=f"Transaction reference/UTR is required for employee '{eid}'.")
                row_status = str(entry.get("status") or "PAID").strip().upper()
                expected_p = round_paise(as_decimal(slip.net_pay or 0) * 100)
                amt_p = entry.get("paid_amount_paise")
                if amt_p is None:
                    amt_p = entry.get("amount_paise")
                if amt_p is None and entry.get("amount") is not None:
                    amt_p = rupees_to_paise(entry["amount"])
                amt_p = int(amt_p) if amt_p is not None else expected_p
                if row_status == "PAID":
                    if str(slip.payment_status or "").upper() == "PAID":
                        raise HTTPException(status_code=409, detail=f"Duplicate payout blocked: payslip for '{eid}' is already PAID.")
                    if amt_p != expected_p:
                        raise HTTPException(
                            status_code=422,
                            detail=f"Payment amount mismatch for employee '{eid}': expected {expected_p} paise, got {amt_p}.",
                        )
                emp_tx_rows.append({
                    "slip": slip,
                    "expected_paise": expected_p,
                    "paid_paise": amt_p if row_status == "PAID" else 0,
                    "status": "PAID" if row_status == "PAID" else "FAILED",
                    "tx_ref": tx_ref,
                    "failure_reason": entry.get("failure_reason") or entry.get("error_message"),
                })
        else:
            if not clean_ref:
                raise HTTPException(status_code=422, detail="Payment transaction reference / UTR is required.")
            expected_total = sum(round_paise(as_decimal(p.net_pay or 0) * 100) for p in unpaid_payable_slips)
            if not unpaid_payable_slips:
                raise HTTPException(status_code=409, detail="All payable payslips in this run have already been marked PAID.")
            if paid_amount_paise is None or int(paid_amount_paise) != expected_total:
                raise HTTPException(
                    status_code=422,
                    detail=f"Verified payment amount mismatch: expected {expected_total} paise across {len(unpaid_payable_slips)} unpaid payslip(s), received {paid_amount_paise}.",
                )
            for p in unpaid_payable_slips:
                expected_p = round_paise(as_decimal(p.net_pay or 0) * 100)
                emp_tx_rows.append({
                    "slip": p,
                    "expected_paise": expected_p,
                    "paid_paise": expected_p,
                    "status": "PAID",
                    "tx_ref": clean_ref,
                    "failure_reason": None,
                })

        used_refs = {r["tx_ref"] for r in emp_tx_rows if r["status"] == "PAID" and r["tx_ref"]}
        if has_ppt_table and used_refs and run.company_id is not None:
            other_ref = (
                await session.execute(
                    select(PayrollPaymentTransaction).where(
                        PayrollPaymentTransaction.company_id == run.company_id,
                        bulk_membership(session, PayrollPaymentTransaction.transaction_reference, used_refs),
                        PayrollPaymentTransaction.run_id != run.id,
                        PayrollPaymentTransaction.status.in_(("VERIFIED", "PAID")),
                    )
                )
            ).scalars().first()
            if other_ref is not None:
                raise HTTPException(
                    status_code=409,
                    detail=f"Transaction reference '{other_ref.transaction_reference}' has already been reconciled to another disbursement.",
                )

        for row in emp_tx_rows:
            slip = row["slip"]
            if row["status"] == "PAID":
                slip.payment_status = "PAID"
                slip.payment_reference = row["tx_ref"]
                slip.payment_date = eff_pdate
            else:
                slip.payment_status = "FAILED"
                slip.payment_reference = row["tx_ref"]
                slip.payment_date = None

            if has_ppt_table and run.company_id is not None:
                per_row_idem = f"{clean_idem}:{slip.employee_id}" if clean_idem else None
                session.add(
                    PayrollPaymentTransaction(
                        id=uuid.uuid4(),
                        company_id=run.company_id,
                        entity_type="PAYROLL_RUN",
                        run_id=run.id,
                        payslip_id=slip.id,
                        employee_id=slip.employee_id,
                        payment_mode=(payment_mode or "NEFT").upper(),
                        idempotency_key=per_row_idem,
                        expected_amount_paise=row["expected_paise"],
                        paid_amount_paise=row["paid_paise"],
                        transaction_reference=row["tx_ref"],
                        utr_number=row["tx_ref"],
                        evidence_url=evidence_url,
                        evidence_notes=clean_evidence,
                        status="PAID" if row["status"] == "PAID" else "FAILED",
                        failure_reason=row["failure_reason"],
                        is_immutable=(row["status"] == "PAID"),
                        initiated_by=user_id,
                        initiated_at=now,
                        reconciled_by=user_id,
                        reconciled_at=now,
                        payment_date=eff_pdate,
                    )
                )

        old_status = run.status
        new_status = await cls.sync_run_payment_status(session, run, paid_at=now)

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="MANUAL_PAYMENT_RECONCILED",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status=new_status,
            reason=f"Authorized bank reconciliation ({clean_ref or 'batch'}): {clean_evidence}",
            extra_data={
                "payment_reference": clean_ref,
                "payment_mode": payment_mode,
                "paid_rows": sum(1 for r in emp_tx_rows if r["status"] == "PAID"),
                "failed_rows": sum(1 for r in emp_tx_rows if r["status"] == "FAILED"),
                "idempotency_key": clean_idem,
            },
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def lock_run(cls, session: AsyncSession, run_id: uuid.UUID, **kwargs) -> PayrollRun:
        kwargs["lock"] = True
        return await cls.finalize_run(session, run_id, **kwargs)

    @classmethod
    async def approve_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        comments: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        allow_legacy: bool = False,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        _ = allow_legacy  # Legacy bypass permanently removed (P-02)
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        PayrollRunStateMachine.assert_transition(run.status, "APPROVED", context="approve payroll run")
        if run.validation_status == "BLOCKED":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot approve a payroll run with unresolved blocking validation errors.",
            )

        # Enforce strict maker-checker (raises 403 MAKER_CHECKER_VIOLATION).
        await cls._check_maker_checker(session, run, user_id, user_role, action="APPROVE")

        old_status = run.status
        run.status = "APPROVED"
        run.approved_by = user_id
        run.approved_at = datetime.now(UTC)
        run.comments = comments

        audit_reason = comments or "Approved payroll run"

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="APPROVE",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="APPROVED",
            reason=audit_reason,
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def _lock_calculated_sources(cls, session: AsyncSession, run: PayrollRun) -> None:
        """Reconcile existing regular-payroll source snapshots before finalization.

        This is not a shared FnF reservation protocol. Missing or stale source
        evidence requires review; do not silently lock unrelated period inputs.
        Called while the caller holds the payroll run row lock.
        """
        def conflict(message: str) -> None:
            raise HTTPException(status_code=409, detail={
                "code": "PAYROLL_SOURCE_RECONCILIATION_REQUIRED",
                "message": message,
            })

        if run.company_id is None:
            conflict("Payroll run has no tenant; source reconciliation is required.")
        lines = list((await session.execute(
            select(PayrollRunEmployee).where(PayrollRunEmployee.run_id == run.id)
        )).scalars().all())
        if len(lines) != run.total_employees or not lines:
            conflict("Committed employee postings are missing or do not match run totals.")

        expected_vars: dict[uuid.UUID, tuple[uuid.UUID, dict]] = {}
        expected_arrears: dict[uuid.UUID, tuple[uuid.UUID, dict]] = {}
        for line in lines:
            if line.company_id != run.company_id:
                conflict("Employee posting belongs to a different tenant.")
            snapshot = line.applied_inputs_snapshot
            if not isinstance(snapshot, dict):
                conflict("Employee source snapshot is missing. Reconciliation is required.")
            for field, expected in (("arrears", expected_arrears), ("variable_inputs", expected_vars)):
                entries = snapshot.get(field)
                if not isinstance(entries, list):
                    conflict(f"Source snapshot {field} is missing or invalid.")
                for entry in entries:
                    if not isinstance(entry, dict) or type(entry.get("amount_paise")) is not int:
                        conflict(f"Invalid amount in {field} snapshot.")
                    try:
                        source_id = uuid.UUID(str(entry.get("id")))
                    except (ValueError, TypeError, AttributeError):
                        conflict(f"Invalid ID in {field} snapshot.")
                    if source_id in expected:
                        conflict(f"Duplicate source {source_id} in {field} snapshot.")
                    expected[source_id] = (line.employee_id, entry)

        # Check all arrears assigned to this run, including unexpected postings.
        # The calculation must have applied exactly its recorded arrear sources.
        if await _table_available(session, "arrear_ledgers"):
            arrear_stmt = select(ArrearLedger).where(
                or_(ArrearLedger.applied_run_id == run.id,
                    bulk_membership(session, ArrearLedger.id, list(expected_arrears))),
            ).order_by(ArrearLedger.id).with_for_update().execution_options(populate_existing=True)
            arrear_rows = list((await session.execute(arrear_stmt)).scalars().all())
            if {row.id for row in arrear_rows} != set(expected_arrears):
                conflict("Applied arrears differ from the committed calculation snapshot.")
            for row in arrear_rows:
                employee_id, entry = expected_arrears[row.id]
                if (row.company_id != run.company_id or row.employee_id != employee_id
                        or row.status != "APPLIED" or row.applied_run_id != run.id
                        or row.target_period_id != run.period_id
                        or row.amount_paise != entry["amount_paise"]):
                    conflict(f"Arrear {row.id} no longer matches this run's snapshot.")
        elif expected_arrears:
            conflict("Arrear ledger is unavailable.")

        if not expected_vars:
            return
        if run.period_id is None or not await _table_available(session, "variable_inputs"):
            conflict("Variable input source table or payroll period is unavailable.")
        var_stmt = select(VariableInput).where(
            bulk_membership(session, VariableInput.id, list(expected_vars)),
            VariableInput.company_id == run.company_id,
        ).order_by(VariableInput.id).with_for_update().execution_options(populate_existing=True)
        var_rows = list((await session.execute(var_stmt)).scalars().all())
        if {row.id for row in var_rows} != set(expected_vars):
            conflict("One or more variable inputs are missing or outside the tenant.")
        for row in var_rows:
            employee_id, entry = expected_vars[row.id]
            if (row.employee_id != employee_id or row.period_id != run.period_id
                    or row.status != "APPROVED" or row.is_locked
                    or row.amount_paise != entry["amount_paise"]
                    or str(row.type) != entry.get("type")
                    or str(row.approved_by or "") != str(entry.get("approved_by") or "")
                    or (row.approved_at.isoformat() if row.approved_at else None) != entry.get("approved_at")):
                conflict(f"Variable input {row.id} has changed or is already locked.")
        # Do not mutate any source until the complete set has passed validation.
        for row in var_rows:
            row.is_locked = True

    @classmethod
    async def finalize_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        notes: Optional[str] = None,
        lock: bool = True,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        legacy: bool = False,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        target_status = "FINALIZED" if legacy else "LOCKED"
        PayrollRunStateMachine.assert_transition(run.status, target_status, context="finalize payroll run")

        # Enforce strict maker-checker for finalization too.
        await cls._check_maker_checker(session, run, user_id, user_role, action="FINALIZE" if legacy else "LOCK")

        # Validate and lock only the sources in this run's committed snapshots.
        # No status change is made if any source cannot be reconciled.
        await cls._lock_calculated_sources(session, run)

        old_status = run.status
        run.status = target_status
        run.is_locked = True  # Finalized runs are strictly immutable (P-02)
        run.finalized_by = user_id
        run.finalized_at = datetime.now(UTC)
        run.notes = notes

        # Freeze PayrollRunEmployee rows in this finalized run
        await session.execute(
            update(PayrollRunEmployee)
            .where(PayrollRunEmployee.run_id == run.id)
            .values(status="FINALIZED")
        )

        # Synchronize authoritative FY YTD TDS on declarations strictly upon finalization
        # so unfinalized, rejected, or cancelled runs never pollute future TDS accumulation.
        if await _table_available(session, "employee_investment_declarations") and await _table_available(session, "payslips"):
            pay_dt = None
            if run.period_id is not None and await _table_available(session, "payroll_periods"):
                p_row = (
                    await session.execute(select(PayrollPeriod).where(PayrollPeriod.id == run.period_id))
                ).scalar_one_or_none()
                if p_row is not None:
                    pay_dt = p_row.payment_date or p_row.pay_date
            if pay_dt is None:
                pay_dt = date(run.period_year, run.period_month, 1)
            fy_label_fin = StatutoryService.financial_year_for_salary_payment(pay_dt)
            fy_s_yr = pay_dt.year if pay_dt.month >= 4 else pay_dt.year - 1
            fy_fin_pairs = [(m, fy_s_yr if m >= 4 else fy_s_yr + 1) for m in range(4, 13)] + [(m, fy_s_yr + 1) for m in range(1, 4)]
            run_emp_ids = list(
                (
                    await session.execute(
                        select(Payslip.employee_id).where(Payslip.payroll_run_id == run.id)
                    )
                ).scalars().all()
            )
            if run_emp_ids:
                fy_totals = (
                    await session.execute(
                        select(
                            Payslip.employee_id,
                            func.coalesce(func.sum(Payslip.tds), 0),
                        )
                        .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                        .where(
                            bulk_membership(session, Payslip.employee_id, run_emp_ids),
                            Payslip.company_id == run.company_id,
                            PayrollRun.status.in_(("FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")),
                            or_(PayrollRun.is_locked.is_(True), PayrollRun.finalized_at.is_not(None), Payslip.payment_status == "PAID"),
                            Payslip.payment_status.notin_(("CANCELLED", "VOID", "REVERSED")),
                            or_(*[and_(Payslip.period_month == m, Payslip.period_year == y) for m, y in fy_fin_pairs]),
                        )
                        .group_by(Payslip.employee_id)
                    )
                ).all()
                tds_map = {eid: int(as_decimal(tds_v or 0) * 100) for eid, tds_v in fy_totals}
                decl_fin_rows = (
                    await session.execute(
                        select(EmployeeInvestmentDeclaration).where(
                            bulk_membership(session, EmployeeInvestmentDeclaration.employee_id, run_emp_ids),
                            EmployeeInvestmentDeclaration.financial_year == fy_label_fin,
                        )
                    )
                ).scalars().all()
                for d_fin in decl_fin_rows:
                    if d_fin.employee_id in tds_map:
                        d_fin.ytd_tds_paise = tds_map[d_fin.employee_id]

        audit_reason = notes or "Finalized payroll run"

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="FINALIZE" if legacy else "LOCK",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status=run.status,
            reason=audit_reason,
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def reject_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        reason: str,
        comments: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        if run.is_locked or run.status in PayrollRunStateMachine.FINALIZED_STATUSES | {"PAYMENT_PENDING", "PARTIALLY_PAID", "PAID"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Finalized, locked, or disbursed runs cannot be rejected.",
            )
        PayrollRunStateMachine.assert_transition(run.status, "REJECTED", context="reject payroll run")

        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_run_reversal_not_required(session, run)
        old_status = run.status
        run.status = "REJECTED"
        run.rejected_by = user_id
        run.rejected_at = datetime.now(UTC)
        run.rejection_reason = reason
        run.comments = comments

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="REJECT",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REJECTED",
            reason=reason,
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def cancel_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        reason: Optional[str] = None,
    ) -> PayrollRun:
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        if run.status == "CANCELLED":
            return run
        PayrollRunStateMachine.assert_mutable(run.status, is_locked=bool(run.is_locked))
        PayrollRunStateMachine.assert_transition(run.status, "CANCELLED", context="cancel payroll run")

        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_run_reversal_not_required(session, run)
        old_status = run.status
        run.status = "CANCELLED"
        clean_reason = reason.strip() if isinstance(reason, str) and reason.strip() else "Payroll run cancelled"
        run.notes = clean_reason

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="CANCEL",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="CANCELLED",
            reason=clean_reason,
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def send_back_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        reason: Optional[str] = None,
        comments: Optional[str] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        if run.is_locked or run.status in PayrollRunStateMachine.FINALIZED_STATUSES | {"PAYMENT_PENDING", "PARTIALLY_PAID", "PAID"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Finalized, locked, or disbursed runs cannot be sent back.",
            )
        PayrollRunStateMachine.assert_transition(run.status, "DRAFT", context="send back payroll run")

        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_run_reversal_not_required(session, run)
        old_status = run.status
        run.status = "DRAFT"
        run.sent_back_by = user_id
        run.sent_back_at = datetime.now(UTC)
        run.sent_back_reason = reason
        run.comments = comments

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="SEND_BACK",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="DRAFT",
            reason=reason,
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def retry_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        stmt = select(PayrollRun).where(PayrollRun.id == run_id)
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        run = (await session.execute(stmt
            .with_for_update().execution_options(populate_existing=True))).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=404, detail="Payroll run not found.")
        if run.status != "FAILED" or run.is_locked:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Only an unlocked FAILED payroll run can be retried.",
            )
        old_status = run.status
        postings = await session.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id == run_id))
        slips = await session.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id == run_id))
        if postings or slips:
            raise HTTPException(status_code=409, detail="Failed run has committed financial postings; manual reconciliation is required before retry.")
        run.status = "VALIDATED"

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="RETRY",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="VALIDATED",
        )
        await session.commit()

        # Re-execute calculation engine
        try:
            return await cls.execute_run_calculation(
                session, run_id, user_id=user_id, user_role=user_role, company_id=company_id
            )
        except Exception as exc:
            logger.exception("recalculate_run failed for %s: %s", run_id, exc)
            try:
                await session.rollback()
                stuck = (
                    await session.execute(select(PayrollRun).where(PayrollRun.id == run_id).limit(1))
                ).scalar_one_or_none()
                if stuck is not None and stuck.status == "PROCESSING":
                    stuck.status = "FAILED"
                    stuck.processing_token = None
                    stuck.processing_lease_until = None
                    stuck.validation_notes = f"Recalculation failed: {str(exc)[:400]}"
                    await session.commit()
            except Exception as reset_exc:
                logger.error("Failed to reset stuck PROCESSING status for %s: %s", run_id, reset_exc)
            raise

    @classmethod
    async def mark_processing_failed(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        *,
        error_code: str = "PAYROLL_CALCULATION_FAILED",
        detail: str = "Payroll calculation failed before commit.",
        claim_token: uuid.UUID | None = None,
    ) -> bool:
        """Persist an actionable failure after rolling back uncommitted postings."""
        claim_token = claim_token or session.info.get("payroll_claim_token")
        await session.rollback()
        result = await session.execute(
            update(PayrollRun).where(
                PayrollRun.id == run_id,
                PayrollRun.status == "PROCESSING",
                PayrollRun.is_locked.is_(False),
                PayrollRun.processing_token == claim_token if claim_token else PayrollRun.processing_token.is_(None),
            ).values(
                status="FAILED",
                validation_status="ERROR",
                validation_errors=[{"code": error_code, "detail": detail}],
                validation_notes=detail[:400],
                processing_token=None,
                processing_lease_until=None,
            )
        )
        if result.rowcount == 1:
            run = await session.get(PayrollRun, run_id)
            await PayrollAuditService.log_event(
                session=session,
                entity_type="PayrollRun",
                entity_id=run_id,
                action="CALCULATION_FAILED",
                company_id=run.company_id if run else None,
                before_status="PROCESSING",
                after_status="FAILED",
                reason=detail[:500],
                extra_data={"error_code": error_code},
            )
        await session.commit()
        return result.rowcount == 1

    @classmethod
    async def delete_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, str]:
        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        PayrollRunStateMachine.assert_mutable(run.status, is_locked=bool(run.is_locked))
        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_run_reversal_not_required(session, run)
        await session.delete(run)
        await session.commit()
        return {"message": f"Payroll run {run_id} deleted successfully."}

    @classmethod
    async def get_current_run(
        cls,
        session: AsyncSession,
        *,
        company_id: uuid.UUID,
        period_id: Optional[uuid.UUID] = None,
    ) -> Optional[PayrollRun]:
        stmt = select(PayrollRun).where(
            PayrollRun.company_id == company_id,
            PayrollRun.status.notin_(("CANCELLED", "VOID")),
        )
        if period_id is not None:
            stmt = stmt.where(PayrollRun.period_id == period_id)
        stmt = stmt.order_by(desc(PayrollRun.period_year), desc(PayrollRun.period_month), desc(PayrollRun.created_at)).limit(1)
        return (await session.execute(stmt)).scalar_one_or_none()

    @classmethod
    async def reverse_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        *,
        reason: str,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        """Controlled reversal workflow for a finalized/locked run before disbursement."""
        from app.models.payroll_models import (
            PaymentBatch,
            PaymentBatchItem,
            PayrollCashPayment,
            PayrollChequePayment,
            PayrollFinancialReservation,
        )
        if not reason or len(reason.strip()) < 5:
            raise HTTPException(status_code=422, detail="Reversal reason must be at least 5 characters.")

        run = await cls._get_locked_run(session, run_id, company_id=company_id)
        old_status = str(run.status or "").upper()
        if old_status not in ("APPROVED", "FINALIZED", "LOCKED"):
            raise HTTPException(
                status_code=409,
                detail=f"Only APPROVED, FINALIZED, or LOCKED runs can be reversed (current: '{old_status}').",
            )

        # Ensure zero settled/cleared payouts exist before allowing reversal
        settled_batch = (
            await session.execute(
                select(PaymentBatchItem.id)
                .join(PaymentBatch, PaymentBatchItem.batch_id == PaymentBatch.id)
                .where(
                    PaymentBatch.run_id == run.id,
                    PaymentBatch.company_id == run.company_id,
                    PaymentBatchItem.status.in_(("PAID", "SUCCESS")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        settled_cheque = (
            await session.execute(
                select(PayrollChequePayment.id)
                .where(
                    PayrollChequePayment.payroll_run_id == run.id,
                    PayrollChequePayment.company_id == run.company_id,
                    PayrollChequePayment.status.in_(("ISSUED", "CLEARED")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        settled_cash = (
            await session.execute(
                select(PayrollCashPayment.id)
                .where(
                    PayrollCashPayment.payroll_run_id == run.id,
                    PayrollCashPayment.company_id == run.company_id,
                    PayrollCashPayment.status.in_(("PAID", "ACKNOWLEDGED", "RECONCILED")),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if settled_batch or settled_cheque or settled_cash:
            raise HTTPException(
                status_code=409,
                detail="Cannot reverse a payroll run that already has issued/paid disbursements.",
            )

        await cls._check_maker_checker(session, run, user_id, user_role, action="REVERSE")

        # Release financial reservations & unlock synced variable inputs for adjustment
        await session.execute(
            update(PayrollFinancialReservation)
            .where(PayrollFinancialReservation.payroll_run_id == run.id)
            .values(status="REVERSED")
        )
        if run.period_id is not None and await _table_available(session, "variable_inputs"):
            await session.execute(
                update(VariableInput)
                .where(VariableInput.period_id == run.period_id, VariableInput.company_id == run.company_id)
                .values(is_locked=False)
            )

        if await _table_available(session, "payroll_financial_reservations"):
            pass  # Reservations marked REVERSED above; accounting journal export computes dynamically from non-reversed runs.

        run.status = "REVERSED"
        run.is_locked = False
        run.notes = f"REVERSED: {reason.strip()}"
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="REVERSE",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="REVERSED",
            reason=reason.strip(),
        )
        await session.commit()
        await session.refresh(run)
        try:
            from app.core.redis_client import redis_client
            if run.company_id:
                await redis_client.delete(
                    f"ai_payroll:dashboard:{run.company_id}:{run.period_year:04d}-{run.period_month:02d}"
                )
        except Exception:
            pass
        return run

    @classmethod
    async def _evaluate_employee_eligibility(
        cls,
        *,
        emp: Employee,
        period_start: date,
        period_end: date,
        exit_row: Optional[EmployeeExit],
        fnf_settled: bool,
        has_paid_other_run: bool,
        has_pending_arrears: bool,
        has_approved_var_earnings: bool,
    ) -> tuple[bool, Optional[str], Optional[date], bool, bool]:
        """Determine payroll eligibility for an employee in [period_start, period_end] (P-07).

        Returns:
            (eligible, exclusion_code_or_reason, effective_exit_date, is_earnings_only_exited, is_suspended)
        """
        if bool(getattr(emp, "is_deleted", False)):
            return False, "EXCLUDED_DELETED", None, False, False

        status_u = str(getattr(emp, "status", "") or "").strip().upper()
        emp_status_u = str(getattr(emp, "employment_status", "") or "").strip().upper()
        is_active_flag = getattr(emp, "is_active", True)

        if status_u == "DRAFT" and is_active_flag is False:
            return False, "EXCLUDED_DRAFT_INACTIVE", None, False, False
        if status_u in {"ARCHIVED", "DELETED"}:
            return False, f"EXCLUDED_STATUS_{status_u}", None, False, False

        meta = getattr(emp, "onboarding_data", None) or getattr(emp, "role_metadata", None) or {}
        if isinstance(meta, dict) and meta.get("payroll_eligible") is False:
            return False, "EXCLUDED_BY_PAYROLL_POLICY", None, False, False

        if has_paid_other_run:
            return False, "EXCLUDED_DUPLICATE_PERIOD_PAYSLIP", None, False, False

        joining = getattr(emp, "joining_date", None)
        if joining is not None and joining > period_end:
            return False, "EXCLUDED_FUTURE_JOINER", None, False, False

        # Resolve exit/termination date from EmployeeExit record or deactivated_at
        eff_exit_date: Optional[date] = None
        if exit_row is not None and str(getattr(exit_row, "status", "") or "").upper() not in {"CANCELLED", "WITHDRAWN", "REJECTED"}:
            eff_exit_date = getattr(exit_row, "effective_date", None) or getattr(exit_row, "last_working_date", None)
        if eff_exit_date is None and getattr(emp, "deactivated_at", None) is not None and emp.is_deactivated:
            eff_exit_date = emp.deactivated_at.date()

        is_suspended = (status_u == "SUSPENDED" or emp_status_u == "SUSPENDED")

        # Employee ended prior to period_start or is exited/terminated with no worked period days
        ended_before_period = (eff_exit_date is not None and eff_exit_date < period_start)
        deactivated_no_exit_date = (eff_exit_date is None and emp.is_deactivated)

        if ended_before_period or deactivated_no_exit_date:
            if not fnf_settled and (has_pending_arrears or has_approved_var_earnings):
                # Exited/inactive employee with legitimate unpaid approved earnings -> earnings-only payout
                return True, None, eff_exit_date, True, is_suspended
            return False, "EXCLUDED_EXITED_BEFORE_PERIOD", eff_exit_date, False, is_suspended

        # Notice period / mid-month exit: still include for worked days if not already F&F settled for full salary
        if fnf_settled and eff_exit_date is not None and eff_exit_date <= period_end:
            if has_pending_arrears or has_approved_var_earnings:
                return True, None, eff_exit_date, True, is_suspended
            return False, "EXCLUDED_ROUTED_TO_FNF", eff_exit_date, False, is_suspended

        return True, None, eff_exit_date, False, is_suspended

    @classmethod
    async def validate_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        """Perform categorized pre-payroll checks across all eligible employees (P-09 / P-11 / P-12)."""
        from sqlalchemy import delete as sa_delete

        run = await cls.get_run(session, run_id, company_id=company_id)
        period_record = await session.get(PayrollPeriod, run.period_id) if run.period_id else None
        last_day = calendar.monthrange(run.period_year, run.period_month)[1]
        period_start = (
            period_record.start_date
            if period_record and period_record.start_date
            else date(run.period_year, run.period_month, 1)
        )
        period_end = (
            period_record.end_date
            if period_record and period_record.end_date
            else date(run.period_year, run.period_month, last_day)
        )

        # Load company & statutory config
        company_obj = await session.get(Company, run.company_id) if run.company_id else None
        tenant_cfg_stmt = select(StatutoryComplianceConfig).where(
            StatutoryComplianceConfig.is_active == True,  # noqa: E712
            StatutoryComplianceConfig.effective_from <= period_end,
        )
        if run.company_id:
            tenant_cfg_stmt = tenant_cfg_stmt.where(
                or_(
                    StatutoryComplianceConfig.company_id == run.company_id,
                    StatutoryComplianceConfig.company_id.is_(None),
                )
            ).order_by(
                case((StatutoryComplianceConfig.company_id == run.company_id, 1), else_=0).desc(),
                StatutoryComplianceConfig.effective_from.desc(),
                StatutoryComplianceConfig.created_at.desc(),
            )
        config_row = (await session.execute(tenant_cfg_stmt.limit(1))).scalar_one_or_none()
        config = config_row or StatutoryComplianceConfig()

        structured_issues: list[dict[str, Any]] = []

        # 1. Duplicate active payroll run check
        dup_stmt = select(PayrollRun).where(
            PayrollRun.company_id == run.company_id,
            PayrollRun.period_month == run.period_month,
            PayrollRun.period_year == run.period_year,
            PayrollRun.id != run.id,
            PayrollRun.status.notin_(("CANCELLED", "VOID", "REJECTED")),
        )
        if run.legal_entity_id is not None:
            dup_stmt = dup_stmt.where(PayrollRun.legal_entity_id == run.legal_entity_id)
        else:
            dup_stmt = dup_stmt.where(PayrollRun.legal_entity_id.is_(None))
        dup_run = (await session.execute(dup_stmt)).scalars().first()
        if dup_run is not None:
            structured_issues.append({
                "employee_id": None,
                "name": "Organization Payroll",
                "code": "DUPLICATE_PAYROLL_RUN",
                "severity": "BLOCKING_ERROR",
                "category": "GENERAL",
                "message": f"Another payroll run ({dup_run.run_number}, {dup_run.status}) already exists for {run.period_month:02d}/{run.period_year}.",
                "issues": ["Duplicate payroll run detected"],
            })

        # 2. Missing statutory configuration check
        if config_row is None and run.company_id is not None:
            structured_issues.append({
                "employee_id": None,
                "name": "Statutory Compliance",
                "code": "MISSING_STATUTORY_CONFIG",
                "severity": "BLOCKING_ERROR",
                "category": "STATUTORY",
                "message": "No active statutory compliance configuration found for this organization.",
                "issues": ["Missing statutory configuration"],
            })

        # 3. Bulk preload employees + dependencies (zero N+1 queries)
        emp_stmt = (
            select(Employee)
            .options(selectinload(Employee.bank_accounts))
            .where(Employee.is_deleted == False)  # noqa: E712
        )
        if run.company_id:
            emp_stmt = emp_stmt.where(Employee.company_id == run.company_id)
        if run.legal_entity_id:
            emp_stmt = emp_stmt.where(Employee.legal_entity_id == run.legal_entity_id)
        employees = list((await session.execute(emp_stmt)).scalars().all())
        emp_ids = [e.id for e in employees]

        comps_by_emp: dict[uuid.UUID, list[Compensation]] = {}
        sals_by_emp: dict[uuid.UUID, list[SalaryStructure]] = {}
        exits_by_emp: dict[uuid.UUID, EmployeeExit] = {}
        fnf_settled_emps: set[uuid.UUID] = set()
        paid_other_emps: set[uuid.UUID] = set()
        var_by_emp: dict[uuid.UUID, list[VariableInput]] = {}
        arrear_emps: set[uuid.UUID] = set()
        val_branches_by_id: dict[uuid.UUID, Branch] = {}
        val_entities_by_id: dict[uuid.UUID, LegalEntity] = {}
        val_state_rules_by_code: dict[str, StateStatutoryRule] = {}
        val_transfers_by_emp: dict[uuid.UUID, Any] = {}
        val_form11_by_emp: dict[uuid.UUID, Any] = {}
        val_iw_by_emp: dict[uuid.UUID, Any] = {}
        val_hw_by_emp: dict[uuid.UUID, list[Any]] = {}

        if emp_ids:
            (
                val_branches_by_id,
                val_entities_by_id,
                val_state_rules_by_code,
                val_transfers_by_emp,
            ) = await load_branches_entities_and_rules(
                session,
                company_id=run.company_id,
                employees=employees,
                period_start=period_start,
                period_end=period_end,
                table_available_fn=_table_available,
            )
            val_form11_by_emp, val_iw_by_emp, val_hw_by_emp = await load_pf_profiles_bulk(
                session,
                company_id=run.company_id,
                employee_ids=emp_ids,
                table_available_fn=_table_available,
            )
            for c in (await session.execute(
                select(Compensation).where(
                    bulk_membership(session, Compensation.employee_id, emp_ids),
                    Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
                )
            )).scalars().all():
                comps_by_emp.setdefault(c.employee_id, []).append(c)

            for s in (await session.execute(
                select(SalaryStructure).where(
                    bulk_membership(session, SalaryStructure.employee_id, emp_ids),
                    SalaryStructure.is_active == True,  # noqa: E712
                ).order_by(desc(SalaryStructure.effective_from), desc(SalaryStructure.created_at))
            )).scalars().all():
                sals_by_emp.setdefault(s.employee_id, []).append(s)

            if await _table_available(session, "employee_exits"):
                for ex in (await session.execute(
                    select(EmployeeExit).where(
                        bulk_membership(session, EmployeeExit.employee_id, emp_ids),
                        EmployeeExit.is_deleted == False,  # noqa: E712
                    ).order_by(desc(EmployeeExit.created_at))
                )).scalars().all():
                    if ex.employee_id not in exits_by_emp:
                        exits_by_emp[ex.employee_id] = ex

            if await _table_available(session, "full_and_final_settlements"):
                for fid in (await session.execute(
                    select(FullAndFinalSettlement.employee_id).where(
                        bulk_membership(session, FullAndFinalSettlement.employee_id, emp_ids),
                        FullAndFinalSettlement.status.in_(("FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED")),
                    )
                )).scalars().all():
                    fnf_settled_emps.add(fid)

            for p_emp_id in (await session.execute(
                select(Payslip.employee_id)
                .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                .where(
                    bulk_membership(session, Payslip.employee_id, emp_ids),
                    Payslip.payroll_run_id != run.id,
                    Payslip.period_month == run.period_month,
                    Payslip.period_year == run.period_year,
                    PayrollRun.status.notin_(("CANCELLED", "VOID", "REJECTED")),
                    or_(Payslip.payment_status == "PAID", PayrollRun.is_locked.is_(True)),
                )
            )).scalars().all():
                paid_other_emps.add(p_emp_id)

            if run.period_id is not None and await _table_available(session, "variable_inputs"):
                v_stmt = select(VariableInput).where(
                    bulk_membership(session, VariableInput.employee_id, emp_ids),
                    VariableInput.period_id == run.period_id,
                )
                if run.company_id is not None:
                    v_stmt = v_stmt.where(VariableInput.company_id == run.company_id)
                for vi in (await session.execute(v_stmt)).scalars().all():
                    var_by_emp.setdefault(vi.employee_id, []).append(vi)

            for a in await ArrearService.pending_for_run(session, run):
                arrear_emps.add(a.employee_id)

        # Build eligibility context & bulk attendance snapshot
        eligibility_map: dict[uuid.UUID, tuple[bool, Optional[str], Optional[date], bool, bool]] = {}
        eligible_ids: list[uuid.UUID] = []
        joining_dates: dict[uuid.UUID, Optional[date]] = {}
        exit_dates: dict[uuid.UUID, Optional[date]] = {}
        suspensions: dict[uuid.UUID, bool] = {}

        for emp in employees:
            emp_vars = var_by_emp.get(emp.id, [])
            has_app_var = any(str(v.status).upper() == "APPROVED" and int(v.amount_paise or 0) > 0 for v in emp_vars)
            elig = await cls._evaluate_employee_eligibility(
                emp=emp,
                period_start=period_start,
                period_end=period_end,
                exit_row=exits_by_emp.get(emp.id),
                fnf_settled=(emp.id in fnf_settled_emps),
                has_paid_other_run=(emp.id in paid_other_emps),
                has_pending_arrears=(emp.id in arrear_emps),
                has_approved_var_earnings=has_app_var,
            )
            eligibility_map[emp.id] = elig
            if elig[0]:
                eligible_ids.append(emp.id)
                joining_dates[emp.id] = getattr(emp, "joining_date", None)
                exit_dates[emp.id] = elig[2]
                suspensions[emp.id] = elig[4]

        att_bulk = await AttendanceIntegrationService.resolve_period_attendance_bulk(
            session,
            company_id=run.company_id,
            employee_ids=eligible_ids,
            period_month=run.period_month,
            period_year=run.period_year,
            period_start=period_start,
            period_end=period_end,
            joining_dates=joining_dates,
            exit_dates=exit_dates,
            suspension_flags=suspensions,
            config=config,
            company_hr_settings=(getattr(company_obj, "hr_settings", None) if company_obj else None),
        )

        # Preserve manually RESOLVED exceptions in DB so resolved attendance/warning overrides stick
        resolved_keys: set[tuple[Optional[uuid.UUID], str]] = set()
        has_pve_table = await _table_available(session, "payroll_validation_exceptions")
        if has_pve_table:
            existing_resolved = (
                await session.execute(
                    select(PayrollValidationException).where(
                        PayrollValidationException.run_id == run.id,
                        PayrollValidationException.status.in_(("RESOLVED", "IGNORED")),
                    )
                )
            ).scalars().all()
            for r_ex in existing_resolved:
                resolved_keys.add((r_ex.employee_id, r_ex.code))
            await session.execute(
                sa_delete(PayrollValidationException).where(
                    PayrollValidationException.run_id == run.id,
                    PayrollValidationException.status == "OPEN",
                )
            )

        require_attendance = bool(getattr(config, "require_attendance_for_payroll", False))
        new_pve_rows: list[PayrollValidationException] = []

        def _add_issue(
            *,
            emp: Optional[Employee],
            code: str,
            severity: str,
            category: str,
            message: str,
            details: Optional[dict[str, Any]] = None,
        ) -> None:
            eid = emp.id if emp else None
            # Allow manually RESOLVED warnings / attendance override (never bypasses BLOCKING_ERROR for missing salary structure, duplicate run, or statutory compliance blockers!)
            if (eid, code) in resolved_keys and code not in {
                "MISSING_SALARY_STRUCTURE",
                "DUPLICATE_PAYROLL_RUN",
                "INVALID_SALARY_COMPONENT",
                "NEGATIVE_NET_PAY",
                "STATUTORY_PT_COMPLIANCE_BLOCKED",
                "STATUTORY_LWF_COMPLIANCE_BLOCKED",
                "IW_COMPLIANCE_BLOCKED",
                "HIGHER_PENSION_AUTHORIZATION_BLOCKED",
                "PF_FORM11_EVIDENCE_BLOCKED",
            }:
                return
            emp_full_name = (
                f"{getattr(emp, 'first_name', '') or ''} {getattr(emp, 'last_name', '') or ''}".strip()
                or getattr(emp, "employee_id", None)
                or "Employee"
            ) if emp else category
            sev_upper = str(severity or "INFORMATION").strip().upper()
            if sev_upper in ("ERROR", "BLOCKING", "BLOCKING_ERROR"):
                sev_norm = "BLOCKING_ERROR"
                sev_level = "ERROR"
            elif sev_upper in ("WARN", "WARNING"):
                sev_norm = "WARNING"
                sev_level = "WARNING"
            else:
                sev_norm = "INFORMATION"
                sev_level = "INFO"
            structured_issues.append({
                "employee_id": str(eid) if eid else None,
                "name": emp_full_name,
                "employee_name": emp_full_name if emp else None,
                "code": code,
                "severity": sev_norm,
                "severity_level": sev_level,
                "category": category,
                "message": message,
                "issues": [message],
                **(details or {}),
            })
            if has_pve_table and run.company_id is not None:
                new_pve_rows.append(
                    PayrollValidationException(
                        id=uuid.uuid4(),
                        company_id=run.company_id,
                        run_id=run.id,
                        period_id=run.period_id,
                        employee_id=eid,
                        code=code,
                        severity=severity,
                        category=category,
                        message=message,
                        details_json=details or {},
                        status="OPEN",
                    )
                )

        # If organization-level issues already exist, persist them too
        for top_issue in list(structured_issues):
            if has_pve_table and run.company_id is not None:
                new_pve_rows.append(
                    PayrollValidationException(
                        id=uuid.uuid4(),
                        company_id=run.company_id,
                        run_id=run.id,
                        period_id=run.period_id,
                        employee_id=None,
                        code=top_issue["code"],
                        severity=top_issue["severity"],
                        category=top_issue["category"],
                        message=top_issue["message"],
                        details_json={},
                        status="OPEN",
                    )
                )

        for emp in employees:
            elig = eligibility_map[emp.id]
            if not elig[0]:
                _add_issue(
                    emp=emp,
                    code=str(elig[1] or "EMPLOYEE_EXCLUDED"),
                    severity="INFORMATION",
                    category="ELIGIBILITY",
                    message=f"{emp.first_name} {emp.last_name} excluded from period payroll ({elig[1]}).".strip(),
                )
                continue

            is_earnings_only = elig[3]
            emp_comps = comps_by_emp.get(emp.id, [])
            emp_sals = [s for s in sals_by_emp.get(emp.id, []) if s.effective_from <= period_end]
            comp_segments = CompensationService.resolve_period_compensation_segments(emp_comps, period_start, period_end)

            if not is_earnings_only and not comp_segments and not emp_sals:
                _add_issue(
                    emp=emp,
                    code="MISSING_SALARY_STRUCTURE",
                    severity="BLOCKING_ERROR",
                    category="COMPENSATION",
                    message=f"{emp.first_name} {emp.last_name} has no active Compensation or Salary Structure for this period.",
                )
            elif comp_segments:
                for seg_comp, _, _, _ in comp_segments:
                    b_p = int(seg_comp.basic_monthly_paise or 0)
                    h_p = int(seg_comp.hra_monthly_paise or 0)
                    s_p = int(seg_comp.special_allowance_monthly_paise or 0)
                    c_p = int(seg_comp.ctc_annual_paise or 0)
                    if min(b_p, h_p, s_p, c_p) < 0 or (c_p > 0 and (b_p + h_p + s_p) > (c_p // 12) + 12):
                        _add_issue(
                            emp=emp,
                            code="INVALID_SALARY_COMPONENT",
                            severity="BLOCKING_ERROR",
                            category="COMPENSATION",
                            message=f"{emp.first_name} {emp.last_name} has invalid compensation component breakup exceeding CTC.",
                        )
                        break

            # Future scheduled compensation informational notice
            if any(c.effective_date > period_end for c in emp_comps):
                _add_issue(
                    emp=emp,
                    code="SCHEDULED_COMPENSATION_FUTURE",
                    severity="INFORMATION",
                    category="COMPENSATION",
                    message=f"{emp.first_name} {emp.last_name} has a future-effective salary revision scheduled after {period_end}.",
                )

            att_snap = att_bulk.get(emp.id, {})
            if not is_earnings_only and not att_snap.get("has_attendance_data", False):
                _add_issue(
                    emp=emp,
                    code="MISSING_ATTENDANCE_POLICY_WARNING",
                    severity="WARNING",
                    category="ATTENDANCE",
                    message=(
                        f"No attendance recorded for {run.period_month:02d}/{run.period_year} — "
                        "salary calculated with 0 payable days (₹0.00)."
                    ),
                )

            if not getattr(emp, "pan_number", None):
                _add_issue(
                    emp=emp,
                    code="MISSING_PAN",
                    severity="WARNING",
                    category="STATUTORY",
                    message=f"{emp.first_name} {emp.last_name} is missing a PAN number.",
                )

            if not emp.bank_accounts and not getattr(emp, "bank_account_number", None):
                _add_issue(
                    emp=emp,
                    code="MISSING_BANK_ACCOUNT",
                    severity="WARNING",
                    category="BANKING",
                    message=f"{emp.first_name} {emp.last_name} has no primary bank account configured.",
                )

            if str(getattr(run, "country_code", None) or "IN").upper() == "IN":
                v_state, v_branch = resolve_state_and_branch_for_employee(
                    emp=emp,
                    branches_by_id=val_branches_by_id,
                    entities_by_id=val_entities_by_id,
                    transfers_by_emp=val_transfers_by_emp,
                    config=config,
                )
                v_rule = val_state_rules_by_code.get(v_state)
                v_monthly_gross = (
                    comp_monthly_fixed_gross_paise(comp_segments[-1][0])
                    if comp_segments
                    else (int(as_decimal(getattr(emp_sals[0], "gross_salary", 0) or 0) * 100) if emp_sals else 0)
                )
                v_fy_start = run.period_year if run.period_month >= 4 else run.period_year - 1
                v_fy_pairs = [(m, v_fy_start if m >= 4 else v_fy_start + 1) for m in range(4, 13)] + [(m, v_fy_start + 1) for m in range(1, 4)]
                v_hy_pairs, _, _ = half_year_pairs_for_period(run.period_month, run.period_year)
                v_has_salary = bool(comp_segments or emp_sals)
                v_est_annual = (
                    project_income_over_cycle_pairs(
                        emp_comps=emp_comps,
                        current_month_gross_paise=v_monthly_gross,
                        current_recurring_monthly_paise=v_monthly_gross,
                        one_time_paise=0,
                        all_pairs=v_fy_pairs,
                        current_pair=(run.period_month, run.period_year),
                        prior_actual_gross_paise=0,
                        has_prior_history=False,
                        joining_date=joining_dates.get(emp.id),
                        exit_date=exit_dates.get(emp.id),
                    )
                    if v_has_salary
                    else None
                )
                v_est_hy = (
                    project_income_over_cycle_pairs(
                        emp_comps=emp_comps,
                        current_month_gross_paise=v_monthly_gross,
                        current_recurring_monthly_paise=v_monthly_gross,
                        one_time_paise=0,
                        all_pairs=v_hy_pairs,
                        current_pair=(run.period_month, run.period_year),
                        prior_actual_gross_paise=0,
                        has_prior_history=False,
                        joining_date=joining_dates.get(emp.id),
                        exit_date=exit_dates.get(emp.id),
                    )
                    if v_has_salary
                    else None
                )
                v_municipality = (
                    getattr(v_branch, "municipality_code", None)
                    or getattr(v_branch, "city", None)
                    or getattr(emp, "municipality_code", None)
                    or getattr(emp, "work_location", None)
                )
                try:
                    pt_val_res = StatutoryService.calculate_pt(
                        gross_monthly_paise=v_monthly_gross,
                        state=v_state,
                        month=run.period_month,
                        gender=getattr(emp, "gender", None),
                        rule=v_rule,
                        effective_date=period_start,
                        municipality=v_municipality,
                        annual_salary_paise=v_est_annual,
                        half_yearly_income_paise=v_est_hy,
                        date_of_birth=getattr(emp, "date_of_birth", None),
                        is_pwd=bool(getattr(emp, "is_pwd", False)),
                        disability_percent=getattr(emp, "disability_percent", None),
                        pwd_certificate_ref=getattr(emp, "pwd_certificate_ref", None),
                        pwd_exemption_status=getattr(emp, "pwd_exemption_status", None),
                        pwd_exemption_valid_from=getattr(emp, "pwd_exemption_valid_from", None),
                        pwd_exemption_valid_to=getattr(emp, "pwd_exemption_valid_to", None),
                        require_verified_pwd=True,
                        is_armed_forces_exempt=bool(getattr(emp, "is_armed_forces_exempt", False)),
                        is_exit_month=bool(exit_dates.get(emp.id) and period_start <= exit_dates[emp.id] <= period_end),
                    )
                    if bool(getattr(emp, "is_pwd", False)) and pt_val_res.get("pwd_validation_issue"):
                        _add_issue(
                            emp=emp,
                            code="PWD_EXEMPTION_EVIDENCE_REVIEW_REQUIRED",
                            severity="WARNING",
                            category="STATUTORY",
                            message=(
                                f"{emp.first_name} {emp.last_name} is marked PwD but PT exemption could not be applied: "
                                f"{pt_val_res['pwd_validation_issue']}"
                            ),
                        )
                except ValueError as pt_exc:
                    _add_issue(
                        emp=emp,
                        code="STATUTORY_PT_COMPLIANCE_BLOCKED",
                        severity="BLOCKING_ERROR",
                        category="STATUTORY",
                        message=f"PT compliance review required ({v_state}): {pt_exc}",
                    )
                try:
                    StatutoryService.calculate_lwf(
                        gross_monthly_paise=v_monthly_gross,
                        state=v_state,
                        month=run.period_month,
                        rule=v_rule,
                        effective_date=period_start,
                        establishment_type=getattr(v_branch, "establishment_type", None) or getattr(emp, "establishment_type", None),
                        establishment_employee_count=getattr(v_branch, "establishment_employee_count", None),
                        sub_territory=getattr(v_branch, "sub_territory", None),
                        employee_category=getattr(emp, "employee_lwf_category", None),
                        is_apprentice=bool(getattr(emp, "is_apprentice", False)),
                        is_part_time=bool(getattr(emp, "is_part_time", False)),
                    )
                except ValueError as lwf_exc:
                    _add_issue(
                        emp=emp,
                        code="STATUTORY_LWF_COMPLIANCE_BLOCKED",
                        severity="BLOCKING_ERROR",
                        category="STATUTORY",
                        message=f"LWF compliance review required ({v_state}): {lwf_exc}",
                    )

                if bool(getattr(config, "pf_enabled", True)):
                    f11_check = evaluate_form11_membership(
                        form11=val_form11_by_emp.get(emp.id),
                        current_basic_paise=v_monthly_gross,
                        age=None,
                        is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
                        pf_membership_active=bool(getattr(emp, "pf_membership_active", True)),
                        is_eps_eligible=bool(getattr(emp, "is_eps_eligible", True)),
                        is_international_worker=bool(getattr(emp, "is_international_worker", False)),
                        uan_number=getattr(emp, "uan_number", None),
                        joining_date=getattr(emp, "joining_date", None),
                        period_start=period_start,
                    )
                    if f11_check["blocking_codes"]:
                        _add_issue(
                            emp=emp,
                            code="PF_FORM11_EVIDENCE_BLOCKED",
                            severity="BLOCKING_ERROR",
                            category="STATUTORY",
                            message=f"PF Form 11 compliance review required: {', '.join(f11_check['blocking_codes'])}",
                        )
                    elif bool(getattr(config, "require_form11_for_payroll", False)) and not f11_check["has_form11"]:
                        _add_issue(
                            emp=emp,
                            code="PF_FORM11_EVIDENCE_BLOCKED",
                            severity="BLOCKING_ERROR",
                            category="STATUTORY",
                            message=f"{emp.first_name} {emp.last_name} is missing mandatory verified Form 11 declaration.",
                        )
                    if bool(getattr(emp, "is_international_worker", False)):
                        iw_check = evaluate_international_worker_pf(
                            is_international_worker=True,
                            iw_profile=val_iw_by_emp.get(emp.id),
                            period_start=period_start,
                        )
                        if iw_check["blocking_codes"]:
                            _add_issue(
                                emp=emp,
                                code="IW_COMPLIANCE_BLOCKED",
                                severity="BLOCKING_ERROR",
                                category="STATUTORY",
                                message=f"International Worker PF/SSA compliance review required: {', '.join(iw_check['blocking_codes'])}",
                            )
                    if bool(getattr(emp, "eps_higher_wage_opted", False)):
                        hw_check = evaluate_higher_pension_authorizations(
                            emp_pf_higher_opted=bool(getattr(emp, "pf_higher_wage_opted", False)),
                            emp_eps_higher_opted=True,
                            authorizations=val_hw_by_emp.get(emp.id, []),
                            period_start=period_start,
                        )
                        if hw_check["blocking_codes"]:
                            _add_issue(
                                emp=emp,
                                code="HIGHER_PENSION_AUTHORIZATION_BLOCKED",
                                severity="BLOCKING_ERROR",
                                category="STATUTORY",
                                message=f"Higher pension EPS requires approved EPFO joint option: {', '.join(hw_check['blocking_codes'])}",
                            )

            # Variable input warnings & deduction checks (P-06 / P-11)
            for vi in var_by_emp.get(emp.id, []):
                vi_status = str(vi.status or "").upper()
                vi_type = str(vi.type or "").lower()
                if vi_status in {"PENDING", "REJECTED", "CANCELLED"}:
                    _add_issue(
                        emp=emp,
                        code="UNAPPROVED_VARIABLE_INPUT_EXCLUDED",
                        severity="WARNING",
                        category="DEDUCTION" if "deduct" in vi_type or "recover" in vi_type else "COMPENSATION",
                        message=f"Variable input '{vi.description or vi.type}' ({vi_status}) will be excluded until APPROVED.",
                    )
                elif vi_status == "APPROVED" and int(vi.amount_paise or 0) < 0:
                    _add_issue(
                        emp=emp,
                        code="UNAUTHORIZED_DEDUCTION",
                        severity="BLOCKING_ERROR",
                        category="DEDUCTION",
                        message=f"Negative amount ({vi.amount_paise} paise) on approved variable input is invalid.",
                    )

        if new_pve_rows:
            session.add_all(new_pve_rows)

        blocking_count = sum(1 for iss in structured_issues if iss["severity"] == "BLOCKING_ERROR")
        warning_count = sum(1 for iss in structured_issues if iss["severity"] == "WARNING")
        info_count = sum(1 for iss in structured_issues if iss["severity"] == "INFORMATION")
        employees_affected = len({str(iss["employee_id"]) for iss in structured_issues if iss.get("employee_id")})

        run.validation_status = "BLOCKED" if blocking_count > 0 else ("WARNING" if warning_count > 0 else "VALID")
        run.validation_errors = structured_issues
        if run.status in ("DRAFT", "REJECTED", "FAILED") and blocking_count == 0:
            PayrollRunStateMachine.assert_transition(run.status, "VALIDATED", context="validate payroll run")
            run.status = "VALIDATED"
        elif run.status == "VALIDATED" and blocking_count > 0:
            run.status = "DRAFT"

        await session.commit()

        return {
            "run_id": str(run_id),
            "run_status": run.status,
            "validation_status": run.validation_status,
            "has_blocking_errors": blocking_count > 0,
            "errors_count": blocking_count,
            "blocking_errors_count": blocking_count,
            "warnings_count": warning_count,
            "info_count": info_count,
            "employees_affected": employees_affected,
            "affected_employees_count": employees_affected,
            "total_employees": len(employees),
            "eligible_employees": len(eligible_ids),
            "issues_count": len(structured_issues),
            "issues": structured_issues,
        }

    @classmethod
    async def list_run_exceptions(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        *,
        company_id: Optional[uuid.UUID] = None,
        severity: Optional[str] = None,
        status_filter: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        run = await cls.get_run(session, run_id, company_id=company_id)
        if not await _table_available(session, "payroll_validation_exceptions"):
            items = run.validation_errors if isinstance(run.validation_errors, list) else []
            return items
        stmt = select(PayrollValidationException).where(PayrollValidationException.run_id == run.id)
        if severity:
            stmt = stmt.where(PayrollValidationException.severity == severity.upper())
        if status_filter:
            stmt = stmt.where(PayrollValidationException.status == status_filter.upper())
        rows = (await session.execute(stmt.order_by(PayrollValidationException.created_at))).scalars().all()
        if not rows and isinstance(run.validation_errors, list):
            return run.validation_errors
        return [
            {
                "id": str(r.id),
                "run_id": str(r.run_id),
                "employee_id": str(r.employee_id) if r.employee_id else None,
                "code": r.code,
                "severity": r.severity,
                "category": r.category,
                "message": r.message,
                "status": r.status,
                "details": r.details_json or {},
                "resolution_note": r.resolution_note,
                "resolved_at": r.resolved_at.isoformat() if r.resolved_at else None,
            }
            for r in rows
        ]

    @classmethod
    async def resolve_run_exception(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        exception_id: uuid.UUID,
        *,
        company_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        action: str = "RESOLVED",
        resolution_note: str = "Resolved by payroll operator",
    ) -> dict[str, Any]:
        run = await cls.get_run(session, run_id, company_id=company_id)
        PayrollRunStateMachine.assert_mutable(run.status, is_locked=bool(run.is_locked))
        if not await _table_available(session, "payroll_validation_exceptions"):
            raise HTTPException(status_code=404, detail="Validation exception store not initialized.")
        ex = (
            await session.execute(
                select(PayrollValidationException).where(
                    PayrollValidationException.id == exception_id,
                    PayrollValidationException.run_id == run.id,
                )
            )
        ).scalar_one_or_none()
        if ex is None:
            raise HTTPException(status_code=404, detail="Payroll validation exception not found.")
        if ex.code in {"MISSING_SALARY_STRUCTURE", "DUPLICATE_PAYROLL_RUN", "INVALID_SALARY_COMPONENT", "NEGATIVE_NET_PAY"}:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Critical blocking error '{ex.code}' must be fixed at the source data before revalidating.",
            )
        clean_action = str(action or "RESOLVED").strip().upper()
        if clean_action not in {"RESOLVED", "IGNORED", "ACKNOWLEDGED"}:
            raise HTTPException(status_code=422, detail="action must be RESOLVED, ACKNOWLEDGED, or IGNORED.")
        ex.status = clean_action
        ex.resolved_by = user_id
        ex.resolved_at = datetime.now(UTC)
        ex.resolution_note = resolution_note
        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollValidationException",
            entity_id=ex.id,
            action=f"EXCEPTION_{clean_action}",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status="OPEN",
            after_status=clean_action,
            reason=resolution_note,
        )
        await session.commit()
        return await cls.validate_run(session, run.id, company_id=company_id)

    @classmethod
    async def revalidate_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        return await cls.validate_run(session, run_id, company_id=company_id)

    @classmethod
    async def recalculate_run(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
    ) -> PayrollRun:
        """Reset uncommitted calculation artifacts and re-run payroll calculation atomically."""
        from sqlalchemy import delete as sa_delete
        from app.models.payroll_models import PaymentBatch

        stmt = select(PayrollRun).where(PayrollRun.id == run_id)
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        run = (
            await session.execute(stmt.with_for_update().execution_options(populate_existing=True))
        ).scalar_one_or_none()
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payroll run not found.")

        PayrollRunStateMachine.assert_mutable(run.status, is_locked=bool(run.is_locked))
        if run.status in ("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "CANCELLED", "VOID"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot recalculate payroll run in '{run.status}' state.",
            )
        if run.status == "PROCESSING":
            now_utc = datetime.now(timezone.utc)
            lease_until = getattr(run, "processing_lease_until", None)
            if lease_until is not None and lease_until.tzinfo is None:
                lease_until = lease_until.replace(tzinfo=timezone.utc)
            updated_at = getattr(run, "updated_at", None)
            if updated_at is not None and updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            stale_by_heartbeat = updated_at is not None and (now_utc - updated_at) > timedelta(minutes=10)
            if lease_until is not None and lease_until > now_utc and not stale_by_heartbeat:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Payroll run is currently processing; wait for completion before recalculating.",
                )
            logger.warning(
                "Recovering stale PROCESSING payroll run %s (lease_until=%s, updated_at=%s)",
                run.id,
                lease_until,
                updated_at,
            )
            run.processing_token = None
            run.processing_lease_until = None

        from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
        await FinancialReconciliationService.assert_run_reversal_not_required(session, run)
        active_batches = (
            await session.scalar(
                select(func.count(PaymentBatch.id)).where(
                    PaymentBatch.run_id == run_id,
                    PaymentBatch.status != "REJECTED",
                )
            )
        ) or 0
        paid_slips = (
            await session.scalar(
                select(func.count(Payslip.id)).where(
                    Payslip.payroll_run_id == run_id,
                    Payslip.payment_status == "PAID",
                )
            )
        ) or 0
        if active_batches or paid_slips:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot recalculate a run with paid payslips or active payment batches.",
            )

        old_status = run.status

        # Roll back ArrearLedger entries applied by this uncommitted run so they re-apply cleanly.
        arrear_rows = (
            await session.execute(
                select(ArrearLedger).where(ArrearLedger.applied_run_id == run_id)
            )
        ).scalars().all()
        for arrear in arrear_rows:
            arrear.status = "PENDING"
            arrear.applied_run_id = None
            arrear.applied_at = None

        # Roll back deducted advance/loan EMIs for employees in this run if safe to re-evaluate.
        run_emp_ids = list(
            (
                await session.execute(
                    select(PayrollRunEmployee.employee_id).where(PayrollRunEmployee.run_id == run_id)
                )
            )
            .scalars()
            .all()
        )
        if run_emp_ids:
            loan_stmt = select(AdvanceLoan).where(bulk_membership(session, AdvanceLoan.employee_id, run_emp_ids))
            if run.company_id is not None:
                loan_stmt = loan_stmt.where(
                    or_(AdvanceLoan.company_id == run.company_id, AdvanceLoan.company_id.is_(None))
                )
            loans = list((await session.execute(loan_stmt.with_for_update())).scalars().all())
            for loan in loans:
                inst = (
                    await session.execute(
                        select(AdvanceLoanInstallment).where(
                            AdvanceLoanInstallment.loan_id == loan.id,
                            AdvanceLoanInstallment.period_month == run.period_month,
                            AdvanceLoanInstallment.period_year == run.period_year,
                            AdvanceLoanInstallment.status == "DEDUCTED",
                        )
                    )
                ).scalar_one_or_none()
                if inst is not None:
                    from app.services.payroll.legacy_balance_guard import assert_loan_unowned
                    if inst.fnf_settlement_id is not None:
                        raise HTTPException(status_code=409, detail="FnF installment requires authorized reversal.")
                    await assert_loan_unowned(session, run.company_id, loan)
                    inst.status = "PENDING"
                    loan.outstanding_balance = as_decimal(loan.outstanding_balance) + as_decimal(inst.emi_amount)
                    loan.installments_paid = max(0, int(loan.installments_paid or 0) - 1)
                    if loan.status == "CLOSED":
                        loan.status = "ACTIVE"

        # Clear provisional employee lines & unpaid payslips so re-calculation starts clean.
        await session.execute(sa_delete(Payslip).where(Payslip.payroll_run_id == run_id))
        await session.execute(sa_delete(PayrollRunEmployee).where(PayrollRunEmployee.run_id == run_id))

        run.status = "VALIDATED"
        run.total_employees = 0
        run.total_gross_paise = 0
        run.total_deductions_paise = 0
        run.total_net_paise = 0
        run.total_gross_base_paise = 0
        run.total_deductions_base_paise = 0
        run.total_net_base_paise = 0
        run.total_gross = Decimal("0.00")
        run.total_deductions = Decimal("0.00")
        run.total_net = Decimal("0.00")

        await PayrollAuditService.log_event(
            session=session,
            entity_type="PayrollRun",
            entity_id=run.id,
            action="RECALCULATE",
            company_id=run.company_id,
            actor_id=user_id,
            actor_role=user_role,
            before_status=old_status,
            after_status="VALIDATED",
            reason="Reset provisional payroll postings for recalculation",
        )
        await session.commit()

        try:
            return await cls.execute_run_calculation(
                session, run_id, user_id=user_id, user_role=user_role, company_id=company_id
            )
        except Exception as exc:
            logger.exception("recalculate_run failed for %s: %s", run_id, exc)
            try:
                await session.rollback()
                stuck = (
                    await session.execute(select(PayrollRun).where(PayrollRun.id == run_id).limit(1))
                ).scalar_one_or_none()
                if stuck is not None and stuck.status == "PROCESSING":
                    stuck.status = "FAILED"
                    stuck.processing_token = None
                    stuck.processing_lease_until = None
                    stuck.validation_notes = f"Recalculation failed: {str(exc)[:400]}"
                    await session.commit()
            except Exception as reset_exc:
                logger.error("Failed to reset stuck PROCESSING status for %s: %s", run_id, reset_exc)
            raise

    @classmethod
    async def _advance_deduction_for_employee(
        cls, session: AsyncSession, run: PayrollRun, employee_id: uuid.UUID,
    ) -> int:
        """Return and consume the current period's pending advance/loan EMI.

        Installments are created lazily for active loans so a loan does not need
        a separate payroll-specific setup step.  DEDUCTED rows are never charged
        again on a retry, and the loan balance/installment counter is updated in
        the same transaction as the payslip.
        """
        loans_by_emp_cached = session.info.get("_payroll_preloaded_loans")
        inst_by_loan_cached = session.info.get("_payroll_preloaded_installments")
        if loans_by_emp_cached is not None:
            loans = list(loans_by_emp_cached.get(employee_id, []))
        else:
            loan_stmt = select(AdvanceLoan).where(
                AdvanceLoan.employee_id == employee_id,
                AdvanceLoan.status == "ACTIVE",
            ).with_for_update()
            if run.company_id is not None:
                loan_stmt = loan_stmt.where(
                    or_(AdvanceLoan.company_id == run.company_id, AdvanceLoan.company_id.is_(None))
                )
            loans = list((await session.execute(loan_stmt)).scalars().all())
        current = (run.period_year, run.period_month)
        total_paise = 0
        from app.services.payroll.legacy_balance_guard import assert_loan_unowned
        for loan in loans:
            await assert_loan_unowned(session, run.company_id, loan)
            if current < (loan.start_from_year, loan.start_from_month):
                continue
            if inst_by_loan_cached is not None:
                installment = inst_by_loan_cached.get(loan.id)
            else:
                installment = (await session.execute(
                    select(AdvanceLoanInstallment).where(
                        AdvanceLoanInstallment.loan_id == loan.id,
                        AdvanceLoanInstallment.period_month == run.period_month,
                        AdvanceLoanInstallment.period_year == run.period_year,
                    )
                )).scalar_one_or_none()
            if installment is not None and str(installment.status).upper() == "DEDUCTED":
                continue
            if installment is not None and (installment.fnf_settlement_id is not None or
                    str(installment.status).upper() not in {"PENDING", "FAILED"}):
                raise ValueError("Existing loan installment requires financial reconciliation")
            outstanding = as_decimal(loan.outstanding_balance)
            if outstanding == 0:
                continue
            from app.services.payroll.loan_schedule import installment_amount
            amount = installment_amount(outstanding, loan.emi_amount, loan.installments_paid,
                loan.total_installments, scheduled=installment.emi_amount if installment is not None else None)
            balance_after = max(Decimal("0"), outstanding - amount)
            if installment is None:
                installment = AdvanceLoanInstallment(
                    id=uuid.uuid4(), loan_id=loan.id,
                    period_month=run.period_month, period_year=run.period_year,
                    emi_amount=amount, balance_after=balance_after, status="PENDING",
                )
                session.add(installment)
                if inst_by_loan_cached is not None:
                    inst_by_loan_cached[loan.id] = installment
            installment.emi_amount = amount
            installment.balance_after = balance_after
            installment.status = "DEDUCTED"
            loan.outstanding_balance = balance_after
            loan.installments_paid = int(loan.installments_paid or 0) + 1
            if balance_after == 0:
                loan.status = "CLOSED"
            total_paise += round_paise(amount * 100)
        return total_paise

    @classmethod
    async def resolve_employee_statutory_state(
        cls, session: AsyncSession, employee: Employee, *, fallback_state: str | None = None,
    ) -> dict[str, Any]:
        """Resolve PT/LWF jurisdiction from branch, then legal entity, then legacy fields."""
        branch = await session.get(Branch, employee.branch_id) if employee.branch_id else None
        if branch is not None and branch.company_id == employee.company_id and branch.state_code:
            return {
                "state_code": StatutoryService._state_code(branch.state_code), "state_source": "BRANCH",
                "branch_id": str(branch.id), "legal_entity_id": str(branch.legal_entity_id),
            }
        entity = await session.get(LegalEntity, employee.legal_entity_id) if employee.legal_entity_id else None
        if entity is not None and entity.company_id == employee.company_id and entity.state_code:
            return {
                "state_code": StatutoryService._state_code(entity.state_code), "state_source": "LEGAL_ENTITY",
                "branch_id": str(branch.id) if branch else None, "legal_entity_id": str(entity.id),
            }
        legacy = (
            getattr(employee, "state_code", None) or getattr(employee, "state", None) or
            getattr(employee, "branch", None) or getattr(employee, "work_location", None) or
            fallback_state or "MAHARASHTRA"
        )
        return {
            "state_code": StatutoryService._state_code(legacy), "state_source": "EMPLOYEE_FALLBACK",
            "branch_id": str(branch.id) if branch else None,
            "legal_entity_id": str(entity.id) if entity else None,
        }

    @classmethod
    async def execute_run_calculation(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        *,
        allow_completed: bool = False,
    ) -> PayrollRun:
        """Run one token-fenced, atomic financial transaction after a durable claim."""
        session.info.pop("payroll_claim_token", None)
        session.info.pop("_payroll_preloaded_loans", None)
        session.info.pop("_payroll_preloaded_installments", None)
        try:
            return await cls._execute_run_calculation(
                session, run_id, user_id, user_role, company_id,
                allow_completed=allow_completed,
            )
        except Exception:
            token = session.info.get("payroll_claim_token")
            if token is not None:
                try:
                    await cls.mark_processing_failed(session, run_id, claim_token=token)
                except Exception:
                    # A dead connection leaves the durable lease for the reaper.
                    logger.exception("Could not persist payroll calculation failure for %s", run_id)
            raise
        finally:
            session.info.pop("payroll_claim_token", None)
            session.info.pop("_payroll_preloaded_loans", None)
            session.info.pop("_payroll_preloaded_installments", None)

    @classmethod
    async def _lock_processing_claim(cls, session, run_id, token, company_id=None):
        stmt = select(PayrollRun).where(PayrollRun.id == run_id).with_for_update()
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        run = (await session.execute(stmt.execution_options(populate_existing=True))).scalar_one_or_none()
        if run is None or run.status != "PROCESSING" or run.is_locked or run.processing_token != token:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Payroll processing ownership changed; this worker cannot post.")
        # Hold this row lock until every employee, loan, arrear, payslip and run
        # total has committed. SKIP LOCKED recovery never steals an active writer.
        return run

    @classmethod
    async def verify_committed_run(cls, session, run):
        """A delivered task may acknowledge completed payroll only after reconciling it."""
        entries = list((await session.execute(select(PayrollRunEmployee).where(
            PayrollRunEmployee.run_id == run.id,
            PayrollRunEmployee.company_id == run.company_id,
        ))).scalars().all())
        slips = list((await session.execute(select(Payslip).where(
            Payslip.payroll_run_id == run.id, Payslip.company_id == run.company_id,
        ))).scalars().all())
        by_employee = {slip.employee_id: slip for slip in slips}
        expected = (run.total_gross_paise, run.total_deductions_paise, run.total_net_paise)
        actual = tuple(sum(int(getattr(row, field)) for row in entries) for field in (
            "gross_earnings_paise", "total_deductions_paise", "net_pay_paise",
        ))
        valid = len(entries) == len(slips) == run.total_employees and actual == expected
        for entry in entries:
            slip = by_employee.get(entry.employee_id)
            amounts = (entry.gross_earnings_paise, entry.total_deductions_paise, entry.net_pay_paise)
            valid = valid and slip is not None and amounts[0] - amounts[1] == amounts[2]
            if slip is not None:
                valid = valid and amounts == tuple(round_paise(as_decimal(getattr(slip, field)) * 100)
                    for field in ("gross_earnings", "total_deductions", "net_pay"))
        if not valid:
            raise HTTPException(status_code=409, detail="Committed payroll postings do not reconcile; manual review is required.")
        return run

    @classmethod
    async def recover_abandoned_runs(cls, session, *, company_id=None, now=None, limit=100):
        """Fail abandoned claims for explicit retry; never replay external effects.

        Expired leases are recoverable only when no calculation holds the run
        row lock. Legacy PROCESSING rows require a 15-minute updated_at grace.
        """
        now = now or datetime.now(UTC)
        stmt = select(PayrollRun).where(
            PayrollRun.status == "PROCESSING", PayrollRun.is_locked.is_(False),
            or_(PayrollRun.processing_lease_until <= now,
                and_(PayrollRun.processing_lease_until.is_(None), PayrollRun.updated_at <= now - timedelta(minutes=15))),
        ).order_by(PayrollRun.id).limit(limit).with_for_update(skip_locked=True)
        if company_id is not None:
            stmt = stmt.where(PayrollRun.company_id == company_id)
        runs = list((await session.execute(stmt.execution_options(populate_existing=True))).scalars().all())
        recovered = []
        for run in runs:
            # Partial committed financial records must never be recalculated.
            postings = await session.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id == run.id))
            slips = await session.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id == run.id))
            code = "ABANDONED_CLAIM_HAS_POSTINGS" if postings or slips else "PROCESSING_CLAIM_EXPIRED"
            run.status = "FAILED"
            run.validation_status = "ERROR"
            run.validation_errors = [{"code": code, "detail": "Processing owner lost; review inputs and explicitly retry."}]
            session.add(PayrollAuditLog(
                entity_type="PayrollRun", entity_id=run.id, company_id=run.company_id,
                action="PROCESSING_ABANDONED", old_status="PROCESSING", new_status="FAILED",
                reason="Expired processing lease recovered after obtaining the run row lock.",
                extra_data={"claim_token": str(run.processing_token), "error_code": code},
            ))
            run.processing_token = None
            run.processing_lease_until = None
            recovered.append(str(run.id))
        await session.commit()
        return recovered

    @classmethod
    async def _execute_run_calculation(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
        user_role: Optional[str] = None,
        company_id: Optional[uuid.UUID] = None,
        *,
        allow_completed: bool = False,
    ) -> PayrollRun:
        """Core Payroll Calculation Engine in integer paise.

        ``user_id`` (when supplied) is recorded as ``processed_by`` so strict
        maker-checker can prove the approver is not the user who processed the
        run.  Runs triggered by the async worker keep whatever attribution they
        already have.
        """
        # A conditional update is the database-backed processing claim. It
        # permits only one worker/request to transition VALIDATED -> PROCESSING.
        token = uuid.uuid4()
        claim = update(PayrollRun).where(
            PayrollRun.id == run_id,
            PayrollRun.status == "VALIDATED",
            PayrollRun.is_locked.is_(False),
        )
        if company_id is not None:
            claim = claim.where(PayrollRun.company_id == company_id)
        claim = claim.values(
            status="PROCESSING",
            processing_token=token,
            processing_lease_until=datetime.now(UTC) + timedelta(minutes=15),
            **({
                "processed_by": user_id,
                "created_by": func.coalesce(PayrollRun.created_by, user_id),
            } if user_id is not None else {}),
        )
        claimed = await session.execute(claim)
        if claimed.rowcount != 1:
            run = await cls.get_run(session, run_id, company_id=company_id)
            if allow_completed and run.status in {
                "PROCESSED", "UNDER_REVIEW", "PENDING_APPROVAL",
                "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING",
                "PARTIALLY_PAID", "PAID",
            }:
                return await cls.verify_committed_run(session, run)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run must be VALIDATED before processing (current: {run.status}).",
            )
        session.info["payroll_claim_token"] = token
        claimed_run = await cls.get_run(session, run_id, company_id=company_id)
        session.add(PayrollAuditLog(
            entity_type="PayrollRun", entity_id=run_id, company_id=claimed_run.company_id,
            action="PROCESSING_CLAIMED", old_status="VALIDATED", new_status="PROCESSING",
            extra_data={"claim_token": str(token)},
        ))
        await session.commit()
        run = await cls._lock_processing_claim(session, run_id, token, company_id)
        if str(getattr(run, "validation_status", "") or "").upper() == "BLOCKED":
            await cls.mark_processing_failed(
                session,
                run_id,
                error_code="VALIDATION_BLOCKED",
                detail="Payroll run has unresolved blocking validation errors; run validate before processing.",
                claim_token=token,
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Payroll run has unresolved blocking validation errors.",
            )

        period_record = await session.get(PayrollPeriod, run.period_id) if run.period_id else None
        last_day = calendar.monthrange(run.period_year, run.period_month)[1]
        period_start = (
            period_record.start_date
            if period_record and period_record.start_date
            else date(run.period_year, run.period_month, 1)
        )
        period_end = (
            period_record.end_date
            if period_record and period_record.end_date
            else date(run.period_year, run.period_month, last_day)
        )
        # Select the most specific active config effective during this payroll
        # period (matching validate_run's effective_from <= period_end lookup).
        cfg_stmt = select(StatutoryComplianceConfig).where(StatutoryComplianceConfig.is_active == True)
        cfg_stmt = cfg_stmt.where(StatutoryComplianceConfig.effective_from <= period_end)
        if run.company_id:
            cfg_stmt = cfg_stmt.where(
                or_(
                    StatutoryComplianceConfig.company_id == run.company_id,
                    StatutoryComplianceConfig.company_id.is_(None),
                )
            )
            cfg_stmt = cfg_stmt.order_by(
                case((StatutoryComplianceConfig.company_id == run.company_id, 1), else_=0).desc(),
                StatutoryComplianceConfig.effective_from.desc(),
                StatutoryComplianceConfig.created_at.desc(),
                StatutoryComplianceConfig.id.desc(),
            )
        else:
            cfg_stmt = cfg_stmt.order_by(
                StatutoryComplianceConfig.effective_from.desc(),
                StatutoryComplianceConfig.created_at.desc(),
                StatutoryComplianceConfig.id.desc(),
            )
        config = (await session.execute(cfg_stmt.limit(1))).scalar_one_or_none() or StatutoryComplianceConfig()
        company_obj = await session.get(Company, run.company_id) if run.company_id else None

        calendar_days = Decimal(str((period_end - period_start).days + 1))
        lop_basis = str(getattr(config, "lop_basis", "CALENDAR_DAYS") or "CALENDAR_DAYS").upper()
        if lop_basis not in {"CALENDAR_DAYS", "FIXED_30", "SCHEDULED_WORKING_DAYS"}:
            await cls.mark_processing_failed(
                session,
                run_id,
                error_code="INVALID_LOP_BASIS",
                detail=f"Unsupported configured LOP basis '{lop_basis}'.",
                claim_token=token,
            )
            raise HTTPException(
                status_code=422,
                detail=f"Unsupported configured LOP basis '{lop_basis}'.",
            )

        # Shared tenant/month lock must precede source-row claims and posting reads.
        from app.services.payroll.salary_ownership_service import SalaryOwnershipService
        labelled_month = date(run.period_year, run.period_month, 1)
        try:
            await SalaryOwnershipService.acquire(session, company_id=run.company_id,
                start=period_start, end=period_end, labelled_month=labelled_month)
            from app.services.payroll.legacy_salary_guard import guard_v2_against_legacy
            await guard_v2_against_legacy(session, company_id=run.company_id,
                start=period_start, end=period_end, labelled_month=labelled_month)
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") in {"SALARY_OWNERSHIP_BUSY", "LEGACY_SALARY_RECONCILIATION_REQUIRED"}:
                await cls.mark_processing_failed(session, run_id, claim_token=token,
                    error_code=exc.detail["code"], detail=exc.detail["message"])
            raise

        # Fetch all non-deleted candidate employees (bank_accounts eagerly loaded so
        # downstream validation/disbursement never triggers async lazy-loads).
        emp_stmt = (
            select(Employee)
            .options(selectinload(Employee.bank_accounts))
            .where(Employee.is_deleted == False)  # noqa: E712
        )
        if run.company_id:
            emp_stmt = emp_stmt.where(Employee.company_id == run.company_id)
        if run.legal_entity_id:
            emp_stmt = emp_stmt.where(Employee.legal_entity_id == run.legal_entity_id)
        employees = list((await session.execute(emp_stmt)).scalars().all())
        all_emp_ids = [e.id for e in employees]

        component_stmt = select(PayComponent).where(PayComponent.is_active == True)  # noqa: E712
        if run.company_id:
            component_stmt = component_stmt.where(
                or_(PayComponent.company_id == run.company_id, PayComponent.company_id.is_(None))
            )
        pay_components = list((await session.execute(component_stmt)).scalars().all())

        pending_arrears = await ArrearService.pending_for_run(session, run, claim=True)
        arrears_by_employee: dict[uuid.UUID, list[ArrearLedger]] = {}
        for arrear in pending_arrears:
            arrears_by_employee.setdefault(arrear.employee_id, []).append(arrear)

        # Bulk-preload eligibility, exits, F&F settled exclusions, duplicate paid slips,
        # variable inputs (strictly APPROVED & unlocked), compensation versions & salary structures.
        comps_by_emp: dict[uuid.UUID, list[Compensation]] = {}
        sals_by_emp: dict[uuid.UUID, list[SalaryStructure]] = {}
        exits_by_emp: dict[uuid.UUID, EmployeeExit] = {}
        fnf_settled_emps: set[uuid.UUID] = set()
        paid_other_emps: set[uuid.UUID] = set()
        approved_vars_by_emp: dict[uuid.UUID, list[VariableInput]] = {}

        if all_emp_ids:
            comp_q = select(Compensation).where(
                bulk_membership(session, Compensation.employee_id, all_emp_ids),
                Compensation.status.in_(("ACTIVE", "SCHEDULED", "SUPERSEDED")),
            )
            if run.company_id is not None:
                comp_q = comp_q.where(
                    or_(Compensation.company_id == run.company_id, Compensation.company_id.is_(None))
                )
            for c in (await session.execute(comp_q)).scalars().all():
                comps_by_emp.setdefault(c.employee_id, []).append(c)

            sal_q = (
                select(SalaryStructure)
                .where(
                    bulk_membership(session, SalaryStructure.employee_id, all_emp_ids),
                    SalaryStructure.is_active == True,  # noqa: E712
                )
                .order_by(desc(SalaryStructure.effective_from), desc(SalaryStructure.created_at))
            )
            for s in (await session.execute(sal_q)).scalars().all():
                sals_by_emp.setdefault(s.employee_id, []).append(s)

            if await _table_available(session, "employee_exits"):
                for ex in (await session.execute(
                    select(EmployeeExit).where(
                        bulk_membership(session, EmployeeExit.employee_id, all_emp_ids),
                        EmployeeExit.is_deleted == False,  # noqa: E712
                    ).order_by(desc(EmployeeExit.created_at))
                )).scalars().all():
                    if ex.employee_id not in exits_by_emp:
                        exits_by_emp[ex.employee_id] = ex

            if await _table_available(session, "full_and_final_settlements"):
                for fid in (await session.execute(
                    select(FullAndFinalSettlement.employee_id).where(
                        bulk_membership(session, FullAndFinalSettlement.employee_id, all_emp_ids),
                        FullAndFinalSettlement.status.in_(
                            ("FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED")
                        ),
                    )
                )).scalars().all():
                    fnf_settled_emps.add(fid)

            for p_emp_id in (await session.execute(
                select(Payslip.employee_id)
                .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                .where(
                    bulk_membership(session, Payslip.employee_id, all_emp_ids),
                    Payslip.payroll_run_id != run.id,
                    Payslip.period_month == run.period_month,
                    Payslip.period_year == run.period_year,
                    PayrollRun.status.notin_(("CANCELLED", "VOID", "REJECTED")),
                    or_(Payslip.payment_status == "PAID", PayrollRun.is_locked.is_(True)),
                )
            )).scalars().all():
                paid_other_emps.add(p_emp_id)

            if run.period_id is not None and await _table_available(session, "variable_inputs"):
                # P-06: strictly APPROVED & unlocked inputs matching period and tenant.
                v_stmt = select(VariableInput).where(
                    bulk_membership(session, VariableInput.employee_id, all_emp_ids),
                    VariableInput.period_id == run.period_id,
                    VariableInput.status == "APPROVED",
                    VariableInput.is_locked == False,  # noqa: E712
                )
                v_stmt = v_stmt.where(VariableInput.company_id == run.company_id).order_by(VariableInput.id).with_for_update().execution_options(populate_existing=True)
                for vi in (await session.execute(v_stmt)).scalars().all():
                    approved_vars_by_emp.setdefault(vi.employee_id, []).append(vi)

        # Evaluate P-07 payroll eligibility for every employee
        eligible_employees: list[Employee] = []
        eligibility_map: dict[uuid.UUID, tuple[bool, Optional[str], Optional[date], bool, bool]] = {}
        joining_dates: dict[uuid.UUID, Optional[date]] = {}
        exit_dates: dict[uuid.UUID, Optional[date]] = {}
        suspensions: dict[uuid.UUID, bool] = {}

        for emp in employees:
            emp_app_vars = approved_vars_by_emp.get(emp.id, [])
            has_app_var = any(int(v.amount_paise or 0) > 0 for v in emp_app_vars)
            elig = await cls._evaluate_employee_eligibility(
                emp=emp,
                period_start=period_start,
                period_end=period_end,
                exit_row=exits_by_emp.get(emp.id),
                fnf_settled=(emp.id in fnf_settled_emps),
                has_paid_other_run=(emp.id in paid_other_emps),
                has_pending_arrears=bool(arrears_by_employee.get(emp.id)),
                has_approved_var_earnings=has_app_var,
            )
            eligibility_map[emp.id] = elig
            if elig[0]:
                eligible_employees.append(emp)
                joining_dates[emp.id] = getattr(emp, "joining_date", None)
                exit_dates[emp.id] = elig[2]
                suspensions[emp.id] = elig[4]

        eligible_ids = [e.id for e in eligible_employees]
        # Existing settled-exit routing may exclude salary already. Standalone
        # or legacy finalized FnF must not bypass that ownership check.
        try:
            await SalaryOwnershipService.assert_no_finalized_fnf(session,
                company_id=run.company_id,
                employee_ids=[e.id for e in eligible_employees if not eligibility_map[e.id][3]],
                start=period_start, end=period_end, labelled_month=labelled_month)
        except HTTPException as exc:
            if isinstance(exc.detail, dict) and exc.detail.get("code") == "SALARY_OWNERSHIP_FNF_CONFLICT":
                await cls.mark_processing_failed(session, run_id, claim_token=token,
                    error_code=exc.detail["code"], detail=exc.detail["message"])
            raise

        # Bulk P-09 attendance, leave, holiday, regularization & OT integration
        att_bulk = await AttendanceIntegrationService.resolve_period_attendance_bulk(
            session,
            company_id=run.company_id,
            employee_ids=eligible_ids,
            period_month=run.period_month,
            period_year=run.period_year,
            period_start=period_start,
            period_end=period_end,
            joining_dates=joining_dates,
            exit_dates=exit_dates,
            suspension_flags=suspensions,
            config=config,
            company_hr_settings=(getattr(company_obj, "hr_settings", None) if company_obj else None),
        )

        # Bulk preload statutory state dependencies, branches/entities, loans, declarations, YTD & existing postings
        branches_by_id: dict[uuid.UUID, Branch] = {}
        entities_by_id: dict[uuid.UUID, LegalEntity] = {}
        state_rules_by_code: dict[str, StateStatutoryRule] = {}
        transfers_by_emp: dict[uuid.UUID, Any] = {}
        tax_rules_by_regime: dict[str, Any] = {}
        loans_by_emp: dict[uuid.UUID, list[AdvanceLoan]] = {}
        installments_by_loan: dict[uuid.UUID, AdvanceLoanInstallment] = {}
        decl_by_emp: dict[uuid.UUID, EmployeeInvestmentDeclaration] = {}
        tax_info_by_emp: dict[uuid.UUID, EmployeeTaxInfo] = {}
        prior_payslip_totals_by_emp: dict[uuid.UUID, tuple[int, int, int, int, int]] = {}
        imported_ytd_totals_by_emp: dict[uuid.UUID, tuple[int, int, int, int]] = {}
        half_year_totals_by_emp: dict[uuid.UUID, tuple[int, int, int]] = {}
        form11_by_emp: dict[uuid.UUID, Any] = {}
        iw_by_emp: dict[uuid.UUID, Any] = {}
        hw_by_emp: dict[uuid.UUID, list[Any]] = {}
        esi_first_payslip_by_emp: dict[uuid.UUID, Payslip] = {}
        esi_overtime_by_key: dict[tuple[uuid.UUID, uuid.UUID], int] = {}
        existing_run_emps_by_emp: dict[uuid.UUID, PayrollRunEmployee] = {}
        existing_payslips_by_emp: dict[uuid.UUID, Payslip] = {}
        salary_payment_date: Optional[date] = None
        fy_label = ""
        rem_months = 12
        fy_start_year = run.period_year
        fy_pairs: list[tuple[int, int]] = []
        elapsed_pairs: list[tuple[int, int]] = []

        if eligible_ids:
            try:
                salary_payment_date = StatutoryService.resolve_salary_payment_date(period_record)
            except ValueError as exc:
                await cls.mark_processing_failed(
                    session, run_id,
                    error_code="INVALID_SALARY_PAYMENT_DATE",
                    detail=str(exc),
                    claim_token=token,
                )
                raise HTTPException(status_code=422, detail=str(exc)) from exc

            fy_label = StatutoryService.financial_year_for_salary_payment(salary_payment_date)
            if await _table_available(session, "financial_year_tax_rules"):
                for regime in ("OLD", "NEW"):
                    tax_rules_by_regime[regime] = await StatutoryService.get_financial_year_tax_rule(session, fy_label, regime, company_id=run.company_id)
            rem_months = 16 - salary_payment_date.month if salary_payment_date.month >= 4 else 4 - salary_payment_date.month
            fy_start_year = salary_payment_date.year if salary_payment_date.month >= 4 else salary_payment_date.year - 1
            fy_pairs = [(m, fy_start_year if m >= 4 else fy_start_year + 1) for m in range(4, 13)] + [
                (m, fy_start_year + 1) for m in range(1, 4)
            ]
            current_fy_index = (
                salary_payment_date.month - 4 if salary_payment_date.month >= 4 else salary_payment_date.month + 8
            )
            elapsed_pairs = fy_pairs[:current_fy_index]

            (
                branches_by_id,
                entities_by_id,
                state_rules_by_code,
                transfers_by_emp,
            ) = await load_branches_entities_and_rules(
                session,
                company_id=run.company_id,
                employees=eligible_employees,
                period_start=period_start,
                period_end=period_end,
                table_available_fn=_table_available,
            )
            form11_by_emp, iw_by_emp, hw_by_emp = await load_pf_profiles_bulk(
                session,
                company_id=run.company_id,
                employee_ids=eligible_ids,
                table_available_fn=_table_available,
            )

            if await _table_available(session, "advance_loans"):
                loan_q = (
                    select(AdvanceLoan)
                    .where(
                        bulk_membership(session, AdvanceLoan.employee_id, eligible_ids),
                        AdvanceLoan.status == "ACTIVE",
                    )
                    .with_for_update()
                )
                if run.company_id is not None:
                    loan_q = loan_q.where(
                        or_(AdvanceLoan.company_id == run.company_id, AdvanceLoan.company_id.is_(None))
                    )
                active_loans = list((await session.execute(loan_q)).scalars().all())
                loan_ids = [ln.id for ln in active_loans]
                for ln in active_loans:
                    loans_by_emp.setdefault(ln.employee_id, []).append(ln)
                if loan_ids and await _table_available(session, "advance_loan_installments"):
                    inst_q = select(AdvanceLoanInstallment).where(
                        bulk_membership(session, AdvanceLoanInstallment.loan_id, loan_ids),
                        AdvanceLoanInstallment.period_month == run.period_month,
                        AdvanceLoanInstallment.period_year == run.period_year,
                    )
                    for inst in (await session.execute(inst_q)).scalars().all():
                        installments_by_loan[inst.loan_id] = inst
            session.info["_payroll_preloaded_loans"] = loans_by_emp
            session.info["_payroll_preloaded_installments"] = installments_by_loan

            if await _table_available(session, "employee_investment_declarations"):
                decl_q = select(EmployeeInvestmentDeclaration).where(
                    bulk_membership(session, EmployeeInvestmentDeclaration.employee_id, eligible_ids),
                    EmployeeInvestmentDeclaration.financial_year == fy_label,
                )
                for d_row in (await session.execute(decl_q)).scalars().all():
                    # A legacy NULL tenant is retained for the scoped employee;
                    # an explicitly foreign tenant is corrupt financial input.
                    if d_row.company_id is not None and d_row.company_id != run.company_id:
                        raise HTTPException(status_code=409, detail={
                            "code": "TAX_DECLARATION_TENANT_MISMATCH",
                            "message": "Tax declaration ownership requires reconciliation before payroll.",
                        })
                    decl_by_emp[d_row.employee_id] = d_row

            if await _table_available(session, "employee_tax_info"):
                ti_q = select(EmployeeTaxInfo).where(
                    bulk_membership(session, EmployeeTaxInfo.employee_id, eligible_ids),
                )
                for ti_row in (await session.execute(ti_q)).scalars().all():
                    tax_info_by_emp.setdefault(ti_row.employee_id, ti_row)

            # YTD Income Tax accumulation across finalized/locked non-cancelled payslips in the FY
            # (both elapsed FY months and earlier finalized runs within the current month),
            # independent of bank disbursement status so accrued tax is never dropped before salary payment.
            included_fy_pairs = list(elapsed_pairs) + [(run.period_month, run.period_year)]
            fy_end_date = date(fy_start_year + 1, 3, 31)
            fy_period_filter = or_(*[and_(Payslip.period_month == m, Payslip.period_year == y) for m, y in included_fy_pairs])
            prior_stmt = (
                select(
                    Payslip.employee_id,
                    func.coalesce(func.sum(Payslip.tds), 0),
                    func.coalesce(func.sum(Payslip.gross_earnings), 0),
                    func.coalesce(func.sum(Payslip.professional_tax), 0),
                    func.count(Payslip.id),
                    func.coalesce(
                        func.sum(case((Payslip.payment_status == "PAID", Payslip.tds), else_=0)),
                        0,
                    ),
                )
                .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
                .where(
                    bulk_membership(session, Payslip.employee_id, eligible_ids),
                    Payslip.company_id == run.company_id,
                    Payslip.payroll_run_id != run.id,
                    PayrollRun.status.in_(("FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID")),
                    or_(PayrollRun.is_locked.is_(True), PayrollRun.finalized_at.is_not(None), Payslip.payment_status == "PAID"),
                    Payslip.payment_status.notin_(("CANCELLED", "VOID", "REVERSED")),
                    fy_period_filter,
                    or_(
                        Payslip.payment_date.is_(None),
                        and_(Payslip.payment_date >= date(fy_start_year, 4, 1), Payslip.payment_date <= fy_end_date),
                    ),
                )
                .group_by(Payslip.employee_id)
            )
            for p_eid, p_tds, p_gross, p_pt, p_cnt, p_paid_tds in (await session.execute(prior_stmt)).all():
                prior_payslip_totals_by_emp[p_eid] = (
                    int(as_decimal(p_tds) * 100),
                    int(as_decimal(p_gross) * 100),
                    int(as_decimal(p_pt) * 100),
                    int(p_cnt or 0),
                    int(as_decimal(p_paid_tds) * 100),
                )

            if elapsed_pairs:
                if await _table_available(session, "employee_ytd_salaries"):
                    payslip_for_import = select(Payslip.id).where(
                        Payslip.employee_id == EmployeeYTDSalary.employee_id,
                        Payslip.period_month == EmployeeYTDSalary.period_month,
                        Payslip.period_year == EmployeeYTDSalary.period_year,
                    ).exists()
                    ytd_stmt = (
                        select(
                            EmployeeYTDSalary.employee_id,
                            func.coalesce(func.sum(EmployeeYTDSalary.tds_paise), 0),
                            func.coalesce(func.sum(EmployeeYTDSalary.gross_earnings_paise), 0),
                            func.coalesce(func.sum(EmployeeYTDSalary.pt_paise), 0),
                            func.count(EmployeeYTDSalary.id),
                        )
                        .where(
                            bulk_membership(session, EmployeeYTDSalary.employee_id, eligible_ids),
                            EmployeeYTDSalary.financial_year == fy_label,
                            ~payslip_for_import,
                        )
                        .group_by(EmployeeYTDSalary.employee_id)
                    )
                    if run.company_id is not None:
                        ytd_stmt = ytd_stmt.where(EmployeeYTDSalary.company_id == run.company_id)
                    for y_eid, y_tds, y_gross, y_pt, y_cnt in (await session.execute(ytd_stmt)).all():
                        imported_ytd_totals_by_emp[y_eid] = (
                            int(y_tds or 0),
                            int(y_gross or 0),
                            int(y_pt or 0),
                            int(y_cnt or 0),
                        )

            half_year_totals_by_emp = await load_half_year_totals_by_employee(
                session,
                company_id=run.company_id,
                employee_ids=eligible_ids,
                period_month=run.period_month,
                period_year=run.period_year,
                fy_label=fy_label,
                table_available_fn=_table_available,
            )

            if period_record is not None:
                esi_on_date = period_record.start_date or date(period_record.period_year, period_record.period_month, 1)
                esi_start, esi_end = StatutoryService.esi_contribution_period(esi_on_date)
                esi_pairs = []
                cursor = date(esi_start.year, esi_start.month, 1)
                while cursor <= esi_end:
                    esi_pairs.append((cursor.month, cursor.year))
                    cursor = date(
                        cursor.year + (1 if cursor.month == 12 else 0),
                        1 if cursor.month == 12 else cursor.month + 1,
                        1,
                    )
                if esi_pairs:
                    esi_slip_q = (
                        select(Payslip)
                        .where(
                            bulk_membership(session, Payslip.employee_id, eligible_ids),
                            or_(*[and_(Payslip.period_month == m, Payslip.period_year == y) for m, y in esi_pairs]),
                        )
                        .order_by(Payslip.period_year, Payslip.period_month)
                    )
                    if run.company_id is not None:
                        esi_slip_q = esi_slip_q.where(Payslip.company_id == run.company_id)
                    first_run_pairs: list[tuple[uuid.UUID, uuid.UUID]] = []
                    for slip_row in (await session.execute(esi_slip_q)).scalars().all():
                        if slip_row.employee_id not in esi_first_payslip_by_emp:
                            esi_first_payslip_by_emp[slip_row.employee_id] = slip_row
                            first_run_pairs.append((slip_row.payroll_run_id, slip_row.employee_id))
                    if first_run_pairs and await _table_available(session, "payroll_run_employees"):
                        # Bound the paired OR expression as well as scalar ID lists.
                        for offset in range(0, len(first_run_pairs), 250):
                            pair_batch = first_run_pairs[offset:offset + 250]
                            pre_ot_q = select(PayrollRunEmployee).where(
                                or_(*[
                                    and_(
                                        PayrollRunEmployee.run_id == rid,
                                        PayrollRunEmployee.employee_id == eid,
                                    )
                                    for rid, eid in pair_batch
                                ])
                            )
                            if run.company_id is not None:
                                pre_ot_q = pre_ot_q.where(PayrollRunEmployee.company_id == run.company_id)
                            for pre_row in (await session.execute(pre_ot_q)).scalars().all():
                                br = getattr(pre_row, "earnings_breakup", None) or {}
                                ot_val = (br.get("variable_components_paise") or {}).get("OVERTIME")
                                if ot_val is not None:
                                    esi_overtime_by_key[(pre_row.run_id, pre_row.employee_id)] = int(ot_val)

            for r_emp_row in (await session.execute(
                select(PayrollRunEmployee).where(
                    PayrollRunEmployee.run_id == run.id,
                    bulk_membership(session, PayrollRunEmployee.employee_id, eligible_ids),
                )
            )).scalars().all():
                existing_run_emps_by_emp[r_emp_row.employee_id] = r_emp_row

            for ps_row in (await session.execute(
                select(Payslip).where(
                    Payslip.payroll_run_id == run.id,
                    bulk_membership(session, Payslip.employee_id, eligible_ids),
                )
            )).scalars().all():
                existing_payslips_by_emp[ps_row.employee_id] = ps_row

        total_gross_paise = 0
        total_deductions_paise = 0
        total_net_paise = 0
        processed_count = 0
        run_currency = normalize_currency(getattr(run, "currency", "INR"))
        run_country = normalize_country(getattr(run, "country_code", "IN"), run_currency)
        run_fx_rate = positive_fx_rate(getattr(run, "fx_rate_to_base", 1))
        country_calculator = get_country_statutory_calculator(run_country)
        country_review_required = False
        country_rule_warnings: list[str] = []

        deduction_types = {"deduction", "advance_recovery", "advance", "loan_emi", "loan_recovery", "recovery", "lop"}
        earning_types = {
            "overtime", "bonus", "one_time_bonus", "incentive", "commission", "reimbursement",
            "shift_allowance", "shift", "comp_off_encashment", "comp_off", "lta", "statutory_bonus", "other",
        }
        core_codes = {
            "BASIC", "HRA", "SPECIAL_ALLOWANCE", "CONVEYANCE", "LTA",
            "STATUTORY_BONUS", "REIMBURSEMENT", "PF", "EPF", "ESI", "ESIC",
            "PT", "PROFESSIONAL_TAX", "LWF", "LWF_EMPLOYEE", "LWF_EMPLOYER",
            "TDS", "INCOME_TAX", "PF_EMPLOYEE", "PF_EMPLOYER", "ESI_EMPLOYEE",
            "ESI_EMPLOYER", "EPS", "EDLI", "PF_ADMIN", "LOAN_RECOVERY",
        }

        financial_entries = []
        actually_consumed_arrears = []
        for emp in eligible_employees:
            elig = eligibility_map[emp.id]
            is_earnings_only = elig[3]

            # 1. Resolve effective-dated compensation segments & versioned salary structure (P-08)
            emp_comps = comps_by_emp.get(emp.id, [])
            emp_sals = [s for s in sals_by_emp.get(emp.id, []) if s.effective_from <= period_end]
            sal = emp_sals[0] if emp_sals else (sals_by_emp.get(emp.id) or [None])[0]
            comp_segments = CompensationService.resolve_period_compensation_segments(
                emp_comps, period_start, period_end
            )

            basic_monthly_paise = 0
            hra_monthly_paise = 0
            special_monthly_paise = 0
            conveyance_monthly_paise = 0
            lta_monthly_paise = 0
            statutory_bonus_monthly_paise = 0
            reimbursement_monthly_paise = 0
            other_fixed_allowances_paise: dict[str, int] = {}
            other_allowances = (sal.other_allowances if sal and sal.other_allowances else {})

            def _allowance_paise(value) -> int:
                if isinstance(value, dict):
                    value = value.get("monthly", value.get("amount", value.get("value", 0)))
                return round_paise(as_decimal(value) * 100)

            def _allowance_named(*names: str) -> int:
                for key, value in other_allowances.items():
                    normalized = str(key).strip().lower().replace(" ", "_").replace("-", "_")
                    if normalized in names:
                        return _allowance_paise(value)
                return 0

            comp: Optional[Compensation] = comp_segments[-1][0] if comp_segments else None
            annual_ctc_paise = 0
            source_currency = run_currency
            source_fx_to_inr = Decimal("1")
            comp_snap_payload: dict[str, Any] = {}

            if is_earnings_only:
                comp_snap_payload = {
                    "mode": "EXITED_EARNINGS_ONLY",
                    "currency": run_currency,
                    "segments": [],
                }
            elif comp_segments:
                # Helper to convert and apply annual CTC remainder consistently per segment
                def _segment_converted_rates(seg_comp: Compensation) -> tuple[int, int, int, int, str, Decimal]:
                    b_p = int(seg_comp.basic_monthly_paise or 0)
                    h_p = int(seg_comp.hra_monthly_paise or 0)
                    s_p = int(seg_comp.special_allowance_monthly_paise or 0)
                    c_p = int(seg_comp.ctc_annual_paise or 0)
                    seg_curr = normalize_currency(getattr(seg_comp, "currency", "INR"))
                    seg_fx = positive_fx_rate(getattr(seg_comp, "fx_rate_to_inr", 1))
                    if seg_curr != run_currency:
                        b_p = convert_via_inr_minor_units(b_p, seg_fx, run_fx_rate)
                        h_p = convert_via_inr_minor_units(h_p, seg_fx, run_fx_rate)
                        s_p = convert_via_inr_minor_units(s_p, seg_fx, run_fx_rate)
                        if c_p:
                            c_p = convert_via_inr_minor_units(c_p, seg_fx, run_fx_rate)
                    if c_p > 0:
                        ctc_months = allocate_annual_paise(c_p)
                        base_month = c_p // 12
                        fixed_total = b_p + h_p + s_p
                        if fixed_total == base_month:
                            s_p += ctc_months[run.period_month - 1] - base_month
                    return b_p, h_p, s_p, c_p, seg_curr, seg_fx

                if len(comp_segments) == 1:
                    seg_comp, seg_start, seg_end, seg_days = comp_segments[0]
                    b_p, h_p, s_p, c_p, seg_curr, seg_fx = _segment_converted_rates(seg_comp)
                    # Re-apply CTC remainder check if conveyance exists on linked SalaryStructure
                    conv_raw = _allowance_named("conveyance", "conveyance_allowance")
                    if conv_raw and seg_curr != run_currency:
                        conv_raw = convert_via_inr_minor_units(conv_raw, seg_fx, run_fx_rate)
                    if c_p > 0 and conv_raw > 0:
                        base_b = int(seg_comp.basic_monthly_paise or 0)
                        base_h = int(seg_comp.hra_monthly_paise or 0)
                        base_s = int(seg_comp.special_allowance_monthly_paise or 0)
                        c_conv = c_p
                        if base_b + base_h + base_s + conv_raw == c_conv // 12:
                            s_p += allocate_annual_paise(c_conv)[run.period_month - 1] - (c_conv // 12)
                    basic_monthly_paise = b_p
                    hra_monthly_paise = h_p
                    special_monthly_paise = s_p
                    annual_ctc_paise = c_p
                    source_currency = seg_curr
                    source_fx_to_inr = seg_fx
                    seg_snaps = [{
                        "compensation_id": str(seg_comp.id),
                        "version_number": int(getattr(seg_comp, "version_number", 1) or 1),
                        "effective_date": seg_comp.effective_date.isoformat(),
                        "seg_start": seg_start.isoformat(),
                        "seg_end": seg_end.isoformat(),
                        "days": seg_days,
                        "basic_monthly_paise": b_p,
                        "hra_monthly_paise": h_p,
                        "special_allowance_monthly_paise": s_p,
                        "ctc_annual_paise": c_p,
                    }]
                else:
                    total_seg_days = sum(sd for _, _, _, sd in comp_segments) or 1
                    weighted_b = Decimal("0")
                    weighted_h = Decimal("0")
                    weighted_s = Decimal("0")
                    weighted_c = Decimal("0")
                    seg_snaps = []
                    for seg_comp, seg_start, seg_end, seg_days in comp_segments:
                        b_p, h_p, s_p, c_p, seg_curr, seg_fx = _segment_converted_rates(seg_comp)
                        source_currency = seg_curr
                        source_fx_to_inr = seg_fx
                        d_dec = Decimal(seg_days)
                        weighted_b += Decimal(b_p) * d_dec
                        weighted_h += Decimal(h_p) * d_dec
                        weighted_s += Decimal(s_p) * d_dec
                        weighted_c += Decimal(c_p) * d_dec
                        seg_snaps.append({
                            "compensation_id": str(seg_comp.id),
                            "version_number": int(getattr(seg_comp, "version_number", 1) or 1),
                            "effective_date": seg_comp.effective_date.isoformat(),
                            "seg_start": seg_start.isoformat(),
                            "seg_end": seg_end.isoformat(),
                            "days": seg_days,
                            "basic_monthly_paise": b_p,
                            "hra_monthly_paise": h_p,
                            "special_allowance_monthly_paise": s_p,
                            "ctc_annual_paise": c_p,
                        })
                    denom = Decimal(total_seg_days)
                    basic_monthly_paise = round_paise(weighted_b / denom)
                    hra_monthly_paise = round_paise(weighted_h / denom)
                    special_monthly_paise = round_paise(weighted_s / denom)
                    annual_ctc_paise = round_paise(weighted_c / denom)

                comp_snap_payload = {
                    "mode": "MID_MONTH_PRORATED" if len(comp_segments) > 1 else "EFFECTIVE_DATED",
                    "currency": run_currency,
                    "segments": seg_snaps,
                }
            elif sal:
                sal_curr = normalize_currency(getattr(sal, "currency", "INR"))
                sal_fx = positive_fx_rate(getattr(sal, "fx_rate_to_inr", 1))
                source_currency = sal_curr
                source_fx_to_inr = sal_fx
                basic_monthly_paise = round_paise(as_decimal(sal.basic_monthly) * 100)
                hra_monthly_paise = round_paise(as_decimal(sal.hra_monthly) * 100)
                special_monthly_paise = round_paise(as_decimal(sal.special_allowance_monthly) * 100)
                conveyance_monthly_paise = round_paise(as_decimal(getattr(sal, "conveyance_monthly", 0)) * 100)
                annual_ctc_paise = round_paise(as_decimal(sal.annual_ctc) * 100)
                if sal_curr != run_currency:
                    basic_monthly_paise = convert_via_inr_minor_units(basic_monthly_paise, sal_fx, run_fx_rate)
                    hra_monthly_paise = convert_via_inr_minor_units(hra_monthly_paise, sal_fx, run_fx_rate)
                    special_monthly_paise = convert_via_inr_minor_units(special_monthly_paise, sal_fx, run_fx_rate)
                    conveyance_monthly_paise = convert_via_inr_minor_units(conveyance_monthly_paise, sal_fx, run_fx_rate)
                    if annual_ctc_paise:
                        annual_ctc_paise = convert_via_inr_minor_units(annual_ctc_paise, sal_fx, run_fx_rate)
                if annual_ctc_paise > 0:
                    ctc_months = allocate_annual_paise(annual_ctc_paise)
                    base_month = annual_ctc_paise // 12
                    if basic_monthly_paise + hra_monthly_paise + special_monthly_paise + conveyance_monthly_paise == base_month:
                        special_monthly_paise += ctc_months[run.period_month - 1] - base_month
                comp_snap_payload = {
                    "mode": "SALARY_STRUCTURE",
                    "salary_structure_id": str(sal.id),
                    "effective_from": sal.effective_from.isoformat() if getattr(sal, "effective_from", None) else None,
                    "currency": run_currency,
                }
            else:
                # Fail closed: NEVER invent synthetic fallback compensation (₹25k/₹10k/₹5k removed).
                emp_label = f"{emp.first_name or ''} {emp.last_name or ''}".strip() or str(emp.id)
                emp_uuid_str = str(emp.id)
                period_label = f"{run.period_month:02d}/{run.period_year}"
                await cls.mark_processing_failed(
                    session,
                    run_id,
                    error_code="MISSING_SALARY_STRUCTURE",
                    detail=(
                        f"Employee {emp_label} ({emp_uuid_str}) has no active "
                        f"Compensation or Salary Structure for {period_label}."
                    ),
                    claim_token=token,
                )
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Employee {emp_label} has no active Compensation "
                        "or Salary Structure for this payroll period."
                    ),
                )

            if not is_earnings_only:
                conveyance_monthly_paise = conveyance_monthly_paise or _allowance_named("conveyance", "conveyance_allowance")
                lta_monthly_paise = _allowance_named("lta", "leave_travel_allowance", "leave_travel_concession")
                statutory_bonus_monthly_paise = _allowance_named("statutory_bonus", "bonus")
                if not statutory_bonus_monthly_paise and sal and sal.annual_bonus:
                    statutory_bonus_monthly_paise = round_paise(as_decimal(sal.annual_bonus) * 100 / 12)
                reimbursement_monthly_paise = _allowance_named("reimbursement", "reimbursements")
                known_allowance_names = {
                    "conveyance", "conveyance_allowance", "lta", "leave_travel_allowance",
                    "leave_travel_concession", "statutory_bonus", "bonus", "reimbursement", "reimbursements",
                }
                for key, value in other_allowances.items():
                    normalized = str(key).strip().lower().replace(" ", "_").replace("-", "_")
                    if normalized not in known_allowance_names:
                        other_fixed_allowances_paise[str(key)] = _allowance_paise(value)

                if sal is not None and source_currency != run_currency:
                    extra_src_curr = normalize_currency(getattr(sal, "currency", source_currency))
                    extra_src_fx = positive_fx_rate(getattr(sal, "fx_rate_to_inr", source_fx_to_inr))
                    if extra_src_curr != run_currency:
                        if comp_segments:
                            conveyance_monthly_paise = convert_via_inr_minor_units(
                                conveyance_monthly_paise, extra_src_fx, run_fx_rate
                            )
                        lta_monthly_paise = convert_via_inr_minor_units(lta_monthly_paise, extra_src_fx, run_fx_rate)
                        statutory_bonus_monthly_paise = convert_via_inr_minor_units(
                            statutory_bonus_monthly_paise, extra_src_fx, run_fx_rate
                        )
                        reimbursement_monthly_paise = convert_via_inr_minor_units(
                            reimbursement_monthly_paise, extra_src_fx, run_fx_rate
                        )
                        other_fixed_allowances_paise = {
                            k: convert_via_inr_minor_units(v, extra_src_fx, run_fx_rate)
                            for k, v in other_fixed_allowances_paise.items()
                        }

            # 2. Check integrated Attendance, Leaves, Holidays & LOP snapshot (P-09)
            att_snap = att_bulk.get(emp.id) or {
                "source": "NO_ATTENDANCE_DATA",
                "has_attendance_data": False,
                "lop_basis": lop_basis,
                "period_days": int(calendar_days),
                "basis_days": 30 if lop_basis == "FIXED_30" else int(calendar_days),
                "paid_days": Decimal("0"),
                "lop_days": Decimal("30") if lop_basis == "FIXED_30" else calendar_days,
                "input_arrears_paise": 0,
                "input_bonus_paise": 0,
            }
            period_days = Decimal(str(att_snap.get("basis_days") or (30 if lop_basis == "FIXED_30" else int(calendar_days))))
            if is_earnings_only:
                paid_days = Decimal("0.0")
                lop_days = Decimal("0.0")
            else:
                paid_days = as_decimal(att_snap["paid_days"])
                lop_days = as_decimal(att_snap["lop_days"])
            attendance_arrear_paise = int(att_snap.get("input_arrears_paise", 0) or 0)
            one_time_bonus_paise = int(att_snap.get("input_bonus_paise", 0) or 0)

            # 3. Variable inputs (STRICTLY P-06: APPROVED only!) and pending arrears
            var_inputs = approved_vars_by_emp.get(emp.id, [])
            if any(str(v.type).lower() not in earning_types | deduction_types for v in var_inputs):
                raise HTTPException(status_code=409, detail="Unmapped approved variable input requires reconciliation.")
            for v in var_inputs:
                if int(v.amount_paise or 0) < 0:
                    await cls.mark_processing_failed(
                        session,
                        run_id,
                        error_code="UNAUTHORIZED_DEDUCTION",
                        detail=f"Negative amount ({v.amount_paise}) on approved variable input {v.id} is prohibited.",
                        claim_token=token,
                    )
                    raise HTTPException(
                        status_code=422,
                        detail="Invalid negative variable input amount detected.",
                    )

            variable_earnings_paise = sum(
                int(v.amount_paise or 0) for v in var_inputs if str(v.type).lower() in earning_types
            )
            variable_deductions_paise = sum(
                int(v.amount_paise or 0) for v in var_inputs if str(v.type).lower() in deduction_types
            )

            # Consume due advance/loan EMIs using bulk-preloaded & row-locked loans cached on session.info
            advance_deduction_paise = await cls._advance_deduction_for_employee(session, run, emp.id)

            employee_arrears = arrears_by_employee.get(emp.id, [])
            arrear_paise = sum(int(a.amount_paise or 0) for a in employee_arrears)
            total_arrear_paise = arrear_paise + attendance_arrear_paise

            if is_earnings_only:
                day_ratio = Decimal("0")
            else:
                if lop_days > 0:
                    paid_days = min(paid_days, max(Decimal("0"), period_days - lop_days))
                day_ratio = max(Decimal("0"), min(Decimal("1"), paid_days / period_days)) if period_days else Decimal("0")

            def _prorated(value: int) -> int:
                return round_paise(Decimal(int(value)) * day_ratio)

            emp_basic_paise = _prorated(basic_monthly_paise)
            emp_hra_paise = _prorated(hra_monthly_paise)
            emp_special_paise = _prorated(special_monthly_paise)
            emp_conveyance_paise = _prorated(conveyance_monthly_paise)
            emp_lta_paise = _prorated(lta_monthly_paise)
            emp_statutory_bonus_paise = _prorated(statutory_bonus_monthly_paise)
            emp_reimbursement_paise = 0 if is_earnings_only else int(reimbursement_monthly_paise)
            emp_other_fixed_paise = {key: _prorated(value) for key, value in other_fixed_allowances_paise.items()}

            var_component_paise: dict[str, int] = {}
            for v in var_inputs:
                normalized_type = str(v.type).lower()
                if normalized_type not in earning_types:
                    continue
                code = _VARIABLE_TYPE_TO_COMPONENT.get(normalized_type, normalized_type.upper())
                var_component_paise[code] = var_component_paise.get(code, 0) + int(v.amount_paise or 0)

            monthly_ctc_paise = (
                0 if is_earnings_only
                else allocate_annual_paise(annual_ctc_paise)[run.period_month - 1]
                if annual_ctc_paise
                else (basic_monthly_paise + hra_monthly_paise + special_monthly_paise + conveyance_monthly_paise)
            )
            base_gross_paise = (
                emp_basic_paise + emp_hra_paise + emp_special_paise + emp_conveyance_paise
                + emp_lta_paise + emp_statutory_bonus_paise + emp_reimbursement_paise
                + sum(emp_other_fixed_paise.values()) + variable_earnings_paise
                + total_arrear_paise + one_time_bonus_paise
            )

            custom_earning_breakup: dict[str, int] = {}
            custom_deduction_breakup: dict[str, int] = {}
            custom_employer_paise = 0
            custom_earnings_paise = 0
            custom_deductions_paise = 0
            formula_context = {
                "basic": emp_basic_paise, "hra": emp_hra_paise, "special": emp_special_paise,
                "special_allowance": emp_special_paise,
                "conveyance": emp_conveyance_paise, "lta": emp_lta_paise,
                "gross": base_gross_paise, "ctc": annual_ctc_paise,
                "monthly_ctc": monthly_ctc_paise, "paid_days": paid_days,
                "lop_days": lop_days, "total_days": period_days,
                "arrears": total_arrear_paise, "one_time_bonus": one_time_bonus_paise,
            }
            if not is_earnings_only:
                for component in pay_components:
                    code = str(component.code).upper()
                    if code in core_codes:
                        continue
                    method = str(component.calculation_method or "flat").lower()
                    if bool(getattr(component, "statutory", False)) or method == "statutory":
                        # Avoid double-counting Indian statutory heads already computed by StatutoryService
                        if run_country == "IN" and any(
                            tok in code for tok in ("PF", "ESI", "PT", "TDS", "LWF", "EDLI", "EPS")
                        ):
                            continue
                    try:
                        if method == "formula" and component.formula_expr:
                            value_paise = SafeFormulaEvaluator.evaluate_paise(component.formula_expr, formula_context)
                        elif method == "percentage_of_basic" and component.default_percentage is not None:
                            value_paise = round_paise(Decimal(emp_basic_paise) * as_decimal(component.default_percentage))
                        elif method == "percentage_of_ctc" and component.default_percentage is not None:
                            value_paise = round_paise(
                                Decimal(monthly_ctc_paise) * day_ratio * as_decimal(component.default_percentage)
                            )
                        elif method == "percentage_of_gross" and component.default_percentage is not None:
                            value_paise = round_paise(Decimal(base_gross_paise) * as_decimal(component.default_percentage))
                        elif method == "flat" and component.default_percentage is not None and str(component.type).lower() != "employer_contribution":
                            value_paise = round_paise(as_decimal(component.default_percentage) * Decimal(100) * day_ratio)
                        else:
                            continue
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=422, detail=f"Invalid formula for pay component {code}: {exc}"
                        ) from exc
                    if str(component.type).lower() == "earning":
                        custom_earning_breakup[code] = custom_earning_breakup.get(code, 0) + value_paise
                        custom_earnings_paise += value_paise
                        formula_context[code.lower()] = value_paise
                        formula_context["gross"] = base_gross_paise + custom_earnings_paise
                    elif str(component.type).lower() == "deduction":
                        custom_deduction_breakup[code] = custom_deduction_breakup.get(code, 0) + value_paise
                        custom_deductions_paise += value_paise
                    elif str(component.type).lower() == "employer_contribution":
                        custom_employer_paise += value_paise

            gross_paise = base_gross_paise + custom_earnings_paise

            # 3b. Labour Codes (Code on Wages, 2019) — Section 2(y) 50% Wage Definition Rule
            code50_allowances: dict[str, int] = {
                "HRA": emp_hra_paise,
                "CONVEYANCE": emp_conveyance_paise,
                "SPECIAL_ALLOWANCE": emp_special_paise,
                "LTA": emp_lta_paise,
                "STATUTORY_BONUS": emp_statutory_bonus_paise,
            }
            for k, v in emp_other_fixed_paise.items():
                norm_k = str(k).strip().upper()
                code50_allowances[norm_k] = code50_allowances.get(norm_k, 0) + int(v or 0)
            for k, v in custom_earning_breakup.items():
                norm_k = str(k).strip().upper()
                code50_allowances[norm_k] = code50_allowances.get(norm_k, 0) + int(v or 0)
            for k, v in var_component_paise.items():
                norm_k = str(k).strip().upper()
                code50_allowances[norm_k] = code50_allowances.get(norm_k, 0) + int(v or 0)
            if total_arrear_paise:
                code50_allowances["ARREARS"] = total_arrear_paise
            if one_time_bonus_paise:
                code50_allowances["ONE_TIME_BONUS"] = one_time_bonus_paise
            non_rem_paise = emp_reimbursement_paise + var_component_paise.get("REIMBURSEMENT", 0)
            wage_rule = StatutoryService.apply_labour_code_wage_rule(
                gross_remuneration_paise=gross_paise,
                basic_paise=emp_basic_paise,
                allowances=code50_allowances,
                config=config,
                non_remuneration_paise=non_rem_paise,
                effective_date=period_start,
            )
            statutory_wages_paise = wage_rule["statutory_wages_paise"]

            # 4. Indian Statutory Deductions Engine
            employee_age = None
            if getattr(emp, "date_of_birth", None):
                on_date = getattr(run, "end_date", None) or date(run.period_year, run.period_month, 1)
                employee_age = (
                    on_date.year
                    - emp.date_of_birth.year
                    - ((on_date.month, on_date.day) < (emp.date_of_birth.month, emp.date_of_birth.day))
                )
            emp_hw_auths = hw_by_emp.get(emp.id)
            pf_res = StatutoryService.calculate_pf(
                basic_paise=statutory_wages_paise,
                config=config,
                is_pf_eligible=bool(getattr(emp, "is_pf_eligible", True)),
                pf_membership_active=bool(getattr(emp, "pf_membership_active", True)),
                is_international_worker=bool(getattr(emp, "is_international_worker", False)),
                pf_wage_ceiling_applicable=bool(getattr(emp, "pf_wage_ceiling_applicable", True)),
                pf_higher_wage_opted=bool(getattr(emp, "pf_higher_wage_opted", False)),
                eps_higher_wage_opted=bool(getattr(emp, "eps_higher_wage_opted", False)),
                eps_membership_active=bool(getattr(emp, "is_eps_eligible", True)),
                vpf_rate=getattr(emp, "vpf_rate", 0),
                age=employee_age,
                as_of_date=(period_record.start_date if period_record is not None else None),
                period_start_date=(period_record.start_date if period_record is not None else None),
                period_end_date=(period_record.end_date if period_record is not None else None),
                form11=form11_by_emp.get(emp.id),
                iw_profile=iw_by_emp.get(emp.id),
                higher_wage_authorizations=emp_hw_auths if emp_hw_auths is not None else None,
                joining_date=getattr(emp, "joining_date", None),
                require_higher_pension_approval=bool(getattr(emp, "eps_higher_wage_opted", False)),
            )
            employee_pf_paise = pf_res["employee_pf_paise"]

            # Preloaded ESI coverage lookup matching get_esi_coverage_at_period_start
            is_pwd = bool(getattr(emp, "is_pwd", False))
            current_esi_ceiling = int(
                as_decimal(
                    getattr(config, "esi_pwd_wage_ceiling", 25000)
                    if is_pwd
                    else getattr(config, "esi_wage_ceiling", 21000)
                )
                * 100
            )
            explicit_esi = bool(getattr(emp, "esi_covered_at_period_start", False))
            first_slip = esi_first_payslip_by_emp.get(emp.id)
            if period_record is not None:
                esi_on_date = period_record.start_date or date(period_record.period_year, period_record.period_month, 1)
                esi_c_start, _ = StatutoryService.esi_contribution_period(esi_on_date)
                first_gross = int(as_decimal(first_slip.gross_earnings or 0) * 100) if first_slip else None
                first_cov_wage = first_gross
                if first_slip is not None:
                    first_ot = esi_overtime_by_key.get((first_slip.payroll_run_id, emp.id))
                    if first_ot is not None and first_cov_wage is not None:
                        first_cov_wage = max(0, first_cov_wage - int(first_ot))
                covered_at_start = explicit_esi or (first_cov_wage is not None and first_cov_wage <= current_esi_ceiling)
            else:
                esi_c_start = None
                covered_at_start = explicit_esi
            coverage_wage_now = max(0, gross_paise - var_component_paise.get("OVERTIME", 0))
            # Simple monthly time-rated fixed pay: use the full contractual
            # earnings, not earned gross after LOP. Complex/variable earnings
            # need wage-classification evidence before exemption can be granted.
            emp_wage_basis = str(getattr(emp, "esi_wage_basis", None) or "").strip().upper() or None
            emp_daily_rate = getattr(emp, "esi_daily_rate_paise", None)
            esi_full_monthly_wage = None
            if (
                emp_wage_basis not in {"DAILY_RATED", "PIECE_RATED"}
                and not is_earnings_only and len(comp_segments) <= 1
                and not variable_earnings_paise
                and not total_arrear_paise and not one_time_bonus_paise
                and not custom_earning_breakup and not reimbursement_monthly_paise
                and not lta_monthly_paise and not statutory_bonus_monthly_paise
                and not other_fixed_allowances_paise
            ):
                esi_full_monthly_wage = (
                    basic_monthly_paise + hra_monthly_paise
                    + special_monthly_paise + conveyance_monthly_paise
                )
            esi_res = StatutoryService.calculate_esi(
                gross_monthly_paise=gross_paise,
                config=config,
                contribution_wage_paise=gross_paise,
                coverage_wage_paise=coverage_wage_now,
                full_monthly_time_rate_wage_paise=esi_full_monthly_wage,
                wage_basis=emp_wage_basis,
                daily_rate_paise=emp_daily_rate,
                worked_days=paid_days,
                is_pwd=is_pwd,
                covered_at_period_start=covered_at_start or (coverage_wage_now <= current_esi_ceiling),
                contribution_period_start=esi_c_start,
                as_of_date=getattr(run, "start_date", None) or date(run.period_year, run.period_month, 1),
            )
            employee_esi_paise = esi_res["employee_esi_paise"]

            # Preloaded state resolution, FY/HY projections & StateStatutoryRule
            emp_state, br = resolve_state_and_branch_for_employee(
                emp=emp,
                branches_by_id=branches_by_id,
                entities_by_id=entities_by_id,
                transfers_by_emp=transfers_by_emp,
                config=config,
            )
            state_rule = state_rules_by_code.get(emp_state)

            # Preloaded declaration & YTD salary projection (used by PT annual/HY states & TDS)
            decl = decl_by_emp.get(emp.id)
            regime_res = resolve_tax_regime(
                declaration=decl,
                tax_info=tax_info_by_emp.get(emp.id),
                employee=emp,
                salary_structure=sal,
                config=config,
                financial_year=fy_label,
            )
            emp_regime = regime_res.regime
            current_one_time_variable_paise = sum(
                int(v.amount_paise or 0)
                for v in var_inputs
                if str(v.type).lower() in {"bonus", "one_time_bonus", "incentive", "commission"}
            )
            current_one_time_paise = one_time_bonus_paise + current_one_time_variable_paise
            current_recurring_monthly_paise = max(0, gross_paise - current_one_time_paise)
            p_tds, p_gross, p_pt, p_cnt, p_paid_tds = prior_payslip_totals_by_emp.get(emp.id, (0, 0, 0, 0, 0))
            y_tds, y_gross, y_pt, y_cnt = imported_ytd_totals_by_emp.get(emp.id, (0, 0, 0, 0))
            hy_gross_prior, hy_pt_prior, hy_cnt = half_year_totals_by_emp.get(emp.id, (0, 0, 0))
            prior_tds_paise = p_tds + y_tds
            prior_actual_gross_paise = p_gross + y_gross
            prior_pt_paise = p_pt + y_pt
            has_prior_history = (p_cnt + y_cnt) > 0
            emp_exit_dt = exit_dates.get(emp.id)
            emp_join_dt = joining_dates.get(emp.id)
            is_exit_month = bool(emp_exit_dt and period_start <= emp_exit_dt <= period_end)

            hy_all_pairs, _, _ = half_year_pairs_for_period(run.period_month, run.period_year)
            prev_emp_inc = int(getattr(decl, "previous_employer_income_paise", 0) or 0) if decl else 0
            annual_salary_for_pt = project_income_over_cycle_pairs(
                emp_comps=emp_comps,
                current_month_gross_paise=gross_paise,
                current_recurring_monthly_paise=current_recurring_monthly_paise,
                one_time_paise=current_one_time_paise,
                all_pairs=fy_pairs or [(run.period_month, run.period_year)],
                current_pair=(run.period_month, run.period_year),
                prior_actual_gross_paise=prior_actual_gross_paise,
                has_prior_history=has_prior_history,
                joining_date=emp_join_dt,
                exit_date=emp_exit_dt,
                previous_employer_income_paise=prev_emp_inc,
            )
            half_yearly_income_for_pt = project_income_over_cycle_pairs(
                emp_comps=emp_comps,
                current_month_gross_paise=gross_paise,
                current_recurring_monthly_paise=current_recurring_monthly_paise,
                one_time_paise=current_one_time_paise,
                all_pairs=hy_all_pairs,
                current_pair=(run.period_month, run.period_year),
                prior_actual_gross_paise=hy_gross_prior,
                has_prior_history=(hy_cnt > 0),
                joining_date=emp_join_dt,
                exit_date=emp_exit_dt,
                previous_employer_income_paise=0,
            )

            if run_country == "IN" and gross_paise == 0 and paid_days <= Decimal("0"):
                pt_res = {"pt_paise": 0}
                lwf_res = {"employee_lwf_paise": 0, "employer_lwf_paise": 0}
                pt_paise = 0
                employee_lwf_paise = 0
                employee_pf_paise = 0
                employee_esi_paise = 0
                tds_paise = 0
                pf_res = {"total_employer_pf_paise": 0, "employer_edli_paise": 0, "employer_admin_paise": 0}
                esi_res = {"employer_esi_paise": 0}
                grat_res = {"monthly_gratuity_provision_paise": 0}
            elif run_country == "IN":
                try:
                    pt_res, lwf_res = evaluate_pt_and_lwf_with_context(
                        emp=emp,
                        branch=br,
                        emp_state=emp_state,
                        state_rule=state_rule,
                        gross_paise=gross_paise,
                        period_month=run.period_month,
                        period_start=period_start,
                        annual_salary_paise=annual_salary_for_pt,
                        half_yearly_income_paise=half_yearly_income_for_pt,
                        ytd_pt_paise=prior_pt_paise,
                        half_year_pt_paid_paise=hy_pt_prior,
                        is_exit_month=is_exit_month,
                        regime=emp_regime,
                    )
                except ValueError as exc:
                    emp_label = (
                        f"{emp.first_name or ''} {emp.last_name or ''}".strip()
                        or getattr(emp, "employee_id", None)
                        or str(emp.id)
                    )
                    detail = f"Employee {emp_label} ({emp.id}) statutory compliance review required ({emp_state}): {exc}"
                    await cls.mark_processing_failed(
                        session,
                        run_id,
                        error_code="STATUTORY_COMPLIANCE_BLOCKED",
                        detail=detail,
                        claim_token=token,
                    )
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=detail,
                    ) from exc
                pt_paise = pt_res["pt_paise"]
                employee_lwf_paise = lwf_res["employee_lwf_paise"]
            else:
                pt_res = {"pt_paise": 0}
                lwf_res = {"employee_lwf_paise": 0, "employer_lwf_paise": 0}
                pt_paise = employee_lwf_paise = 0

            decl_dict = {
                "section_80c": as_decimal(decl.section_80c) if decl else Decimal(0),
                "section_80d": as_decimal(decl.section_80d) if decl else Decimal(0),
                "section_80ccd1b_nps": as_decimal(decl.section_80ccd1b_nps) if decl else Decimal(0),
                "home_loan_interest_24b": as_decimal(decl.home_loan_interest_24b) if decl else Decimal(0),
                "section_80g": as_decimal(getattr(decl, "section_80g", 0) or 0) if decl else Decimal(0),
                "hra_claimed": as_decimal(decl.hra_claimed) if decl else Decimal(0),
                "lta_claimed": as_decimal(getattr(decl, "lta_claimed", 0) or 0) if decl else Decimal(0),
                "professional_tax": as_decimal(getattr(emp, "professional_tax", 0) or 0) * 12,
                "other_deductions": as_decimal(decl.other_deductions) if decl else Decimal(0),
            } if decl else {
                "professional_tax": as_decimal(getattr(emp, "professional_tax", 0) or 0) * 12
            }
            verified_declarations = (decl.verified_details_json if decl else None) or None
            cutoff_passed = bool(
                decl and decl.proof_cutoff_date and decl.proof_cutoff_date <= (getattr(run, "end_date", None) or date.today())
            )
            recurring_annual_gross_paise = (
                current_recurring_monthly_paise * rem_months + prior_actual_gross_paise
                if has_prior_history
                else current_recurring_monthly_paise * (rem_months if getattr(emp, "joining_date", None) and emp.joining_date >= date(fy_start_year, 4, 1) and emp.joining_date >= period_start else 12)
            )
            declared_ytd_paise = int(getattr(decl, "ytd_tds_paise", 0) or 0) if decl else 0
            ytd_for_projection = prior_tds_paise if has_prior_history else declared_ytd_paise
            if gross_paise == 0 and paid_days <= Decimal("0"):
                tds_paise = 0
                tds_res = {"current_month_tds_paise": 0}
            else:
                tds_res = StatutoryService.calculate_tds(
                    annual_gross_paise=recurring_annual_gross_paise,
                    tax_regime=emp_regime,
                    declarations=decl_dict,
                    verified_declarations=verified_declarations,
                    use_verified_declarations=bool(decl and decl.use_verified_amounts and cutoff_passed),
                    proof_cutoff_passed=cutoff_passed,
                    financial_year=fy_label,
                    tax_rule=tax_rules_by_regime.get("OLD" if str(emp_regime).upper().strip().startswith("OLD") else "NEW"),
                    current_month=salary_payment_date.month,
                    remaining_months=rem_months,
                    ytd_tds_paise=ytd_for_projection,
                    previous_employer_tds_paise=int(getattr(decl, "previous_employer_tds_paise", 0) or 0) if decl else 0,
                    previous_employer_income_paise=int(getattr(decl, "previous_employer_income_paise", 0) or 0) if decl else 0,
                    one_time_bonus_paise=current_one_time_paise + (int(getattr(decl, "one_time_bonus_paise", 0) or 0) if decl else 0),
                    variable_pay_paise=int(getattr(decl, "variable_pay_paise", 0) or 0) if decl else 0,
                    basic_annual_paise=emp_basic_paise * 12,
                    hra_annual_paise=emp_hra_paise * 12,
                    residency_status=getattr(emp, "residency_status", "RESIDENT") or "RESIDENT",
                    date_of_birth=getattr(emp, "date_of_birth", None),
                    is_exit_month=is_exit_month,
                )
                tds_paise = tds_res["current_month_tds_paise"]
            # Never mutate decl.ytd_tds_paise during speculative/unfinalized runs.

            grat_res = StatutoryService.calculate_gratuity(
                emp_basic_paise, statutory_wage_paise=statutory_wages_paise
            )

            country_employee_deductions_paise = 0
            country_employer_contributions_paise = 0
            country_statutory_components: dict[str, int] = {}
            employee_country_review_required = False
            employee_country_warnings: list[str] = []
            if run_country != "IN":
                try:
                    country_result = country_calculator.calculate(CountryStatutoryInput(
                        country_code=run_country, currency=run_currency,
                        gross_paise=gross_paise, basic_paise=emp_basic_paise,
                        period_month=run.period_month, period_year=run.period_year,
                        rules=getattr(run, "statutory_rules_snapshot", None) or {},
                    ))
                except ValueError as exc:
                    raise HTTPException(status_code=422, detail=f"Invalid {run_country} statutory rules: {exc}") from exc
                employee_pf_paise = employee_esi_paise = pt_paise = employee_lwf_paise = tds_paise = 0
                pf_res = {"total_employer_pf_paise": 0, "employer_edli_paise": 0, "employer_admin_paise": 0}
                esi_res = {"employer_esi_paise": 0}
                lwf_res = {"employer_lwf_paise": 0}
                grat_res = {"monthly_gratuity_provision_paise": 0}
                emp_regime = run_country
                country_employee_deductions_paise = country_result.employee_deductions_paise
                country_employer_contributions_paise = country_result.employer_contributions_paise
                country_statutory_components = country_result.components
                employee_country_review_required = country_result.review_required
                employee_country_warnings = list(country_result.warnings)
                country_review_required = country_review_required or country_result.review_required
                country_rule_warnings.extend(country_result.warnings)
                run.statutory_rule_version = country_result.rule_version

            emp_deductions_paise = (
                employee_pf_paise
                + employee_esi_paise
                + pt_paise
                + employee_lwf_paise
                + tds_paise
                + country_employee_deductions_paise
                + variable_deductions_paise
                + advance_deduction_paise
                + custom_deductions_paise
            )
            posted_earnings_paise = (
                emp_basic_paise + emp_hra_paise + emp_special_paise
                + emp_conveyance_paise + emp_lta_paise + emp_statutory_bonus_paise
                + emp_reimbursement_paise + sum(emp_other_fixed_paise.values())
                + variable_earnings_paise + total_arrear_paise + one_time_bonus_paise
                + custom_earnings_paise
            )
            posted_deductions_paise = (
                employee_pf_paise + employee_esi_paise + pt_paise + employee_lwf_paise
                + tds_paise + country_employee_deductions_paise
                + variable_deductions_paise + advance_deduction_paise
                + custom_deductions_paise
            )
            if posted_earnings_paise != gross_paise or posted_deductions_paise != emp_deductions_paise:
                await cls.mark_processing_failed(
                    session, run_id,
                    error_code="PAYROLL_COMPONENT_RECONCILIATION",
                    detail="Posted earning or deduction components do not match payroll totals.",
                    claim_token=token,
                )
                raise HTTPException(
                    status_code=422,
                    detail="Payroll financial integrity violation: posted component totals do not reconcile.",
                )
            net_paise = gross_paise - emp_deductions_paise
            if net_paise < 0:
                await cls.mark_processing_failed(
                    session, run_id,
                    error_code="NEGATIVE_NET_PAY",
                    detail=(
                        f"Deductions exceed gross earnings by {abs(net_paise)} paise; "
                        "defer or correct recoveries before retrying payroll."
                    ),
                    claim_token=token,
                )
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        "Payroll deductions exceed gross earnings; unresolved "
                        "recoveries must be deferred or corrected before processing."
                    ),
                )
            try:
                assert_payroll_reconciles(gross_paise, emp_deductions_paise, net_paise)
            except ValueError as exc:
                await cls.mark_processing_failed(
                    session, run_id,
                    error_code="PAYROLL_RECONCILIATION_FAILED",
                    detail=str(exc),
                    claim_token=token,
                )
                raise HTTPException(status_code=422, detail=str(exc)) from exc

            employer_cost_paise = (
                gross_paise
                + pf_res["total_employer_pf_paise"]
                + pf_res["employer_edli_paise"]
                + pf_res["employer_admin_paise"]
                + esi_res["employer_esi_paise"]
                + lwf_res["employer_lwf_paise"]
                + grat_res["monthly_gratuity_provision_paise"]
                + country_employer_contributions_paise
                + custom_employer_paise
            )

            # 5. Create or Update PayrollRunEmployee + Immutable Calculation Snapshots
            run_emp = existing_run_emps_by_emp.get(emp.id)
            if not run_emp:
                run_emp = PayrollRunEmployee(
                    id=uuid.uuid4(),
                    run_id=run.id,
                    employee_id=emp.id,
                    company_id=run.company_id,
                )
                session.add(run_emp)
                existing_run_emps_by_emp[emp.id] = run_emp

            run_emp.gross_earnings_paise = gross_paise
            run_emp.total_deductions_paise = emp_deductions_paise
            run_emp.net_pay_paise = net_paise
            run_emp.gross_base_paise = convert_minor_units(gross_paise, run_fx_rate)
            run_emp.total_deductions_base_paise = convert_minor_units(emp_deductions_paise, run_fx_rate)
            run_emp.net_base_paise = convert_minor_units(net_paise, run_fx_rate)
            run_emp.paid_days = paid_days
            run_emp.lop_days = lop_days
            run_emp.status = "PROCESSED"
            run_emp.validation_status = "VALID"
            run_emp.attendance_snapshot = {
                k: (str(v) if isinstance(v, Decimal) else v)
                for k, v in att_snap.items()
            }
            run_emp.applied_inputs_snapshot = {
                "variable_inputs": [
                    {
                        "id": str(v.id),
                        "type": str(v.type),
                        "amount_paise": int(v.amount_paise or 0),
                        "description": v.description,
                        "status": str(v.status),
                        "approved_by": str(v.approved_by) if v.approved_by else None,
                        "approved_at": v.approved_at.isoformat() if v.approved_at else None,
                    }
                    for v in var_inputs
                ],
                "arrears": [
                    {
                        "id": str(a.id),
                        "arrear_type": getattr(a, "arrear_type", None),
                        "amount_paise": int(a.amount_paise or 0),
                    }
                    for a in employee_arrears
                ],
                "advance_recovery_paise": advance_deduction_paise,
            }
            run_emp.compensation_snapshot = comp_snap_payload
            run_emp.earnings_breakup = {
                "basic": float(paise_to_rupees(emp_basic_paise)),
                "hra": float(paise_to_rupees(emp_hra_paise)),
                "special": float(paise_to_rupees(emp_special_paise)),
                "conveyance": float(paise_to_rupees(emp_conveyance_paise)),
                "lta": float(paise_to_rupees(emp_lta_paise)),
                "statutory_bonus": float(paise_to_rupees(emp_statutory_bonus_paise)),
                "reimbursement": float(paise_to_rupees(emp_reimbursement_paise)),
                "other_fixed": {k: float(paise_to_rupees(v)) for k, v in emp_other_fixed_paise.items()},
                "custom": {k: float(paise_to_rupees(v)) for k, v in custom_earning_breakup.items()},
                "variable": float(paise_to_rupees(variable_earnings_paise)),
                "arrears": float(paise_to_rupees(total_arrear_paise)),
                "one_time_bonus": float(paise_to_rupees(one_time_bonus_paise)),
                "gross": float(paise_to_rupees(gross_paise)),
                "basic_paise": emp_basic_paise,
                "hra_paise": emp_hra_paise,
                "special_paise": emp_special_paise,
                "conveyance_paise": emp_conveyance_paise,
                "lta_paise": emp_lta_paise,
                "statutory_bonus_paise": emp_statutory_bonus_paise,
                "reimbursement_paise": emp_reimbursement_paise,
                "other_fixed_paise": dict(emp_other_fixed_paise),
                "custom_paise": dict(custom_earning_breakup),
                "variable_paise": variable_earnings_paise,
                "variable_components_paise": dict(var_component_paise),
                "arrears_paise": total_arrear_paise,
                "ledger_arrears_paise": arrear_paise,
                "attendance_arrears_paise": attendance_arrear_paise,
                "one_time_bonus_paise": one_time_bonus_paise,
                "gross_paise": gross_paise,
            }
            run_emp.deductions_breakup = {
                "pf": float(paise_to_rupees(employee_pf_paise)),
                "esi": float(paise_to_rupees(employee_esi_paise)),
                "pt": float(paise_to_rupees(pt_paise)),
                "lwf": float(paise_to_rupees(employee_lwf_paise)),
                "tds": float(paise_to_rupees(tds_paise)),
                "variable": float(paise_to_rupees(variable_deductions_paise)),
                "advance_recovery": float(paise_to_rupees(advance_deduction_paise)),
                "custom": {k: float(paise_to_rupees(v)) for k, v in custom_deduction_breakup.items()},
                "total_deductions": float(paise_to_rupees(emp_deductions_paise)),
                "employer_pf": float(paise_to_rupees(pf_res["total_employer_pf_paise"])),
                "employer_esi": float(paise_to_rupees(esi_res["employer_esi_paise"])),
                "employer_lwf": float(paise_to_rupees(lwf_res["employer_lwf_paise"])),
                "gratuity_provision": float(paise_to_rupees(grat_res["monthly_gratuity_provision_paise"])),
                "employer_custom": float(paise_to_rupees(custom_employer_paise)),
                "employer_ctc_monthly": float(paise_to_rupees(employer_cost_paise)),
                "pf_paise": employee_pf_paise,
                "esi_paise": employee_esi_paise,
                "esi_employee_share_exempt": esi_res.get("employee_share_exempt", False),
                "esi_employee_share_exemption_review_required": esi_res.get("employee_share_exemption_review_required", False),
                "esi_full_monthly_time_rate_wage_paise": esi_res.get("full_monthly_time_rate_wage_paise"),
                "esi_wage_basis": esi_res.get("wage_basis"),
                "esi_computed_daily_average_paise": esi_res.get("computed_daily_average_paise"),
                "esi_employee_share_exemption_rule": esi_res.get("employee_share_exemption_rule"),
                "pt_paise": pt_paise,
                "pt_exempt_reason": pt_res.get("exempt_reason"),
                "pt_pwd_status": pt_res.get("pwd_exemption_status"),
                "pt_pwd_validation_issue": pt_res.get("pwd_validation_issue"),
                "lwf_paise": employee_lwf_paise,
                "tds_paise": tds_paise,
                "tds_financial_year": fy_label,
                "tds_accounting": {
                    "prior_finalized_tds_paise": p_tds,
                    "prior_paid_tds_paise": p_paid_tds,
                    "prior_unpaid_finalized_tds_paise": max(0, p_tds - p_paid_tds),
                    "imported_ytd_tds_paise": y_tds,
                    "ytd_tds_used_paise": ytd_for_projection,
                    "current_month_tds_paise": tds_paise,
                },
                "labour_code_wage_rule": wage_rule,
                "salary_payment_date": salary_payment_date.isoformat(),
                "pf_statutory_wage_ceiling_paise": pf_res.get("statutory_wage_ceiling_paise", 0),
                "eps_membership_active": pf_res.get("eps_membership_active", False),
                "eps_higher_wage_opted": pf_res.get("eps_higher_wage_opted", False),
                "advance_recovery_paise": advance_deduction_paise,
                "variable_deductions_paise": variable_deductions_paise,
                "custom_deductions_paise": custom_deductions_paise,
                "tax_regime": emp_regime,
                "tax_regime_source": regime_res.source,
                "tax_regime_conflict": regime_res.conflict_detected,
                "country_code": run_country,
                "currency": run_currency,
                "statutory_rule_version": run.statutory_rule_version,
                "country_statutory_components_paise": country_statutory_components,
                "country_employee_deductions_paise": country_employee_deductions_paise,
                "country_employer_contributions_paise": country_employer_contributions_paise,
                "statutory_review_required": employee_country_review_required,
                "statutory_warnings": employee_country_warnings,
                "total_deductions_paise": emp_deductions_paise,
            }

            # 6. Create/update Payslip
            payslip = existing_payslips_by_emp.get(emp.id)
            if not payslip:
                payslip_token = hashlib.sha256(
                    f"{run.id}:{emp.id}".encode("utf-8")
                ).hexdigest()[:19].upper()
                ps_num = f"PAY-{run.period_year}{run.period_month:02d}-{payslip_token}"
                payslip = Payslip(
                    id=uuid.uuid4(),
                    company_id=run.company_id,
                    payroll_run_id=run.id,
                    employee_id=emp.id,
                    payslip_number=ps_num,
                    period_month=run.period_month,
                    period_year=run.period_year,
                    total_days_in_month=int(period_days),
                    paid_days=paid_days,
                    lop_days=lop_days,
                )
                session.add(payslip)
                existing_payslips_by_emp[emp.id] = payslip

            payslip.paid_days = paid_days
            payslip.lop_days = lop_days
            payslip.total_days_in_month = int(period_days)
            payslip.basic = paise_to_rupees(emp_basic_paise)
            payslip.hra = paise_to_rupees(emp_hra_paise)
            payslip.special_allowance = paise_to_rupees(emp_special_paise)
            payslip.conveyance = paise_to_rupees(emp_conveyance_paise)
            var_bonus_paise = sum(
                int(v.amount_paise or 0)
                for v in var_inputs
                if str(v.type).lower() in {"bonus", "one_time_bonus", "statutory_bonus"}
            )
            var_other_earnings_paise = max(0, variable_earnings_paise - var_bonus_paise)
            payslip.other_allowances_total = paise_to_rupees(
                emp_lta_paise
                + sum(emp_other_fixed_paise.values())
                + emp_reimbursement_paise
                + custom_earnings_paise
                + var_other_earnings_paise
            )
            payslip.arrears = paise_to_rupees(total_arrear_paise)
            payslip.bonus = paise_to_rupees(emp_statutory_bonus_paise + one_time_bonus_paise + var_bonus_paise)
            payslip.lop_deduction = paise_to_rupees(
                max(
                    0,
                    (basic_monthly_paise + hra_monthly_paise + special_monthly_paise + conveyance_monthly_paise)
                    - (emp_basic_paise + emp_hra_paise + emp_special_paise + emp_conveyance_paise),
                )
            )
            payslip.other_deductions = paise_to_rupees(
                variable_deductions_paise + advance_deduction_paise + custom_deductions_paise + country_employee_deductions_paise
            )
            if sal:
                payslip.salary_structure_id = sal.id
            payslip.gross_earnings = paise_to_rupees(gross_paise)
            payslip.employee_pf = paise_to_rupees(employee_pf_paise)
            payslip.employer_pf = paise_to_rupees(pf_res["total_employer_pf_paise"])
            payslip.employee_esi = paise_to_rupees(employee_esi_paise)
            payslip.employer_esi = paise_to_rupees(esi_res["employer_esi_paise"])
            payslip.professional_tax = paise_to_rupees(pt_paise)
            payslip.tds = paise_to_rupees(tds_paise)
            payslip.tax_regime = emp_regime
            payslip.tax_regime_source = regime_res.source
            payslip.total_deductions = paise_to_rupees(emp_deductions_paise)
            payslip.net_pay = paise_to_rupees(net_paise)
            payslip.currency = run_currency
            payslip.gross_base_paise = convert_minor_units(gross_paise, run_fx_rate)
            payslip.total_deductions_base_paise = convert_minor_units(emp_deductions_paise, run_fx_rate)
            payslip.net_base_paise = convert_minor_units(net_paise, run_fx_rate)
            payslip.payment_status = "PENDING"

            total_gross_paise += gross_paise
            total_deductions_paise += emp_deductions_paise
            total_net_paise += net_paise
            processed_count += 1
            actually_consumed_arrears.extend(employee_arrears)
            financial_entries.extend(("ARREAR", a.id, emp.id, a.amount_paise) for a in employee_arrears if a.amount_paise)
            financial_entries.extend(("VARIABLE_INPUT", v.id, emp.id, v.amount_paise) for v in var_inputs if v.amount_paise)

        # Only arrears actually included in employee postings may be consumed.
        # Excluded employees / other legal entities keep their pending entries.
        if financial_entries:
            from app.services.payroll.financial_reconciliation_service import FinancialReconciliationService
            await FinancialReconciliationService.consume_payroll_postings(
                session, company_id=run.company_id, run_id=run.id,
                actor_id=user_id or run.processed_by or run.created_by or run.run_by,
                entries=financial_entries,
            )
        ArrearService.mark_applied(actually_consumed_arrears, run.id, target_period_id=run.period_id)
        run.total_employees = processed_count
        run.total_gross_paise = total_gross_paise
        run.total_deductions_paise = total_deductions_paise
        run.total_net_paise = total_net_paise
        run.total_gross_base_paise = convert_minor_units(total_gross_paise, run_fx_rate)
        run.total_deductions_base_paise = convert_minor_units(total_deductions_paise, run_fx_rate)
        run.total_net_base_paise = convert_minor_units(total_net_paise, run_fx_rate)
        run.total_gross = paise_to_rupees(total_gross_paise)
        run.total_deductions = paise_to_rupees(total_deductions_paise)
        run.total_net = paise_to_rupees(total_net_paise)
        run.status = "PROCESSED"
        run.processing_token = None
        run.processing_lease_until = None
        session.add(PayrollAuditLog(
            entity_type="PayrollRun", entity_id=run_id, company_id=run.company_id,
            action="CALCULATION_COMMITTED", old_status="PROCESSING", new_status="PROCESSED",
            extra_data={"claim_token": str(token), "employees": processed_count},
        ))
        run.validation_status = "WARNING" if country_review_required else "VALID"
        if country_review_required:
            existing_issues = run.validation_errors if isinstance(run.validation_errors, list) else []
            run.validation_errors = existing_issues + [{
                "code": "COUNTRY_STATUTORY_REVIEW_REQUIRED",
                "country_code": run_country,
                "message": "Country statutory rules are unconfigured; local payroll review is required before approval.",
            }]

        await session.commit()
        await session.refresh(run)

        if run.company_id:
            try:
                from app.models.user import User
                from app.services import notification_service
                admins_res = await session.execute(
                    select(User.id).where(
                        User.company_id == run.company_id,
                        User.role.in_(["hr_admin", "admin", "cfo", "ceo"]),
                    ).limit(10)
                )
                admin_ids = list(admins_res.scalars().all())
                if admin_ids:
                    await notification_service.notify(
                        session,
                        company_id=run.company_id,
                        recipient_ids=admin_ids,
                        type="payroll.run_needs_approval",
                        category="payroll",
                        module="payroll",
                        title="Payroll Run Requires Approval",
                        body=f"Payroll run #{run.run_number} for {run.total_employees} employees requires review and approval.",
                        link=f"/dashboard/payroll/runs/{run.id}/review",
                        priority="high",
                        entity={"type": "payroll_run", "id": str(run.id)},
                        dedupe_key=f"payroll:run:{run.id}:approval",
                        mandatory=True,
                    )
                    await session.commit()
            except Exception as e:
                logger.warning("Failed to emit payroll approval notification: %s", e)

        return run

    @classmethod
    async def get_preview(
        cls,
        session: AsyncSession,
        run_id: uuid.UUID,
        company_id: Optional[uuid.UUID] = None,
    ) -> dict[str, Any]:
        run = await cls.get_run(session, run_id, company_id=company_id)
        return {
            "run_id": str(run.id),
            "status": run.status,
            "period_month": run.period_month,
            "period_year": run.period_year,
            "currency": getattr(run, "currency", "INR"),
            "base_currency": getattr(run, "base_currency", "INR"),
            "country_code": getattr(run, "country_code", "IN"),
            "fx_rate_to_base": str(getattr(run, "fx_rate_to_base", 1)),
            "fx_rate_locked_at": run.fx_rate_locked_at.isoformat() if getattr(run, "fx_rate_locked_at", None) else None,
            "statutory_rule_version": getattr(run, "statutory_rule_version", "IN_LEGACY_STATUTORY_SERVICE"),
            "total_employees": run.total_employees,
            "total_gross_base_paise": getattr(run, "total_gross_base_paise", 0),
            "total_deductions_base_paise": getattr(run, "total_deductions_base_paise", 0),
            "total_net_base_paise": getattr(run, "total_net_base_paise", 0),
            "total_gross_paise": run.total_gross_paise,
            "total_deductions_paise": run.total_deductions_paise,
            "total_net_paise": run.total_net_paise,
            "total_gross": float(run.total_gross),
            "total_deductions": float(run.total_deductions),
            "total_net": float(run.total_net),
            "is_locked": run.is_locked,
        }

    @classmethod
    async def upsert_entity_payroll_calendar(
        cls, session: AsyncSession, *, legal_entity_id: uuid.UUID,
        period_month: int, period_year: int, start_date: date, end_date: date,
        processing_date: date, pay_date: date, attendance_cutoff_date: date | None = None,
        company_id: uuid.UUID | None = None,
    ) -> tuple[EntityPayrollCalendar, PayrollPeriod]:
        if not 1 <= period_month <= 12:
            raise ValueError("period_month must be between 1 and 12")
        if not (start_date <= end_date <= processing_date <= pay_date):
            raise ValueError("Expected start_date <= end_date <= processing_date <= pay_date")
        if attendance_cutoff_date and not start_date <= attendance_cutoff_date <= processing_date:
            raise ValueError("Attendance cut-off must fall inside the processing calendar")
        entity = await session.get(LegalEntity, legal_entity_id)
        if entity is None or not entity.is_active or (company_id is not None and entity.company_id != company_id):
            raise LookupError("Active legal entity not found")
        calendar = (await session.execute(select(EntityPayrollCalendar).where(
            EntityPayrollCalendar.legal_entity_id == entity.id,
            EntityPayrollCalendar.period_month == period_month,
            EntityPayrollCalendar.period_year == period_year,
        ))).scalar_one_or_none()
        period = (await session.execute(select(PayrollPeriod).where(
            PayrollPeriod.company_id == entity.company_id,
            PayrollPeriod.legal_entity_id == entity.id,
            PayrollPeriod.period_month == period_month, PayrollPeriod.period_year == period_year,
        ))).scalar_one_or_none()
        if calendar is None:
            calendar = EntityPayrollCalendar(
                id=uuid.uuid4(), company_id=entity.company_id, legal_entity_id=entity.id,
                period_month=period_month, period_year=period_year,
            )
            session.add(calendar)
        if period is None:
            period = PayrollPeriod(
                id=uuid.uuid4(), company_id=entity.company_id, legal_entity_id=entity.id,
                name=f"{entity.code} {period_year}-{period_month:02d}",
                period_month=period_month, period_year=period_year, status="OPEN", is_locked=False,
            )
            session.add(period)
        if period.is_locked or period.status in {"CLOSED", "VOID"}:
            raise ValueError("A closed/locked payroll calendar cannot be changed")
        for target in (calendar, period):
            target.start_date = start_date
            target.end_date = end_date
            target.processing_date = processing_date
            target.pay_date = pay_date
        calendar.attendance_cutoff_date = attendance_cutoff_date
        period.payment_date = pay_date
        await session.flush()
        calendar.payroll_period_id = period.id
        await session.commit()
        return calendar, period

    @classmethod
    async def transfer_employee(
        cls, session: AsyncSession, *, employee_id: uuid.UUID,
        to_legal_entity_id: uuid.UUID, to_branch_id: uuid.UUID | None,
        effective_date: date, reason: str, requested_by: uuid.UUID | None = None,
        company_id: uuid.UUID | None = None,
    ) -> EmployeeEntityTransfer:
        employee = await session.get(Employee, employee_id)
        target = await session.get(LegalEntity, to_legal_entity_id)
        if employee is None or target is None or employee.company_id != target.company_id:
            raise LookupError("Employee or target legal entity not found")
        if len(reason.strip()) < 3:
            raise ValueError("Transfer reason must contain at least three characters")
        if company_id is not None and employee.company_id != company_id:
            raise LookupError("Employee or target legal entity not found")
        if not target.is_active:
            raise ValueError("Cannot transfer to an inactive legal entity")
        branch = await session.get(Branch, to_branch_id) if to_branch_id else None
        if to_branch_id and (
            branch is None or branch.company_id != employee.company_id or branch.legal_entity_id != target.id or not branch.is_active
        ):
            raise ValueError("Target branch must be active and belong to the target legal entity")
        if employee.legal_entity_id == target.id and employee.branch_id == to_branch_id:
            raise ValueError("Employee is already assigned to this entity and branch")
        pending = (await session.execute(select(EmployeeEntityTransfer).where(
            EmployeeEntityTransfer.employee_id == employee.id,
            EmployeeEntityTransfer.status == "SCHEDULED",
        ))).scalar_one_or_none()
        if pending:
            raise ValueError("An employee entity transfer is already scheduled")
        transfer = EmployeeEntityTransfer(
            id=uuid.uuid4(), company_id=employee.company_id, employee_id=employee.id,
            from_legal_entity_id=employee.legal_entity_id, to_legal_entity_id=target.id,
            from_branch_id=employee.branch_id, to_branch_id=to_branch_id,
            effective_date=effective_date, reason=reason.strip(), requested_by=requested_by,
            status="SCHEDULED",
        )
        session.add(transfer)
        await session.flush()
        if effective_date <= date.today():
            await cls._complete_transfer(session, transfer, employee, branch)
        await PayrollAuditService.log_event(
            session=session, entity_type="EmployeeEntityTransfer", entity_id=transfer.id,
            action="TRANSFER" if transfer.status == "COMPLETED" else "SCHEDULE",
            company_id=employee.company_id, actor_id=requested_by,
            before_status=None, after_status=transfer.status, reason=reason,
        )
        await session.commit()
        return transfer

    @classmethod
    async def _complete_transfer(
        cls, session: AsyncSession, transfer: EmployeeEntityTransfer,
        employee: Employee, branch: Branch | None,
    ) -> None:
        employee.legal_entity_id = transfer.to_legal_entity_id
        employee.branch_id = transfer.to_branch_id
        employee.branch = branch.name if branch else None
        transfer.status = "COMPLETED"
        transfer.completed_at = datetime.now()

    @classmethod
    async def process_due_entity_transfers(
        cls, session: AsyncSession, *, company_id: uuid.UUID, as_of: date | None = None,
    ) -> int:
        as_of = as_of or date.today()
        transfers = (await session.execute(select(EmployeeEntityTransfer).where(
            EmployeeEntityTransfer.company_id == company_id,
            EmployeeEntityTransfer.status == "SCHEDULED",
            EmployeeEntityTransfer.effective_date <= as_of,
        ))).scalars().all()
        completed = 0
        for transfer in transfers:
            employee = await session.get(Employee, transfer.employee_id)
            branch = await session.get(Branch, transfer.to_branch_id) if transfer.to_branch_id else None
            if employee is None or employee.company_id != company_id:
                continue
            await cls._complete_transfer(session, transfer, employee, branch)
            await PayrollAuditService.log_event(
                session=session, entity_type="EmployeeEntityTransfer", entity_id=transfer.id,
                action="COMPLETE", company_id=company_id, actor_id=transfer.requested_by,
                before_status="SCHEDULED", after_status="COMPLETED", reason=transfer.reason,
            )
            completed += 1
        await session.commit()
        return completed
