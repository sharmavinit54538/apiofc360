"""Main aggregated APIRouter for Payroll v2 (78+ Endpoints)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.payroll.dependencies import Claims
from app.api.payroll.permissions import (
    ALL_PAYROLL_PERMISSIONS,
    _raw_role_str,
    _require_authenticated,
    require_platform_super_admin_metrics,
    resolve_payroll_permissions,
)
from app.db.database import get_db_session
from app.models.company import Company
from app.models.payroll import PayrollRun, Payslip
from app.api.v2.payroll.accounting import router as accounting_router
from app.api.v2.payroll.automation import router as automation_router
from app.api.v2.payroll.cheque_cash_payments import router as cheque_cash_payments_router
from app.api.v2.payroll.company_bank import router as company_bank_router
from app.api.v2.payroll.compensation import router as compensation_router
from app.api.v2.payroll.config import router as config_router
from app.api.v2.payroll.cycles import router as cycles_router
from app.api.v2.payroll.dashboard import router as dashboard_router
from app.api.v2.payroll.employee_payroll import router as employee_payroll_router
from app.api.v2.payroll.full_and_final import router as full_and_final_router
from app.api.v2.payroll.monitoring import router as monitoring_router
from app.api.v2.payroll.pay_components import router as pay_components_router
from app.api.v2.payroll.payment_batches import router as payment_batches_router
from app.api.v2.payroll.payslips import router as payslips_router
from app.api.v2.payroll.reports import router as reports_router
from app.api.v2.payroll.runs import router as runs_router
from app.api.v2.payroll.salary_processing import router as salary_processing_router
from app.api.v2.payroll.statutory import router as statutory_router
from app.api.v2.payroll.variable_inputs import router as variable_inputs_router

router = APIRouter(prefix="/payroll", tags=["Payroll v2"])


@router.get("/me/permissions", summary="Resolve current caller payroll RBAC permissions")
async def get_my_payroll_permissions(claims: Claims = None):
    verified = _require_authenticated(claims)
    role = _raw_role_str(verified) or "employee"
    perms = resolve_payroll_permissions(verified)
    return {
        "success": True,
        "data": {
            "role": role,
            "company_id": verified.get("company_id"),
            "is_super_admin": role == "super_admin",
            "permissions": sorted(perms),
            "all_defined_permissions": sorted(ALL_PAYROLL_PERMISSIONS),
            "capabilities": {p: (p in perms) for p in sorted(ALL_PAYROLL_PERMISSIONS)},
        },
        "message": "Payroll permissions resolved successfully",
    }


@router.get("/platform/metrics", summary="Platform-level aggregate payroll counts (Super Admin only; zero tenant financial/PII data)")
async def get_platform_payroll_metrics(
    claims: Claims = None,
    db: AsyncSession = Depends(get_db_session),
):
    require_platform_super_admin_metrics(claims)
    companies_count = (await db.scalar(select(func.count(Company.id)))) or 0
    total_runs = (await db.scalar(select(func.count(PayrollRun.id)))) or 0
    finalized_runs = (
        await db.scalar(
            select(func.count(PayrollRun.id)).where(
                PayrollRun.status.in_(("FINALIZED", "LOCKED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID"))
            )
        )
    ) or 0
    paid_runs = (
        await db.scalar(select(func.count(PayrollRun.id)).where(PayrollRun.status == "PAID"))
    ) or 0
    total_payslips = (await db.scalar(select(func.count(Payslip.id)))) or 0
    return {
        "success": True,
        "data": {
            "total_organizations": int(companies_count),
            "total_payroll_runs": int(total_runs),
            "finalized_payroll_runs": int(finalized_runs),
            "paid_payroll_runs": int(paid_runs),
            "total_payslips_issued": int(total_payslips),
        },
        "message": "Platform aggregate payroll metrics retrieved successfully",
    }

# Mount all domain sub-routers
router.include_router(accounting_router)
router.include_router(automation_router)
router.include_router(cheque_cash_payments_router)
router.include_router(company_bank_router)
router.include_router(compensation_router)
router.include_router(config_router)
router.include_router(cycles_router)
router.include_router(dashboard_router)
router.include_router(employee_payroll_router)
router.include_router(full_and_final_router)
router.include_router(payslips_router)
router.include_router(pay_components_router)
router.include_router(payment_batches_router)
router.include_router(monitoring_router)
router.include_router(reports_router)
router.include_router(runs_router)
router.include_router(salary_processing_router)
router.include_router(statutory_router)
router.include_router(variable_inputs_router)

__all__ = ["router"]
