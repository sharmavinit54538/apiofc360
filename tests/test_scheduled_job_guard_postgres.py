"""Real two-connection overlap, durable repeat and retry tests on disposable DB."""
import os
from uuid import uuid4
import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy.pool import NullPool
from app.services.scheduled_job_guard import claim_cycle
from app.models.scheduled_job_execution import ScheduledJobExecution
from payroll_migrated_db import verify_migrated_schema_contract


@pytest.mark.asyncio
async def test_overlap_commit_repeat_and_failed_retry():
    url = make_url(os.environ['PAYROLL_POSTGRES_TEST_URL'])
    assert os.environ['PAYROLL_TEST_DISPOSABLE'] == '1'
    assert url.host in {'localhost', '127.0.0.1', '::1'} and (url.database or '').startswith('payroll_verify_')
    engine = create_async_engine(url, poolclass=NullPool)
    scope = f'test:{uuid4()}'
    factory = async_sessionmaker(engine)
    try:
        async with factory() as a, factory() as b:
            assert await a.scalar(text('SELECT current_database()')) == url.database
            await verify_migrated_schema_contract(a)
            assert await claim_cycle(a,'test_accrual',scope,'2026-12')
            assert not await claim_cycle(b,'test_accrual',scope,'2026-12')
            await b.rollback()
            await a.commit()
            assert not await claim_cycle(b,'test_accrual',scope,'2026-12')
            await b.rollback()
            assert await claim_cycle(a,'test_accrual',scope,'2027-01')
            await a.rollback()
            assert await claim_cycle(b,'test_accrual',scope,'2027-01')
            await b.rollback()
    finally:
        async with engine.begin() as conn:
            await conn.execute(ScheduledJobExecution.__table__.delete().where(ScheduledJobExecution.scope_key == scope))
        await engine.dispose()


from test_financial_registry_postgres import registry_session
from test_fnf_remaining_posting_postgres import seed
from datetime import date
from decimal import Decimal
from app.models.employee import Employee
from app.models.employee_leave_policy import EmployeeLeavePolicy
from app.models.leave_balance import LeaveBalance
from app.services.leave_settings_service import run_monthly_leave_accrual


@pytest.mark.asyncio
async def test_monthly_accrual_repeat_does_not_duplicate(registry_session):
    db = registry_session
    args, ids = await seed(db)
    leave = await db.get(LeaveBalance, ids[0]); leave.year = date.today().year
    employee = await db.get(Employee, leave.employee_id); employee.status = 'ACTIVE'
    db.add(EmployeeLeavePolicy(employee_id=employee.id, leave_type=leave.leave_type,
        total_days=Decimal('24'), used_days=Decimal('0'), effective_from=date(2020,1,1)))
    await db.commit()
    first = await run_monthly_leave_accrual(db, company_id=leave.company_id)
    second = await run_monthly_leave_accrual(db, company_id=leave.company_id)
    assert first['accrued'] == 1 and not first['errors']
    assert second['accrued'] == 0 and second['skipped'] == 1 and not second['errors']
    current = await db.get(LeaveBalance, ids[0], populate_existing=True)
    assert current.balance_days == Decimal('9.50')
