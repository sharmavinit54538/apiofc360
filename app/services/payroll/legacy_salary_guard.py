"""Conservative V1/V2 salary ownership bridge. No posted-record deletion.

This is a hold, not a reversal or a migration of historical postings. V1 covers
all legal entities for a tenant/month. All callers keep the shared transaction
lock until the outer commit. Legacy records with ambiguous scope fail closed.
"""
from datetime import date
from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from app.models.employee import Employee
from app.models.payroll import AdvanceLoan, AdvanceLoanInstallment, PayCycle, PayrollRun, Payslip
from app.models.payroll_models import PayrollPeriod, PayrollRunEmployee, PayrollFinancialReservation, PayrollPaymentTransaction, PaymentBatch
from app.services.payroll.attendance_integration_service import _table_available
from app.services.payroll.salary_ownership_service import SalaryOwnershipService as S


def conflict():
    raise HTTPException(409, detail={"code": "LEGACY_SALARY_RECONCILIATION_REQUIRED",
        "message": "Existing payroll or financial evidence requires reconciliation. No destructive recalculation or rollback is allowed."})


async def guard_legacy_period(session, *, company_id, year, month, cycle_id=None):
    if type(year) is not int or type(month) is not int or not 1 <= month <= 12 or not 1 <= year <= 9999:
        raise HTTPException(422, "Invalid payroll period.")
    start = date(year, month, 1)
    end = S.month_end(start)
    await S.acquire(session, company_id=company_id, start=start, end=end)
    # Inspect both the slip scope and authoritative employee tenant: corrupt
    # legacy NULL or foreign company metadata must not hide a salary posting.
    if await session.scalar(select(Payslip.id).join(Employee, Employee.id == Payslip.employee_id).where(
        or_(Payslip.company_id == company_id, Employee.company_id == company_id),
        Payslip.period_year == year, Payslip.period_month == month).limit(1)) is not None:
        conflict()
    if await _table_available(session, "payroll_run_employees") and await _table_available(session, "payroll_periods"):
        if await session.scalar(select(PayrollRunEmployee.id).join(PayrollRun, PayrollRun.id == PayrollRunEmployee.run_id)
            .outerjoin(PayrollPeriod, PayrollPeriod.id == PayrollRun.period_id).join(Employee, Employee.id == PayrollRunEmployee.employee_id)
            .where(or_(PayrollRun.company_id == company_id, PayrollRunEmployee.company_id == company_id, Employee.company_id == company_id),
                or_(and_(PayrollRun.period_year == year, PayrollRun.period_month == month),
                    and_(PayrollPeriod.start_date <= end, PayrollPeriod.end_date >= start))).limit(1)) is not None:
            conflict()
    # Include historical instalments without pay_cycle_id (V2 writers).
    if await session.scalar(select(AdvanceLoanInstallment.id).join(AdvanceLoan, AdvanceLoan.id == AdvanceLoanInstallment.loan_id)
        .join(Employee, Employee.id == AdvanceLoan.employee_id).where(
            or_(AdvanceLoan.company_id == company_id, Employee.company_id == company_id),
            AdvanceLoanInstallment.period_year == year, AdvanceLoanInstallment.period_month == month).limit(1)) is not None:
        conflict()
    if await session.scalar(select(PayCycle.id).where(PayCycle.company_id == company_id,
        PayCycle.period_year == year, PayCycle.period_month == month,
        or_(PayCycle.total_employees > 0, PayCycle.total_gross != 0, PayCycle.total_deductions != 0, PayCycle.total_net != 0,
            PayCycle.total_bonuses != 0, PayCycle.total_reimbursements != 0)).limit(1)) is not None:
        conflict()
    # A V2 run is a distinct owner, even if it has no postings yet.
    if await session.scalar(select(PayrollRun.id).where(PayrollRun.company_id == company_id,
        PayrollRun.period_year == year, PayrollRun.period_month == month,
        or_(PayrollRun.period_id.is_not(None), PayrollRun.status.notin_(("DRAFT", "VALIDATED", "FAILED", "PROCESSING")))).limit(1)) is not None:
        conflict()
    if cycle_id is not None:
        for model, column in ((PayrollFinancialReservation, PayrollFinancialReservation.payroll_run_id),
                              (PayrollPaymentTransaction, PayrollPaymentTransaction.run_id),
                              (PaymentBatch, PaymentBatch.run_id)):
            if await _table_available(session, model.__tablename__) and await session.scalar(select(model.id).where(column == cycle_id).limit(1)) is not None:
                conflict()
    return start, end


async def guard_v2_against_legacy(session, *, company_id, start, end, labelled_month):
    if not await _table_available(session, "pay_cycles"):
        return
    for month in S.lock_months(start, end, labelled_month):
        # A V1 run with no canonical period and any persisted salary evidence
        # cannot be silently replaced by V2, even if unpaid or cancelled.
        if await session.scalar(select(Payslip.id).join(PayrollRun, PayrollRun.id == Payslip.payroll_run_id)
            .where(PayrollRun.period_id.is_(None), PayrollRun.company_id == company_id,
                Payslip.period_year == month.year, Payslip.period_month == month.month).limit(1)) is not None:
            conflict()
        if await session.scalar(select(AdvanceLoanInstallment.id).join(PayCycle, PayCycle.id == AdvanceLoanInstallment.pay_cycle_id)
            .where(PayCycle.company_id == company_id, AdvanceLoanInstallment.period_year == month.year,
                AdvanceLoanInstallment.period_month == month.month).limit(1)) is not None:
            conflict()
        if await session.scalar(select(PayCycle.id).where(PayCycle.company_id == company_id,
            PayCycle.period_year == month.year, PayCycle.period_month == month.month,
            or_(PayCycle.total_employees > 0, PayCycle.total_gross != 0, PayCycle.total_deductions != 0, PayCycle.total_net != 0)).limit(1)) is not None:
            conflict()
