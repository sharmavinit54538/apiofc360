"""Employee Payroll router for Payroll v2."""

from __future__ import annotations

import uuid
from typing import Any, Optional
from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    PAYROLL_APPROVE,
    PAYROLL_PAYMENT_INITIATE,
    PAYROLL_PAYMENT_RECONCILE,
    PAYROLL_PAYSLIP_SELF,
    PAYROLL_PROCESS,
    PAYROLL_READ,
    PAYROLL_SALARY_MANAGE,
    _require_payroll_permission,
    _require_tenant_id,
    _role,
    _uid,
    resolve_payroll_permissions,
)
from app.db.database import get_db_session
from app.models.employee import Employee
from app.schemas.payroll_v2.compensation import EmployeeCompensationRevisionCreateRequest
from app.schemas.payroll_v2.employee_payroll import RevealBankAccountRequest
from app.services.payroll.compensation_service import CompensationService
from app.services.payroll.employee_payroll_service import EmployeePayrollService
from app.services.payroll.payslip_service import PayslipService

router = APIRouter(tags=["Payroll v2 - Employee Payroll"])


_PAYROLL_SCOPE_EMPLOYEE_COLUMNS = (
    Employee.id,
    Employee.company_id,
    Employee.user_id,
    Employee.is_deleted,
)


def _ok(data: Any, message: str = "Operation successful") -> dict[str, Any]:
    return {"success": True, "data": data, "message": message}


class EmployeePayrollMasterUpdateRequest(BaseModel):
    bank_account_holder_name: Optional[str] = Field(default=None, max_length=150)
    bank_account_number: Optional[str] = Field(default=None, max_length=50)
    bank_name: Optional[str] = Field(default=None, max_length=150)
    ifsc_code: Optional[str] = Field(default=None, max_length=20)
    bank_branch: Optional[str] = Field(default=None, max_length=100)
    account_type: Optional[str] = Field(default=None, max_length=20)
    bank_verified: Optional[bool] = None
    pan_number: Optional[str] = Field(default=None, max_length=20)
    pan: Optional[str] = Field(default=None, max_length=20)
    uan_number: Optional[str] = Field(default=None, max_length=20)
    uan: Optional[str] = Field(default=None, max_length=20)
    esic_number: Optional[str] = Field(default=None, max_length=30)
    applicable_pt_state: Optional[str] = Field(default=None, max_length=50)
    payment_mode: Optional[str] = Field(default=None, max_length=20)
    annual_ctc_paise: Optional[int] = Field(default=None, ge=0)
    ctc_calculation_mode: Optional[str] = Field(default=None, max_length=32)
    compensation_effective_date: Optional[str] = None
    payroll_eligible: Optional[bool] = None
    reason: Optional[str] = Field(default=None, max_length=255)


# GET /api/v2/payroll/employees/readiness (registered BEFORE /employees/{employeeId}/...)
@router.get("/employees/readiness", summary="Evaluate payroll readiness and population status breakdown")
async def get_employee_payroll_readiness(
    month: Optional[int] = Query(None, ge=1, le=12),
    year: Optional[int] = Query(None, ge=2000, le=2100),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    from app.api.payroll.repositories.payroll_repository import PayrollRepository
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE, PAYROLL_PROCESS)
    c_uuid = _require_tenant_id(claims)
    repo = PayrollRepository(db)
    period, target_m, target_y = await repo.resolve_period(company_id=c_uuid, month=month, year=year)
    runs = await repo.get_period_runs(company_id=c_uuid, period=period, month=target_m, year=target_y)
    data = await repo.get_readiness_and_approvals(
        company_id=c_uuid, period=period, month=target_m, year=target_y, runs=runs
    )
    return _ok(data, "Payroll readiness checks completed successfully")


async def _resolve_current_employee(session: AsyncSession, claims: Claims) -> Optional[Employee]:
    user_id = _uid(claims)
    if not user_id:
        return None
    company_id_str = claims.get("company_id") if isinstance(claims, dict) else None
    c_uuid = uuid.UUID(str(company_id_str)) if company_id_str else None
    stmt = (
        select(Employee)
        .options(load_only(*_PAYROLL_SCOPE_EMPLOYEE_COLUMNS))
        .where(Employee.user_id == user_id, Employee.is_deleted == False)  # noqa: E712
    )
    if c_uuid is not None:
        stmt = stmt.where(Employee.company_id == c_uuid)
    emp = (await session.execute(stmt)).scalar_one_or_none()
    if not emp:
        stmt2 = (
            select(Employee)
            .options(load_only(*_PAYROLL_SCOPE_EMPLOYEE_COLUMNS))
            .where(Employee.id == user_id, Employee.is_deleted == False)  # noqa: E712
        )
        if c_uuid is not None:
            stmt2 = stmt2.where(Employee.company_id == c_uuid)
        emp = (await session.execute(stmt2)).scalar_one_or_none()
    return emp


async def _authorize_employee_scope(
    session: AsyncSession, employee_id: uuid.UUID, claims: Claims, *, action_label: str = "records"
) -> Employee:
    c_uuid = _require_tenant_id(claims)
    effective = resolve_payroll_permissions(claims)
    is_payroll_staff = bool(
        effective & {PAYROLL_READ, PAYROLL_SALARY_MANAGE, PAYROLL_PROCESS}
    )
    if not is_payroll_staff:
        caller_emp = await _resolve_current_employee(session, claims)
        if not caller_emp or caller_emp.id != employee_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Forbidden: You can only view your own {action_label}.",
            )
        return caller_emp

    emp_stmt = (
        select(Employee)
        .options(load_only(*_PAYROLL_SCOPE_EMPLOYEE_COLUMNS))
        .where(
            Employee.id == employee_id,
            Employee.company_id == c_uuid,
            Employee.is_deleted == False,  # noqa: E712
        )
    )
    emp = (await session.execute(emp_stmt)).scalar_one_or_none()
    if not emp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Employee not found in your organization.",
        )
    return emp


# GET /api/v2/payroll/employee/dashboard
@router.get("/employee/dashboard", summary="Get dashboard summary for current employee")
async def get_current_employee_dashboard(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYSLIP_SELF, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    emp = await _resolve_current_employee(db, claims)
    if not emp:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No employee profile linked to the authenticated account.",
        )

    if emp.company_id != c_uuid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-organization access denied.")

    data = await EmployeePayrollService.get_dashboard(
        session=db, employee_id=emp.id, company_id=c_uuid
    )
    return _ok(data, "Employee dashboard retrieved successfully")


# GET /api/v2/payroll/employee/provision-slips
@router.get("/employee/provision-slips", summary="Get provision slips for current employee")
async def get_current_employee_provision_slips(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYSLIP_SELF, PAYROLL_READ)
    c_uuid = _require_tenant_id(claims)
    emp = await _resolve_current_employee(db, claims)
    if not emp:
        return _ok([], "No provision slips found")
    if emp.company_id != c_uuid:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-organization access denied.")

    slips = await PayslipService.list_provision_slips(session=db, employee_id=emp.id)
    res = [
        {
            "id": str(s.id),
            "slip_number": s.slip_number,
            "employee_id": str(s.employee_id),
            "period_month": s.period_month,
            "period_year": s.period_year,
            "gross_earnings_paise": s.gross_earnings_paise,
            "total_deductions_paise": s.total_deductions_paise,
            "net_pay_paise": s.net_pay_paise,
            "status": s.status,
            "pdf_path": s.pdf_path,
            "breakup": s.breakup,
            "created_at": s.created_at.isoformat() if s.created_at else None,
        }
        for s in slips
    ]
    return _ok(res, "Provision slips retrieved successfully")


# GET /api/v2/payroll/employees/{employeeId}/compensation
@router.get("/employees/{employeeId}/compensation", summary="Get compensation details for an employee")
async def get_employee_compensation(
    employeeId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYSLIP_SELF, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    await _authorize_employee_scope(db, employeeId, claims, action_label="compensation details")
    try:
        comp = await CompensationService.get_employee_compensation(db, employee_id=employeeId, company_id=c_uuid)
        breakdown = await CompensationService.build_compensation_breakdown(db, comp=comp, company_id=c_uuid)
        return _ok(breakdown, "Employee compensation retrieved successfully")
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        from sqlalchemy import select
        from app.models.employee import Employee
        from app.services.letter_service import resolve_employee_annual_ctc

        emp = (
            await db.execute(
                select(Employee).where(
                    Employee.id == employeeId,
                    Employee.company_id == c_uuid,
                    Employee.is_deleted == False,  # noqa: E712
                )
            )
        ).scalar_one_or_none()
        if emp is None:
            raise
        annual_ctc = await resolve_employee_annual_ctc(db, emp)
        monthly_ctc = round(annual_ctc / 12.0, 2) if annual_ctc else 0.0
        return _ok(
            {
                "employee_id": str(employeeId),
                "company_id": str(c_uuid),
                "annual_ctc": annual_ctc,
                "monthly_ctc": monthly_ctc,
                "currency": "INR",
                "configured": annual_ctc > 0,
                "components": [],
            },
            "Employee compensation retrieved successfully",
        )


# POST /api/v2/payroll/employees/{employeeId}/compensation/revisions
@router.post(
    "/employees/{employeeId}/compensation/revisions",
    status_code=status.HTTP_201_CREATED,
    summary="Create a pending compensation revision for an employee",
)
async def create_employee_compensation_revision(
    employeeId: uuid.UUID,
    payload: EmployeeCompensationRevisionCreateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    await _authorize_employee_scope(db, employeeId, claims, action_label="compensation revisions")
    user_id = _uid(claims)
    rev = await CompensationService.create_compensation_revision(
        session=db,
        employee_id=employeeId,
        company_id=c_uuid,
        new_ctc_annual_paise=payload.new_ctc_annual_paise,
        effective_date=payload.effective_date,
        reason=payload.reason,
        notes=payload.notes,
        user_id=user_id,
    )
    return _ok({
        "id": str(rev.id),
        "employee_id": str(rev.employee_id),
        "current_ctc_annual_paise": rev.current_ctc_annual_paise,
        "new_ctc_annual_paise": rev.new_ctc_annual_paise,
        "effective_date": str(rev.effective_date),
        "reason": rev.reason,
        "notes": rev.notes,
        "status": rev.status,
    }, "Compensation revision created successfully")


# GET /api/v2/payroll/employees/{employeeId}/payslips
@router.get("/employees/{employeeId}/payslips", summary="Get payslips for an employee")
async def get_employee_payslips_v2(
    employeeId: uuid.UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    from app.api.payroll.permissions import _is_payslip_admin_authorized

    _require_payroll_permission(claims, PAYROLL_PAYSLIP_SELF, PAYROLL_READ, PAYROLL_PROCESS)
    c_uuid = _require_tenant_id(claims)
    if not await _is_payslip_admin_authorized(db, claims, c_uuid):
        caller_emp = await _resolve_current_employee(db, claims)
        if not caller_emp or caller_emp.id != employeeId:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: You can only view your own payslips.",
            )
    else:
        await _authorize_employee_scope(db, employeeId, claims, action_label="payslips")
    res = await PayslipService.get_employee_payslips(db, employee_id=employeeId, page=page, limit=limit)
    items_data = [
        {
            "id": str(p.id),
            "run_id": str(p.payroll_run_id),
            "payroll_run_id": str(p.payroll_run_id),
            "employee_id": str(p.employee_id),
            "payslip_number": p.payslip_number,
            "period": f"{p.period_month:02d}/{p.period_year}",
            "period_month": p.period_month,
            "period_year": p.period_year,
            "paid_days": float(p.paid_days),
            "lop_days": float(p.lop_days),
            "gross_earnings": float(p.gross_earnings),
            "total_deductions": float(p.total_deductions),
            "net_pay": float(p.net_pay),
            "gross_earnings_paise": int(p.gross_earnings * 100),
            "total_deductions_paise": int(p.total_deductions * 100),
            "net_pay_paise": int(p.net_pay * 100),
            "payment_status": p.payment_status,
            "pdf_path": p.pdf_path,
        }
        for p in res["items"]
    ]
    return _ok({
        "items": items_data,
        "total": res["total"],
        "page": res["page"],
        "limit": res["limit"],
    }, "Employee payslips retrieved successfully")


# POST /api/v2/payroll/employees/{employeeId}/reveal-bank-account
@router.post("/employees/{employeeId}/reveal-bank-account", summary="Reveal sensitive bank account details")
async def reveal_employee_bank_account(
    employeeId: uuid.UUID,
    payload: RevealBankAccountRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(
        claims,
        PAYROLL_READ,
        PAYROLL_SALARY_MANAGE,
        PAYROLL_PAYMENT_INITIATE,
        PAYROLL_PAYMENT_RECONCILE,
    )
    user_id = _uid(claims)
    user_role = _role(claims)
    c_uuid = _require_tenant_id(claims)

    revealed = await EmployeePayrollService.reveal_bank_account(
        session=db,
        employee_id=employeeId,
        reason=payload.reason,
        user_id=user_id,
        user_role=user_role,
        company_id=c_uuid,
    )
    return _ok(revealed, "Bank account details revealed successfully")


@router.get("/employees/{employeeId}/master", summary="Get employee payroll master data (masked)")
async def get_employee_payroll_master_v2(
    employeeId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_PAYSLIP_SELF, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    await _authorize_employee_scope(db, employeeId, claims, action_label="payroll master data")
    data = await EmployeePayrollService.get_employee_master(
        db, employee_id=employeeId, company_id=c_uuid
    )
    return _ok(data, "Employee payroll master data retrieved successfully")


@router.put("/employees/{employeeId}/master", summary="Update employee payroll master data & banking")
async def update_employee_payroll_master_v2(
    employeeId: uuid.UUID,
    payload: EmployeePayrollMasterUpdateRequest,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    data = await EmployeePayrollService.update_employee_master(
        db,
        employee_id=employeeId,
        company_id=c_uuid,
        payload=payload.model_dump(exclude_unset=True),
        actor_id=_uid(claims),
        actor_role=_role(claims),
    )
    return _ok(data, "Employee payroll master data updated successfully")


@router.get("/employees/{employeeId}/master/history", summary="Get masked employee payroll banking/master change history")
async def get_employee_payroll_master_history_v2(
    employeeId: uuid.UUID,
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    _require_payroll_permission(claims, PAYROLL_READ, PAYROLL_SALARY_MANAGE)
    c_uuid = _require_tenant_id(claims)
    history = await EmployeePayrollService.get_employee_master_history(
        db, employee_id=employeeId, company_id=c_uuid
    )
    return _ok(history, "Employee payroll master change history retrieved successfully")
