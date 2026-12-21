"""Shared salary ownership coordination for the V2 calculation/finalization paths.

A PostgreSQL transaction advisory lock covers all legal entities in one tenant
and calendar month. The persisted payroll posting / finalized FnF is the claim;
this does NOT prove payment, transfer a liability, or implement salary proration.
Never release the lock before the outer transaction commits or rolls back.
SQLite is supported only for isolated non-concurrent tests.
"""
from __future__ import annotations

import calendar
import hashlib
import uuid
from datetime import date

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, text

from app.models.exit import EmployeeExit, FnfSettlement
from app.models.payroll import PayrollRun, Payslip
from app.models.payroll_models import FullAndFinalSettlement, PayrollPeriod, PayrollRunEmployee
from app.services.payroll.attendance_integration_service import _table_available


class SalaryOwnershipService:
    FINAL_FNF = ("FINALIZED", "PAYMENT_PENDING", "PARTIALLY_PAID", "PAID", "SETTLED", "COMPLETED")
    PAYMENT_CLAIMS = ("PAID", "PARTIALLY_PAID", "INITIATED", "PAYMENT_PENDING")

    @staticmethod
    def month_start(day: date) -> date:
        return date(day.year, day.month, 1)

    @staticmethod
    def month_end(day: date) -> date:
        return date(day.year, day.month, calendar.monthrange(day.year, day.month)[1])

    @classmethod
    def lock_months(cls, start: date, end: date, labelled_month: date | None = None):
        if end < start:
            raise HTTPException(status_code=422, detail="Invalid salary coverage dates.")
        first, last = cls.month_start(start), cls.month_start(end)
        count = (last.year - first.year) * 12 + last.month - first.month + 1
        if count > 24:
            raise HTTPException(status_code=409, detail="Salary coverage exceeds supported period; reconcile manually.")
        months = {date(first.year + (first.month - 1 + i) // 12,
                       (first.month - 1 + i) % 12 + 1, 1) for i in range(count)}
        if labelled_month is not None:
            months.add(cls.month_start(labelled_month))
        return sorted(months)

    @classmethod
    def lock_key(cls, company_id: uuid.UUID, month: date) -> int:
        if not isinstance(company_id, uuid.UUID) or not company_id.int:
            raise HTTPException(status_code=403, detail="Organization context required for salary ownership.")
        data = f"ofc360:salary-ownership:v1:{company_id}:{cls.month_start(month).isoformat()}"
        return int.from_bytes(hashlib.sha256(data.encode()).digest()[:8], "big", signed=True)

    @classmethod
    async def acquire(cls, session, *, company_id, start, end, labelled_month=None):
        months = cls.lock_months(start, end, labelled_month)
        keys = [cls.lock_key(company_id, month) for month in months]
        if session.get_bind().dialect.name == "sqlite":
            return  # Isolated test database; no concurrent ownership guarantee.
        if session.get_bind().dialect.name != "postgresql":
            raise HTTPException(status_code=503, detail="Salary ownership requires PostgreSQL.")
        isolation = await session.scalar(
            text("SHOW transaction_isolation").execution_options(tenant_safe=True)
        )
        if str(isolation).lower() != "read committed":
            raise HTTPException(status_code=503, detail="Salary coordination requires READ COMMITTED isolation.")
        for key in keys:
            if not await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)").execution_options(tenant_safe=True),
                {"key": key},
            ):
                raise HTTPException(status_code=409, detail={
                    "code": "SALARY_OWNERSHIP_BUSY",
                    "message": "Concurrent payroll/FnF salary processing; retry after the other transaction completes.",
                })

    @classmethod
    async def regular_posting_exists(cls, session, *, company_id, employee_id, month):
        """Any persisted regular posting is a possible liability, not evidence of bank payment.

        Historical cancelled/void rows are deliberately NOT assumed reversed.
        A manual audited resolution is necessary when such rows remain.
        """
        start, end = cls.month_start(month), cls.month_end(month)
        if await _table_available(session, "payslips"):
            slip = await session.scalar(select(Payslip.id).where(
                Payslip.company_id == company_id, Payslip.employee_id == employee_id,
                Payslip.period_month == start.month, Payslip.period_year == start.year,
            ).limit(1))
            if slip is not None:
                return True
        if (await _table_available(session, "payroll_run_employees")
                and await _table_available(session, "payroll_runs")
                and await _table_available(session, "payroll_periods")):
            row = await session.scalar(select(PayrollRunEmployee.id)
                .join(PayrollRun, PayrollRunEmployee.run_id == PayrollRun.id)
                .outerjoin(PayrollPeriod, PayrollRun.period_id == PayrollPeriod.id)
                .where(PayrollRunEmployee.employee_id == employee_id,
                       or_(PayrollRunEmployee.company_id == company_id, PayrollRunEmployee.company_id.is_(None)),
                       PayrollRun.company_id == company_id,
                       or_(and_(PayrollRun.period_year == start.year, PayrollRun.period_month == start.month),
                           and_(PayrollPeriod.company_id == company_id,
                                PayrollPeriod.start_date <= end, PayrollPeriod.end_date >= start)))
                .limit(1))
            if row is not None:
                return True
        return False

    @classmethod
    async def assert_no_finalized_fnf(cls, session, *, company_id, employee_ids, start, end, labelled_month=None):
        """Fail closed for selected salary-bearing employees, including standalone/legacy FnF.

        Use after acquiring the shared lock and before creating payroll postings.
        The month is conservative; it does not allocate individual worked days.
        """
        if not employee_ids:
            return
        months = cls.lock_months(start, end, labelled_month)
        # Bulk checks avoid one SQL request per employee. Chunk for bind limits.
        ids = sorted(set(employee_ids), key=str)
        v2 = await _table_available(session, "full_and_final_settlements")
        legacy = (await _table_available(session, "fnf_settlements")
                  and await _table_available(session, "employee_exits"))
        for offset in range(0, len(ids), 1000):
            batch = ids[offset:offset + 1000]
            def overlaps(column):
                return or_(*(and_(column >= month, column <= cls.month_end(month)) for month in months))
            conflict = None
            if v2:
                conflict = await session.scalar(select(FullAndFinalSettlement.id).where(
                    FullAndFinalSettlement.company_id == company_id,
                    FullAndFinalSettlement.employee_id.in_(batch),
                    overlaps(FullAndFinalSettlement.last_working_date),
                    or_(FullAndFinalSettlement.status.in_(cls.FINAL_FNF),
                        FullAndFinalSettlement.payment_status.in_(cls.PAYMENT_CLAIMS),
                        FullAndFinalSettlement.paid_amount_paise != 0),
                ).limit(1))
            if conflict is None and legacy:
                conflict = await session.scalar(select(FnfSettlement.id)
                    .join(EmployeeExit, FnfSettlement.exit_id == EmployeeExit.id)
                    .where(EmployeeExit.company_id == company_id,
                           EmployeeExit.employee_id.in_(batch), overlaps(EmployeeExit.last_working_date),
                           or_(FnfSettlement.status.in_(cls.FINAL_FNF),
                               FnfSettlement.payment_status.in_(cls.PAYMENT_CLAIMS)))
                    .limit(1))
            if conflict is not None:
                raise HTTPException(status_code=409, detail={
                    "code": "SALARY_OWNERSHIP_FNF_CONFLICT",
                    "message": "A finalized or payment-claimed FnF overlaps this payroll salary period. Reconcile before posting salary.",
                })
