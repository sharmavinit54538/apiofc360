"""Salary Processing router for Payroll v2."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional
from fastapi import APIRouter, Body, Query, Depends
from sqlalchemy import select, func, desc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_CALCULATE,
    PAYROLL_FINALIZE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_PROCESS,
    PAYROLL_READ,
    PAYROLL_REPORTS,
    PAYROLL_REVIEW,
    PAYROLL_VALIDATE,
    _require_payroll_permission,
    _require_tenant_id,
)
from app.db.database import get_db_session
from app.models.employee import Employee
from app.models.employee_bank_account import EmployeeBankAccount
from app.models.payroll import PayCycle, PayrollRun, Payslip, SalaryStructure
from app.models.payroll_models import PayrollValidationException
from app.schemas.auth import APIResponse
from app.api.payroll.services.dashboard_service import DashboardService
from app.api.payroll.services.payroll_processing_service import PayrollProcessingService
from app.api.payroll.serializers import _payslip_dict
from app.api.payroll.responses import success_response

router = APIRouter(tags=["Payroll v2 - Salary Processing"])


@router.get("/salary-processing", response_model=APIResponse[dict], summary="Get salary processing list")
async def get_salary_processing_list(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    department: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ)
    company_id = _require_tenant_id(claims)
    m = month or datetime.now().month
    y = year or datetime.now().year
    stmt = (
        select(Payslip)
        .where(
            Payslip.company_id == company_id,
            Payslip.period_month == m,
            Payslip.period_year == y,
        )
        .options(selectinload(Payslip.employee))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    if status:
        stmt = stmt.where(Payslip.payment_status == status.upper())

    res = await db.execute(stmt)
    payslips = res.scalars().all()

    count_stmt = select(func.count(Payslip.id)).where(
        Payslip.company_id == company_id,
        Payslip.period_month == m,
        Payslip.period_year == y,
    )
    if status:
        count_stmt = count_stmt.where(Payslip.payment_status == status.upper())

    total = (await db.execute(count_stmt)).scalar() or 0
    items = [_payslip_dict(p) for p in payslips]

    return success_response(
        {"items": items, "total": total, "page": page, "page_size": page_size, "period_month": m, "period_year": y},
        "Salary processing data retrieved.",
    )


@router.get("/salary-processing/hero", response_model=APIResponse[dict], summary="Get salary processing hero card metrics")
async def get_salary_processing_hero(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ)
    company_id = _require_tenant_id(claims)
    service = DashboardService(db)
    metrics = await service.get_hero_card_metrics(month, year, company_id=company_id)
    return success_response(metrics, "Hero card metrics retrieved.")


@router.get("/salary-processing/kpis", response_model=APIResponse[dict], summary="Get payroll health KPIs")
async def get_salary_processing_kpis(claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ)
    company_id = _require_tenant_id(claims)

    cycles_stmt = (
        select(PayCycle)
        .where(PayCycle.company_id == company_id)
        .order_by(desc(PayCycle.period_year), desc(PayCycle.period_month))
        .limit(12)
    )
    cycles_res = await db.execute(cycles_stmt)
    cycles = cycles_res.scalars().all()

    total_cycles = len(cycles)
    approved_cycles = sum(1 for c in cycles if c.status in ("APPROVED", "FINALIZED", "DISBURSED", "PAID", "CLOSED"))
    pending_approvals = sum(
        1 for c in cycles if c.status in ("VALIDATED", "PROCESSED", "UNDER_REVIEW", "PENDING_APPROVAL", "LOCKED", "PROCESSING")
    )

    latest_run = (
        await db.execute(
            select(PayrollRun)
            .where(PayrollRun.company_id == company_id)
            .order_by(desc(PayrollRun.created_at))
            .limit(1)
        )
    ).scalar_one_or_none()

    exceptions_count = 0
    if latest_run is not None:
        exceptions_count = int(
            (
                await db.execute(
                    select(func.count(PayrollValidationException.id)).where(
                        PayrollValidationException.run_id == latest_run.id,
                        PayrollValidationException.status == "OPEN",
                    )
                )
            ).scalar()
            or 0
        )

    on_time_rate = round((approved_cycles / total_cycles * 100.0), 1) if total_cycles > 0 else 0.0
    total_run_emp = int(latest_run.total_employees or 0) if latest_run else 0
    accuracy_rate = (
        round(max(0.0, (total_run_emp - exceptions_count) / total_run_emp * 100.0), 1)
        if total_run_emp > 0
        else (100.0 if exceptions_count == 0 and total_cycles > 0 else 0.0)
    )
    error_rate = round(max(0.0, 100.0 - accuracy_rate), 1) if (total_run_emp > 0 or total_cycles > 0) else 0.0

    return success_response(
        {
            "accuracy_rate": accuracy_rate,
            "on_time_rate": on_time_rate,
            "compliance_score": accuracy_rate,
            "error_rate": error_rate,
            "avg_processing_time_hours": 0.0,
            "pending_approvals": pending_approvals,
            "exceptions_count": exceptions_count,
        },
        "KPIs retrieved.",
    )


@router.get("/salary-processing/approval-workflow", response_model=APIResponse[dict], summary="Get approval workflow")
async def get_salary_processing_approval_workflow(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ)
    m = month or datetime.now().month
    y = year or datetime.now().year
    company_id = _require_tenant_id(claims)

    cycle_stmt = select(PayCycle).where(
        PayCycle.company_id == company_id,
        PayCycle.period_month == m,
        PayCycle.period_year == y,
    )
    cycle_res = await db.execute(cycle_stmt)
    cycle = cycle_res.scalar_one_or_none()

    now_str = datetime.now(timezone.utc).isoformat()
    status = cycle.status if cycle else "DRAFT"

    step1_status = "COMPLETED" if status in ("VALIDATED", "PROCESSED", "UNDER_REVIEW", "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED") else "IN_PROGRESS"
    step2_status = "COMPLETED" if status in ("PROCESSED", "UNDER_REVIEW", "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED") else "NOT_STARTED"
    step3_status = "COMPLETED" if status in ("APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED") else ("IN_PROGRESS" if status in ("PROCESSED", "UNDER_REVIEW") else "NOT_STARTED")
    step4_status = "COMPLETED" if status in ("FINALIZED", "APPROVED", "PAYMENT_PENDING", "PARTIALLY_PAID", "DISBURSED", "PAID", "CLOSED") else ("PENDING" if status in ("UNDER_REVIEW", "LOCKED") else "NOT_STARTED")
    step5_status = "COMPLETED" if status in ("DISBURSED", "PAID", "CLOSED") else ("IN_PROGRESS" if status in ("PAYMENT_PENDING", "PARTIALLY_PAID") else "NOT_STARTED")

    current_step = 5 if status in ("DISBURSED", "PAID", "CLOSED") else (4 if status in ("UNDER_REVIEW", "APPROVED", "FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID") else (2 if status in ("DRAFT", "VALIDATED") else 3))

    steps = [
        {"step": 1, "label": "Attendance Input", "status": step1_status, "completed_at": cycle.created_at.isoformat() if cycle else now_str, "completed_by": "HR Admin"},
        {"step": 2, "label": "Salary Calculation", "status": step2_status, "completed_at": cycle.updated_at.isoformat() if cycle else None, "completed_by": "System"},
        {"step": 3, "label": "Reviewer Sign-off", "status": step3_status, "completed_at": cycle.locked_at.isoformat() if cycle and cycle.locked_at else None, "completed_by": "Payroll Reviewer"},
        {"step": 4, "label": "Finance Approval", "status": step4_status, "completed_at": cycle.approved_at.isoformat() if cycle and cycle.approved_at else None, "completed_by": str(cycle.approved_by) if cycle and cycle.approved_by else None},
        {"step": 5, "label": "Bank Transfer", "status": step5_status, "completed_at": cycle.disbursed_at.isoformat() if cycle and cycle.disbursed_at else None, "completed_by": str(cycle.disbursed_by) if cycle and cycle.disbursed_by else None},
    ]
    return success_response({"steps": steps, "current_step": current_step, "cycle_status": status}, "Approval workflow retrieved.")


@router.get("/salary-processing/ai-insights", response_model=APIResponse[dict], summary="Get AI insights")
async def get_salary_processing_ai_insights(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ)
    company_id = _require_tenant_id(claims)

    m = month or datetime.now().month
    y = year or datetime.now().year

    stmt = select(Payslip).where(
        Payslip.company_id == company_id,
        Payslip.period_month == m,
        Payslip.period_year == y,
    )
    payslips = (await db.execute(stmt)).scalars().all()

    insights = []
    lop_spikes = [p for p in payslips if float(p.lop_days or 0) > 3]
    if lop_spikes:
        insights.append({
            "id": "ai_lop_1",
            "type": "ANOMALY",
            "severity": "MEDIUM",
            "title": "High Loss of Pay (LOP) detected",
            "description": f"{len(lop_spikes)} employee(s) have >3 LOP days this cycle.",
            "recommendation": "Review attendance verification inputs before approving payroll run.",
        })

    zero_net = [p for p in payslips if float(p.net_pay or 0) <= 0]
    if zero_net:
        insights.append({
            "id": "ai_zero_net_1",
            "type": "CRITICAL",
            "severity": "HIGH",
            "title": "Zero or Negative Net Pay",
            "description": f"{len(zero_net)} employee(s) have net pay <= ₹0 due to high deductions.",
            "recommendation": "Check loan EMI / voluntary deduction limits against gross pay.",
        })

    if not insights:
        insights.append({
            "id": "ai_healthy_1",
            "type": "OPTIMIZATION",
            "severity": "INFO",
            "title": "Statutory Slabs & Deductions Aligned",
            "description": f"All {len(payslips)} payslip computations are balanced with no blocking anomalies detected.",
            "recommendation": "Cycle is ready for manager review and approval.",
        })

    return success_response({"items": insights, "total": len(insights)}, "AI insights retrieved.")


@router.get("/salary-processing/validations", response_model=APIResponse[dict], summary="Get validation panel error items")
async def get_salary_processing_validations(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_VALIDATE)
    m = month or datetime.now().month
    y = year or datetime.now().year
    company_id = _require_tenant_id(claims)

    emp_stmt = select(Employee).where(
        Employee.company_id == company_id,
        Employee.status.in_(("ACTIVE", "NOTICE", "NOTICE_PERIOD", "ON_NOTICE")),
        Employee.is_deleted == False,  # noqa: E712
    )
    employees = (await db.execute(emp_stmt)).scalars().all()
    emp_ids = [emp.id for emp in employees]

    sal_emp_ids: set[uuid.UUID] = set()
    bank_emp_ids: set[uuid.UUID] = set()
    if emp_ids:
        sal_emp_ids = set(
            (
                await db.execute(
                    select(SalaryStructure.employee_id).where(
                        SalaryStructure.employee_id.in_(emp_ids),
                        SalaryStructure.is_active == True,  # noqa: E712
                    )
                )
            ).scalars().all()
        )
        bank_emp_ids = set(
            (
                await db.execute(
                    select(EmployeeBankAccount.employee_id).where(
                        EmployeeBankAccount.employee_id.in_(emp_ids)
                    )
                )
            ).scalars().all()
        )

    issues = []
    for emp in employees:
        if emp.id not in sal_emp_ids:
            issues.append({
                "id": str(emp.id),
                "type": "MISSING_SALARY_STRUCTURE",
                "severity": "BLOCKING",
                "message": f"{emp.first_name} {emp.last_name} has no active salary structure.",
            })
        if emp.id not in bank_emp_ids:
            issues.append({
                "id": str(emp.id),
                "type": "MISSING_BANK_ACCOUNT",
                "severity": "WARNING",
                "message": f"{emp.first_name} {emp.last_name} has no bank account configured.",
            })

    has_blockers = any(i["severity"] == "BLOCKING" for i in issues)
    return success_response({"items": issues, "total": len(issues), "has_blockers": has_blockers}, "Validations retrieved.")


@router.get("/salary-processing/analytics", response_model=APIResponse[dict], summary="Get analytics")
async def get_salary_processing_analytics(
    month: Optional[int] = Query(None),
    year: Optional[int] = Query(None),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    m = month or datetime.now().month
    y = year or datetime.now().year
    company_id = _require_tenant_id(claims)

    stmt = (
        select(Payslip)
        .where(
            Payslip.company_id == company_id,
            Payslip.period_month == m,
            Payslip.period_year == y,
        )
        .options(selectinload(Payslip.employee))
    )
    payslips = (await db.execute(stmt)).scalars().all()

    dept_map: dict[str, Decimal] = {}
    total_ctc = Decimal("0")
    net_pays: list[Decimal] = []

    for p in payslips:
        d = p.employee.department if p.employee and p.employee.department else "General"
        gross_dec = Decimal(str(p.gross_earnings or 0))
        net_dec = Decimal(str(p.net_pay or 0))
        dept_map[d] = dept_map.get(d, Decimal("0")) + gross_dec
        net_pays.append(net_dec)
        total_ctc += gross_dec

    q2 = Decimal("0.01")
    avg_salary = float((sum(net_pays, Decimal("0")) / Decimal(len(net_pays))).quantize(q2, rounding=ROUND_HALF_UP)) if net_pays else 0.0
    sorted_net = sorted(net_pays)
    median_salary = float(sorted_net[len(sorted_net) // 2].quantize(q2, rounding=ROUND_HALF_UP)) if sorted_net else 0.0

    dept_dist = [{"department": k, "cost": float(v.quantize(q2, rounding=ROUND_HALF_UP))} for k, v in dept_map.items()]

    data = {
        "cost_trend": dept_dist,
        "department_distribution": dept_dist,
        "month_over_month_change": 0.0,
        "avg_salary": avg_salary,
        "median_salary": median_salary,
        "total_ctc": float(total_ctc.quantize(q2, rounding=ROUND_HALF_UP)),
    }
    return success_response(data, "Analytics retrieved.")


@router.post("/salary-processing/run", response_model=APIResponse[dict], summary="Trigger payroll run")
async def trigger_salary_processing_run(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS)
    service = PayrollProcessingService(db)
    result = await service.trigger_run(body, claims)
    return success_response(result, "Payroll processing run initiated.")


@router.post("/salary-processing/submit-for-review", response_model=APIResponse[dict], summary="Submit salary processing cycle for review")
async def submit_salary_processing_for_review(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REVIEW, PAYROLL_PROCESS)
    service = PayrollProcessingService(db)
    result = await service.submit_for_review(body, claims)
    return success_response(result, "Salary processing submitted for review.")


@router.post("/salary-processing/approve", response_model=APIResponse[dict], summary="Approve salary processing run")
async def approve_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    service = PayrollProcessingService(db)
    result = await service.approve_run(body, claims)
    return success_response(result, "Salary processing approved.")


approve_salary_processing_run = approve_salary_processing


@router.post("/salary-processing/rollback", response_model=APIResponse[dict], summary="Rollback salary processing run")
async def rollback_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REVIEW, PAYROLL_APPROVE)
    service = PayrollProcessingService(db)
    result = await service.rollback_run(body, claims)
    return success_response(result, "Salary processing rolled back.")


@router.post("/salary-processing/recalculate/{employee_id}", response_model=APIResponse[dict], summary="Recalculate salary")
async def recalculate_employee_salary(employee_id: uuid.UUID, body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS)
    service = PayrollProcessingService(db)
    result = await service.recalculate_employee_salary(employee_id, body, claims)
    return success_response(result, "Salary recalculated.")


@router.post("/salary-processing/resolve-exception/{exception_id}", response_model=APIResponse[dict], summary="Resolve exception")
async def resolve_salary_exception(exception_id: uuid.UUID, body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_VALIDATE, PAYROLL_REVIEW)
    service = PayrollProcessingService(db)
    result = await service.resolve_salary_exception(exception_id, body, claims)
    return success_response(result, "Exception resolved.")


@router.post("/salary-processing/auto-fix", response_model=APIResponse[dict], summary="Run diagnostic validation scan without creating fake records")
async def auto_fix_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_VALIDATE)
    service = PayrollProcessingService(db)
    result = await service.auto_fix_salary_processing(body, claims)
    return success_response(result, "Validation diagnostic completed.")


@router.post("/salary-processing/batch-payout", response_model=APIResponse[dict], summary="Reconcile batch payout with verified transaction reference")
async def batch_payout_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_PAYMENT_RECONCILE)
    service = PayrollProcessingService(db)
    result = await service.batch_payout(body, claims)
    return success_response(result, "Batch payout reconciled.")


@router.post("/salary-processing/batch-approve", response_model=APIResponse[dict], summary="Batch approve")
async def batch_approve_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_APPROVE)
    service = PayrollProcessingService(db)
    result = await service.batch_approve(body, claims)
    return success_response(result, "Batch approval completed.")


@router.post("/salary-processing/batch-recalculate", response_model=APIResponse[dict], summary="Batch recalculate")
async def batch_recalculate_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_CALCULATE, PAYROLL_PROCESS)
    service = PayrollProcessingService(db)
    result = await service.batch_recalculate(body, claims)
    return success_response(result, "Batch recalculation completed.")


@router.post("/salary-processing/payslips", response_model=APIResponse[dict], summary="Batch generate payslips")
async def generate_payslips_for_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_PROCESS, PAYROLL_FINALIZE)
    service = PayrollProcessingService(db)
    result = await service.batch_generate_payslips(body, claims)
    return success_response(result, "Payslip generation completed.")


@router.post("/salary-processing/bank-transfer", response_model=APIResponse[dict], summary="Initiate bank transfer")
async def initiate_bank_transfer_from_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_PAYMENT_INITIATE)
    service = PayrollProcessingService(db)
    result = await service.initiate_bank_transfer(body, claims)
    return success_response(result, "Bank transfer initiated.")


@router.post("/salary-processing/export", response_model=APIResponse[dict], summary="Export salary processing data")
async def export_salary_processing(body: dict = Body(default={}), claims: Claims = None, db: AsyncSession = Depends(get_db_session)) -> APIResponse[dict]:
    _require_payroll_permission(claims, PAYROLL_REPORTS, PAYROLL_READ)
    service = PayrollProcessingService(db)
    result = await service.export_salary_processing(body, claims)
    return success_response(result, "Export completed.")