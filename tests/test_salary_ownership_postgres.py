"""Disposable PostgreSQL checks; reuse the guarded phase-one test harness."""
import os
import uuid
from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import text, select, func
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.engine import make_url

from app.models.payroll_models import FullAndFinalSettlement, PayrollRunEmployee
from app.models.payroll import Payslip
from app.services.fnf_calculation_service import FnfCalculationService
from app.services.payroll.run_service import PayrollRunService
from app.services.payroll.salary_ownership_service import SalaryOwnershipService as S
from test_financial_registry_postgres import registry_session
from test_payroll_lock_arrears_ot_parallel import _seed_calculated_run, _seed_net_edge_run


@pytest.mark.asyncio
async def test_processed_unpaid_salary_withheld_in_fnf_preview(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_calculated_run(db)
    assert run.status == "PROCESSED"
    assert await S.regular_posting_exists(db, company_id=company.id, employee_id=emp.id, month=period.end_date)
    preview = await FnfCalculationService(db).calculate_settlement_for_employee(
        employee_id=emp.id, last_working_date=period.end_date)
    assert preview["regular_payroll_owns_exit_month"] is True
    assert preview["already_paid_exit_month"] is False
    assert preview["prorated_salary_paise"] == 0
    assert "EXIT_MONTH_PAYROLL_OWNERSHIP_REQUIRES_RECONCILIATION" in preview["finalization_blockers"]
    assert preview["calculation_is_provisional"] is True
    assert not await S.regular_posting_exists(db, company_id=uuid.uuid4(), employee_id=emp.id, month=period.end_date)


@pytest.mark.asyncio
async def test_standalone_finalized_fnf_blocks_salary_posting(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=100000)
    run_id, company_id, emp_id = run.id, company.id, emp.id
    db.add(FullAndFinalSettlement(id=uuid.uuid4(), company_id=company_id, employee_id=emp_id,
        resignation_date=period.start_date, last_working_date=period.end_date,
        exit_type="resignation", reason="Synthetic ownership test", status="FINALIZED",
        created_by=run.created_by, gross_earnings_paise=100000, total_deductions_paise=0,
        net_payable_paise=100000, paid_amount_paise=0, payment_status="PENDING"))
    await db.commit()
    with pytest.raises(HTTPException) as error:
        await PayrollRunService.execute_run_calculation(db, run_id)
    assert error.value.status_code == 409
    assert error.value.detail["code"] == "SALARY_OWNERSHIP_FNF_CONFLICT"
    await db.refresh(run)
    assert run.status == "FAILED"
    assert run.validation_errors[0]["code"] == "SALARY_OWNERSHIP_FNF_CONFLICT"
    assert await db.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id == run_id)) == 0
    assert await db.scalar(select(func.count(Payslip.id)).where(Payslip.payroll_run_id == run_id)) == 0


@pytest.mark.asyncio
async def test_postgresql_transaction_lock_is_shared_and_released(registry_session):
    url = make_url(os.environ["PAYROLL_POSTGRES_TEST_URL"])
    assert os.environ.get("PAYROLL_TEST_DISPOSABLE") == "1"
    assert url.host in {"localhost", "127.0.0.1", "::1"}
    assert url.database == "payroll_verify_f0d28ca51a70" and not url.query
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    tenant, other_tenant = uuid.uuid4(), uuid.uuid4()
    try:
        async with factory() as a, factory() as b:
            for session in (a, b):
                assert await session.scalar(text("SELECT current_database()")) == url.database
            await S.acquire(a, company_id=tenant, start=date(2026, 9, 1), end=date(2026, 9, 30))
            with pytest.raises(HTTPException) as error:
                await S.acquire(b, company_id=tenant, start=date(2026, 9, 30), end=date(2026, 9, 30))
            assert error.value.detail["code"] == "SALARY_OWNERSHIP_BUSY"
            await b.rollback()
            await S.acquire(b, company_id=other_tenant, start=date(2026, 9, 1), end=date(2026, 9, 30))
            await b.rollback()
            await a.rollback()
            await S.acquire(b, company_id=tenant, start=date(2026, 9, 30), end=date(2026, 9, 30))
            await b.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_actual_payroll_fails_on_held_month_then_retries(registry_session):
    db = registry_session
    company, emp, period, run = await _seed_net_edge_run(db, gross_paise=100000)
    run_id, company_id, start, end = run.id, company.id, period.start_date, period.end_date
    url = make_url(os.environ["PAYROLL_POSTGRES_TEST_URL"])
    assert os.environ.get("PAYROLL_TEST_DISPOSABLE") == "1"
    assert url.host in {"localhost", "127.0.0.1", "::1"}
    assert url.database == "payroll_verify_f0d28ca51a70" and not url.query
    engine = create_async_engine(url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as holder:
            assert await holder.scalar(text("SELECT current_database()")) == url.database
            await S.acquire(holder, company_id=company_id, start=start, end=end)
            with pytest.raises(HTTPException) as error:
                await PayrollRunService.execute_run_calculation(db, run_id)
            assert error.value.status_code == 409
            assert error.value.detail["code"] == "SALARY_OWNERSHIP_BUSY"
            await db.refresh(run)
            assert run.status == "FAILED"
            assert run.validation_errors[0]["code"] == "SALARY_OWNERSHIP_BUSY"
            assert await db.scalar(select(func.count(PayrollRunEmployee.id)).where(PayrollRunEmployee.run_id == run_id)) == 0
            await holder.rollback()
        result = await PayrollRunService.retry_run(db, run_id)
        assert result.status == "PROCESSED"
    finally:
        await engine.dispose()
